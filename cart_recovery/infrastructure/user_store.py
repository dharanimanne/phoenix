"""Persisted user state — the authoritative shopper profile behind a swappable seam.

The `User` is the stable, cross-cart owner of contact handles, marketing consent, opt-out,
and delivery history (frequency caps + fatigue). Persisting it means a restart doesn't
silently re-enable a withdrawn channel, drop an opt-out, or reset a frequency cap — and a
guest -> known promotion keeps all of it because the key never changes.

Same Protocol + (InMemory | Sqlite) shape as `CartStore`/`JobStore`. Written through by the
`UserService` (the single writer). In production this is the customer/identity service's own
database; here SQLite stands in, and pointing a second instance at the same file simulates a
process restart.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Optional, Protocol

from cart_recovery.core.models import Channel, ContactInfo, IdentityKind, User
from cart_recovery.infrastructure._serialization import _iso, _parse


class UserStore(Protocol):
    def get(self, user_id: str) -> Optional[User]: ...
    def upsert(self, user: User) -> None: ...
    def all_users(self) -> list[User]: ...


class InMemoryUserStore:
    """Default store — holds live ``User`` objects by reference (no serialization)."""

    def __init__(self) -> None:
        self._users: dict[str, User] = {}

    def get(self, user_id: str) -> Optional[User]:
        return self._users.get(user_id)

    def upsert(self, user: User) -> None:
        self._users[user.user_id] = user

    def all_users(self) -> list[User]:
        return list(self._users.values())


def _user_to_json(user: User) -> str:
    return json.dumps(
        {
            "kind": user.kind.value,
            "contact": {
                "email": user.contact.email,
                "phone": user.contact.phone,
                "push_token": user.contact.push_token,
                "first_name": user.contact.first_name,
                "locale": user.contact.locale,
                "country": user.contact.country,
                "currency": user.contact.currency,
            },
            "account_ref": user.account_ref,
            "opted_out": user.opted_out,
            "marketing_consent": sorted(c.value for c in user.marketing_consent),
            "daily_sends": {d.isoformat(): n for d, n in user.daily_sends.items()},
            "send_log": [dt.isoformat() for dt in user.send_log],
            "last_notified_at": _iso(user.last_notified_at),
        }
    )


def _user_from_json(user_id: str, blob: str) -> User:
    d = json.loads(blob)
    return User(
        user_id=user_id,
        kind=IdentityKind(d["kind"]),
        contact=ContactInfo(**d["contact"]),
        account_ref=d["account_ref"],
        opted_out=d["opted_out"],
        marketing_consent={Channel(v) for v in d["marketing_consent"]},
        daily_sends={date.fromisoformat(k): n for k, n in d["daily_sends"].items()},
        send_log=[datetime.fromisoformat(s) for s in d["send_log"]],
        last_notified_at=_parse(d["last_notified_at"]),
    )


class SqliteUserStore:
    """Durable user state. Point two instances at the same file to simulate a restart."""

    def __init__(self, path: str = "cart_recovery_users.db") -> None:
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, data TEXT NOT NULL)"
        )
        self._conn.commit()

    def get(self, user_id: str) -> Optional[User]:
        r = self._conn.execute(
            "SELECT data FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return _user_from_json(user_id, r["data"]) if r else None

    def upsert(self, user: User) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO users VALUES (?, ?)",
            (user.user_id, _user_to_json(user)),
        )
        self._conn.commit()

    def all_users(self) -> list[User]:
        rows = self._conn.execute("SELECT user_id, data FROM users").fetchall()
        return [_user_from_json(r["user_id"], r["data"]) for r in rows]

    def close(self) -> None:
        self._conn.close()
