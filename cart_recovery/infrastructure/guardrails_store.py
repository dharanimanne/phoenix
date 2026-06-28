"""Persisted guardrails state — consent, opt-outs, and daily-send counters.

These are cross-identity facts the cart can't hold, and they're load-bearing for both
eligibility (consent) and suppression (opt-out / frequency caps). Persisting them means a
restart doesn't silently re-enable a withdrawn channel or reset a frequency cap. Small
state, so the store snapshots the whole thing as one JSON blob (a real system would use
per-row tables); the in-memory default is a no-op.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Optional, Protocol

from cart_recovery.core.models import Channel


class GuardrailsStore(Protocol):
    def load(self) -> Optional[dict]: ...
    def save(self, snapshot: dict) -> None: ...


class InMemoryGuardrailsStore:
    """Default no-op store (state lives only in the Guardrails object)."""

    def load(self) -> Optional[dict]:
        return None

    def save(self, snapshot: dict) -> None:
        pass


def snapshot_to_json(
    opted_out: set[str],
    consent: dict[str, set[Channel]],
    daily_sends: dict[tuple[str, date], int],
) -> str:
    return json.dumps(
        {
            "opted_out": sorted(opted_out),
            "consent": {ref: sorted(c.value for c in chans) for ref, chans in consent.items()},
            "daily_sends": {f"{ref}|{d.isoformat()}": n for (ref, d), n in daily_sends.items()},
        }
    )


def json_to_snapshot(blob: str) -> dict:
    d = json.loads(blob)
    return {
        "opted_out": set(d["opted_out"]),
        "consent": {ref: {Channel(v) for v in vals} for ref, vals in d["consent"].items()},
        "daily_sends": {
            (key.rsplit("|", 1)[0], date.fromisoformat(key.rsplit("|", 1)[1])): n
            for key, n in d["daily_sends"].items()
        },
    }


class SqliteGuardrailsStore:
    """Durable guardrails state as a single-row JSON snapshot."""

    def __init__(self, path: str = "cart_recovery_guardrails.db") -> None:
        self._conn = sqlite3.connect(path)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS guardrails (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "data TEXT NOT NULL)"
        )
        self._conn.commit()

    def load(self) -> Optional[dict]:
        r = self._conn.execute("SELECT data FROM guardrails WHERE id = 1").fetchone()
        return json_to_snapshot(r[0]) if r else None

    def save(self, snapshot: dict) -> None:
        blob = snapshot_to_json(
            snapshot["opted_out"], snapshot["consent"], snapshot["daily_sends"]
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO guardrails (id, data) VALUES (1, ?)", (blob,)
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
