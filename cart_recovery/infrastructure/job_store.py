"""Persisted job store — a time-indexed table of scheduled triggers, claimed by `fire_at`.

`claim_due` is the in-process analogue of `SELECT … WHERE fire_at <= now ORDER BY fire_at
LIMIT n FOR UPDATE SKIP LOCKED` — a lease so concurrent workers don't collide. Two impls
behind one Protocol: InMemoryJobStore (tests) and SqliteJobStore (survives a restart).
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Optional, Protocol

from cart_recovery.core.models import JobStatus, NotificationJob
from cart_recovery.infrastructure._serialization import _iso, _parse
from cart_recovery.infrastructure.due_heap import DueHeap


class JobStore(Protocol):
    def add(self, job: NotificationJob) -> None: ...
    def add_many(self, jobs: list[NotificationJob]) -> int: ...
    def get(self, job_id: str) -> Optional[NotificationJob]: ...
    def update(self, job: NotificationJob) -> bool: ...
    def claim_due(
        self, now: datetime, lease: timedelta, limit: int = 100
    ) -> list[NotificationJob]: ...
    def already_succeeded(self, idempotency_key: str) -> bool: ...
    def cancel_pending_for_cart(self, cart_id: str, now: datetime) -> int: ...
    def pending_for_cart(self, cart_id: str) -> list[NotificationJob]: ...
    def dead_jobs(self) -> list[NotificationJob]: ...
    def all_jobs(self) -> list[NotificationJob]: ...


# --------------------------------------------------------------------------- #
# In-memory implementation
# --------------------------------------------------------------------------- #
class InMemoryJobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, NotificationJob] = {}
        # Every idempotency_key ever scheduled — the in-process analogue of the SQLite
        # UNIQUE(idempotency_key) constraint. A replayed abandonment event re-`add`s the
        # same key and is silently ignored, so no duplicate PENDING job is created.
        self._keys: set[str] = set()
        # Due-time index over PENDING jobs so claim_due doesn't scan the whole table; the
        # SqliteJobStore gets the same property from its (status, fire_at) index. Entries are
        # lazily invalidated (re-checked against the live job on pop).
        self._due: DueHeap = DueHeap()
        # Authoritative fencing token per job, bumped on each claim. Kept off the job object
        # so a stale worker's in-hand copy can't masquerade as current (see `update`).
        self._lease_tokens: dict[str, int] = {}

    def add(self, job: NotificationJob) -> None:
        if job.idempotency_key in self._keys:
            return  # idempotent: this (cart, cycle, stage) trigger already exists
        self._keys.add(job.idempotency_key)
        self._jobs[job.job_id] = job
        self._due.push(job.fire_at, job.job_id)

    def add_many(self, jobs: list[NotificationJob]) -> int:
        """Batch insert; returns how many were newly added (duplicates are ignored)."""
        before = len(self._jobs)
        for job in jobs:
            self.add(job)
        return len(self._jobs) - before

    def get(self, job_id: str) -> Optional[NotificationJob]:
        return self._jobs.get(job_id)

    def update(self, job: NotificationJob) -> bool:
        # Fencing: reject a write whose lease token is older than the latest claim's — its
        # holder lost the lease to a reclaim and must not clobber live state. A job that was
        # never claimed (no token) writes freely. Returns whether the write was applied.
        current = self._lease_tokens.get(job.job_id)
        if job.lease_token is not None and current is not None and job.lease_token != current:
            return False
        self._jobs[job.job_id] = job
        # A retry/backoff leaves the job PENDING with a new fire_at — re-index it so it can
        # be claimed again. Terminal transitions (FIRED/SKIPPED/CANCELLED/DEAD) don't index;
        # any leftover heap entry is skipped on pop because the live status isn't PENDING.
        if job.status is JobStatus.PENDING:
            self._due.push(job.fire_at, job.job_id)
        return True

    def _claimable(self, job: Optional[NotificationJob], now: datetime) -> bool:
        return (
            job is not None
            and job.status is JobStatus.PENDING
            and job.fire_at <= now
            and (job.lease_until is None or job.lease_until <= now)
        )

    def claim_due(self, now: datetime, lease: timedelta, limit: int = 100) -> list[NotificationJob]:
        # Drain the due-time index (cheapest-first) instead of scanning all jobs, re-checking
        # each candidate against the live job (lazy invalidation handles stale/duplicate
        # entries). A production SQL backend would use an atomic claim with an ownership
        # token; this in-process store only models the basic lease behavior for the exercise.
        claimed: list[NotificationJob] = []
        for due_at, job_id in self._due.drain_due(now):
            if len(claimed) >= limit:
                self._due.push(due_at, job_id)  # over budget — leave it for the next tick
                break
            job = self._jobs.get(job_id)
            if not self._claimable(job, now):
                continue  # stale tombstone, already leased, or no longer pending
            token = self._lease_tokens.get(job_id, 0) + 1
            self._lease_tokens[job_id] = token
            job.lease_token = token
            job.lease_until = now + lease
            # Hand the worker a *snapshot*, not the live stored object. If we returned the
            # live object, a later reclaim that bumps this same instance's lease_token would
            # be visible to the original worker too, so its stale write would carry the new
            # token and pass the fence in `update`. A copy freezes the token it claimed with.
            claimed.append(replace(job))
            # Resurface at lease expiry so a lapsed lease (dead worker) is reclaimable.
            self._due.push(job.lease_until, job_id)
        return claimed

    def already_succeeded(self, idempotency_key: str) -> bool:
        return any(
            j.idempotency_key == idempotency_key and j.status is JobStatus.FIRED
            for j in self._jobs.values()
        )

    def cancel_pending_for_cart(self, cart_id: str, now: datetime) -> int:
        n = 0
        for j in self._jobs.values():
            if j.cart_id == cart_id and j.status is JobStatus.PENDING:
                j.status = JobStatus.CANCELLED
                n += 1
        return n

    def pending_for_cart(self, cart_id: str) -> list[NotificationJob]:
        return [
            j for j in self._jobs.values() if j.cart_id == cart_id and j.status is JobStatus.PENDING
        ]

    def dead_jobs(self) -> list[NotificationJob]:
        return [j for j in self._jobs.values() if j.status is JobStatus.DEAD]

    def all_jobs(self) -> list[NotificationJob]:
        return list(self._jobs.values())


# --------------------------------------------------------------------------- #
# SQLite implementation (demonstrates durability / restart-survival)
# --------------------------------------------------------------------------- #


class SqliteJobStore:
    """Persistent job store. Point two instances at the same file to simulate a
    restart and observe that pending jobs are still there to be claimed."""

    def __init__(self, path: str = "cart_recovery_jobs.db") -> None:
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_jobs (
                job_id          TEXT PRIMARY KEY,
                cart_id         TEXT NOT NULL,
                fire_at         TEXT NOT NULL,
                stage           INTEGER NOT NULL,
                cycle           INTEGER NOT NULL,
                idempotency_key TEXT NOT NULL,
                status          TEXT NOT NULL,
                attempts        INTEGER NOT NULL,
                lease_until     TEXT,
                lease_token     INTEGER,
                last_error      TEXT
            )
            """
        )
        # The index that makes "what's due now?" cheap and keeps us off full scans.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_due ON notification_jobs (status, fire_at)"
        )
        # Idempotent scheduling at the storage layer: a replayed abandonment event tries
        # to INSERT a row with an existing idempotency_key and is ignored (see `add`).
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem ON notification_jobs (idempotency_key)"
        )
        self._conn.commit()

    # -- row <-> object mapping -------------------------------------------- #
    @staticmethod
    def _row_to_job(r: sqlite3.Row) -> NotificationJob:
        return NotificationJob(
            job_id=r["job_id"],
            cart_id=r["cart_id"],
            fire_at=_parse(r["fire_at"]),
            stage=r["stage"],
            cycle=r["cycle"],
            idempotency_key=r["idempotency_key"],
            status=JobStatus(r["status"]),
            attempts=r["attempts"],
            lease_until=_parse(r["lease_until"]),
            lease_token=r["lease_token"],
            last_error=r["last_error"],
        )

    def add(self, job: NotificationJob) -> None:
        # OR IGNORE: a duplicate idempotency_key (replayed event) is a no-op, never an
        # overwrite — so an in-flight job's status/attempts are preserved.
        self._conn.execute(
            "INSERT OR IGNORE INTO notification_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                job.job_id,
                job.cart_id,
                _iso(job.fire_at),
                job.stage,
                job.cycle,
                job.idempotency_key,
                job.status.value,
                job.attempts,
                _iso(job.lease_until),
                job.lease_token,
                job.last_error,
            ),
        )
        self._conn.commit()

    def add_many(self, jobs: list[NotificationJob]) -> int:
        """Batch insert in one transaction; returns how many rows were newly inserted
        (duplicate idempotency_keys are ignored)."""
        if not jobs:
            return 0
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO notification_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    j.job_id,
                    j.cart_id,
                    _iso(j.fire_at),
                    j.stage,
                    j.cycle,
                    j.idempotency_key,
                    j.status.value,
                    j.attempts,
                    _iso(j.lease_until),
                    j.lease_token,
                    j.last_error,
                )
                for j in jobs
            ],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    def update(self, job: NotificationJob) -> bool:
        # Mutate an existing row by its job_id (status/attempts/lease/backoff). Distinct
        # from `add` so retries don't trip the UNIQUE(idempotency_key) constraint. The
        # `lease_token` column is deliberately NOT written here — it only changes on a claim,
        # so it stays the fence. A write whose carried token no longer matches the stored one
        # (its lease was reclaimed) matches zero rows and is rejected. Returns whether it
        # applied.
        params = [
            job.cart_id,
            _iso(job.fire_at),
            job.stage,
            job.cycle,
            job.idempotency_key,
            job.status.value,
            job.attempts,
            _iso(job.lease_until),
            job.last_error,
            job.job_id,
        ]
        sql = """
            UPDATE notification_jobs
               SET cart_id = ?, fire_at = ?, stage = ?, cycle = ?, idempotency_key = ?,
                   status = ?, attempts = ?, lease_until = ?, last_error = ?
             WHERE job_id = ?
        """
        if job.lease_token is not None:
            sql += " AND lease_token = ?"
            params.append(job.lease_token)
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount > 0

    def get(self, job_id: str) -> Optional[NotificationJob]:
        r = self._conn.execute(
            "SELECT * FROM notification_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return self._row_to_job(r) if r else None

    def claim_due(self, now: datetime, lease: timedelta, limit: int = 100) -> list[NotificationJob]:
        now_iso = _iso(now)
        # BEGIN IMMEDIATE gives us a write lock for the read-then-lease, which on
        # single-writer SQLite is the equivalent of SELECT ... FOR UPDATE SKIP LOCKED.
        cur = self._conn.execute("BEGIN IMMEDIATE")
        rows = cur.execute(
            """
            SELECT * FROM notification_jobs
            WHERE status = ? AND fire_at <= ?
              AND (lease_until IS NULL OR lease_until <= ?)
            ORDER BY fire_at
            LIMIT ?
            """,
            (JobStatus.PENDING.value, now_iso, now_iso, limit),
        ).fetchall()
        jobs = [self._row_to_job(r) for r in rows]
        lease_until = _iso(now + lease)
        for j in jobs:
            # Bump the fencing token on every claim so a previously-leased (now reclaimed)
            # worker's stale token no longer matches — see `update`.
            new_token = (j.lease_token or 0) + 1
            self._conn.execute(
                "UPDATE notification_jobs SET lease_until = ?, lease_token = ? WHERE job_id = ?",
                (lease_until, new_token, j.job_id),
            )
            j.lease_until = now + lease
            j.lease_token = new_token
        self._conn.commit()
        return jobs

    def already_succeeded(self, idempotency_key: str) -> bool:
        r = self._conn.execute(
            "SELECT 1 FROM notification_jobs WHERE idempotency_key = ? AND status = ? LIMIT 1",
            (idempotency_key, JobStatus.FIRED.value),
        ).fetchone()
        return r is not None

    def cancel_pending_for_cart(self, cart_id: str, now: datetime) -> int:
        cur = self._conn.execute(
            "UPDATE notification_jobs SET status = ? WHERE cart_id = ? AND status = ?",
            (JobStatus.CANCELLED.value, cart_id, JobStatus.PENDING.value),
        )
        self._conn.commit()
        return cur.rowcount

    def pending_for_cart(self, cart_id: str) -> list[NotificationJob]:
        rows = self._conn.execute(
            "SELECT * FROM notification_jobs WHERE cart_id = ? AND status = ?",
            (cart_id, JobStatus.PENDING.value),
        ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def dead_jobs(self) -> list[NotificationJob]:
        rows = self._conn.execute(
            "SELECT * FROM notification_jobs WHERE status = ?",
            (JobStatus.DEAD.value,),
        ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def all_jobs(self) -> list[NotificationJob]:
        rows = self._conn.execute("SELECT * FROM notification_jobs").fetchall()
        return [self._row_to_job(r) for r in rows]

    def close(self) -> None:
        self._conn.close()
