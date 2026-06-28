"""Job leases carry a fencing token so a stale worker can't clobber a reclaim (concern #3).

Leases only set ``lease_until`` — once a lease expired, the original (zombie) worker could
still write its state back over a job a second worker had reclaimed. Each claim now bumps a
monotonic ``lease_token``; a write whose token is older than the latest claim's is rejected
(``update`` returns False), so the reclaiming worker owns the job.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta

from cart_recovery.core.models import JobStatus, NotificationJob
from cart_recovery.infrastructure.job_store import InMemoryJobStore, SqliteJobStore

_T0 = datetime(2026, 1, 1, 12, 0, 0)
_LEASE = timedelta(minutes=5)


def _job() -> NotificationJob:
    return NotificationJob(
        job_id="j1", cart_id="c1", fire_at=_T0, stage=0, cycle=1,
        idempotency_key="c1:1:0",
    )


class SqliteLeaseFencingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._store = SqliteJobStore(os.path.join(tempfile.mkdtemp(), "jobs.db"))

    def tearDown(self) -> None:
        self._store.close()

    def test_reclaim_fences_out_the_original_worker(self) -> None:
        self._store.add(_job())

        [worker_a] = self._store.claim_due(_T0, _LEASE)        # token 1
        # Lease lapses; a second worker reclaims after expiry.
        [worker_b] = self._store.claim_due(_T0 + _LEASE + timedelta(minutes=1), _LEASE)
        self.assertGreater(worker_b.lease_token, worker_a.lease_token)

        # The original worker, holding the stale token, is fenced out.
        worker_a.status = JobStatus.FIRED
        self.assertFalse(self._store.update(worker_a))

        # The reclaiming worker writes successfully.
        worker_b.status = JobStatus.FIRED
        self.assertTrue(self._store.update(worker_b))
        self.assertIs(self._store.get("j1").status, JobStatus.FIRED)


class InMemoryLeaseFencingTests(unittest.TestCase):
    def test_reclaim_fences_out_the_original_worker(self) -> None:
        store = InMemoryJobStore()
        store.add(_job())

        # No defensive copy: each worker holds exactly what claim_due handed it, the way two
        # real workers would. claim_due must return a *snapshot* so worker_a keeps its old
        # token after worker_b reclaims and bumps it — otherwise both would share one live
        # object and the stale worker would see (and pass) the new token.
        [worker_a] = store.claim_due(_T0, _LEASE)              # token 1
        [worker_b] = store.claim_due(_T0 + _LEASE + timedelta(minutes=1), _LEASE)  # token 2
        self.assertIsNot(worker_a, worker_b)                  # distinct snapshots
        self.assertGreater(worker_b.lease_token, worker_a.lease_token)

        worker_a.status = JobStatus.FIRED
        self.assertFalse(store.update(worker_a))              # fenced (old token)
        worker_b.status = JobStatus.FIRED
        self.assertTrue(store.update(worker_b))               # current token writes
        self.assertIs(store.get("j1").status, JobStatus.FIRED)


if __name__ == "__main__":
    unittest.main()
