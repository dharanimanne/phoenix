"""Persisted cart state — the authoritative recovery state behind a swappable seam.

Originally only jobs survived a restart, so a persisted job fired into the void (no cart →
suppressed `cart_missing`). This store, written through by the ``CartService`` (the single
writer), makes the cart itself durable so the dispatcher can resolve, suppress, and send
correctly after a restart. Same Protocol + (InMemory | Sqlite) shape as ``JobStore``.

In production this is the cart/recovery service's own database; here SQLite stands in, and
pointing a second instance at the same file simulates a process restart.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from typing import Optional, Protocol

from cart_recovery.core.models import (
    Cart,
    CartItem,
    CartStatus,
    ContactHandles,
    Identity,
    IdentityKind,
)


class CartStore(Protocol):
    def get(self, cart_id: str) -> Optional[Cart]: ...
    def upsert(self, cart: Cart) -> None: ...
    def all_carts(self) -> list[Cart]: ...


class InMemoryCartStore:
    """Default store — holds live ``Cart`` objects by reference (no serialization)."""

    def __init__(self) -> None:
        self._carts: dict[str, Cart] = {}

    def get(self, cart_id: str) -> Optional[Cart]:
        return self._carts.get(cart_id)

    def upsert(self, cart: Cart) -> None:
        self._carts[cart.cart_id] = cart

    def all_carts(self) -> list[Cart]:
        return list(self._carts.values())


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse(s: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(s) if s else None


def _cart_to_json(cart: Cart) -> str:
    return json.dumps(
        {
            "identity": {"kind": cart.identity.kind.value, "ref": cart.identity.ref},
            "contact": {
                "email": cart.contact.email,
                "phone": cart.contact.phone,
                "push_token": cart.contact.push_token,
                "first_name": cart.contact.first_name,
                "locale": cart.contact.locale,
                "country": cart.contact.country,
                "currency": cart.contact.currency,
            },
            "items": [
                {"sku": i.sku, "name": i.name, "quantity": i.quantity,
                 "unit_price": str(i.unit_price)}
                for i in cart.items
            ],
            "status": cart.status.value,
            "last_activity_at": _iso(cart.last_activity_at),
            "abandoned_at": _iso(cart.abandoned_at),
            "cycle": cart.cycle,
            "version": cart.version,
            "subject_id": cart.subject_id,
            "last_notified_at": _iso(cart.last_notified_at),
            "last_notified_cycle": cart.last_notified_cycle,
            "notifications_sent_this_cycle": cart.notifications_sent_this_cycle,
        }
    )


def _cart_from_json(cart_id: str, blob: str) -> Cart:
    d = json.loads(blob)
    cart = Cart(
        cart_id=cart_id,
        identity=Identity(IdentityKind(d["identity"]["kind"]), d["identity"]["ref"]),
        contact=ContactHandles(**d["contact"]),
        items=[
            CartItem(i["sku"], i["name"], i["quantity"], Decimal(i["unit_price"]))
            for i in d["items"]
        ],
        status=CartStatus(d["status"]),
        last_activity_at=_parse(d["last_activity_at"]),
        abandoned_at=_parse(d["abandoned_at"]),
        cycle=d["cycle"],
        version=d["version"],
        subject_id=d["subject_id"],
        last_notified_at=_parse(d["last_notified_at"]),
        last_notified_cycle=d["last_notified_cycle"],
        notifications_sent_this_cycle=d["notifications_sent_this_cycle"],
    )
    return cart


class SqliteCartStore:
    """Durable cart state. Point two instances at the same file to simulate a restart."""

    def __init__(self, path: str = "cart_recovery_carts.db") -> None:
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS carts (cart_id TEXT PRIMARY KEY, data TEXT NOT NULL)"
        )
        self._conn.commit()

    def get(self, cart_id: str) -> Optional[Cart]:
        r = self._conn.execute(
            "SELECT data FROM carts WHERE cart_id = ?", (cart_id,)
        ).fetchone()
        return _cart_from_json(cart_id, r["data"]) if r else None

    def upsert(self, cart: Cart) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO carts VALUES (?, ?)",
            (cart.cart_id, _cart_to_json(cart)),
        )
        self._conn.commit()

    def all_carts(self) -> list[Cart]:
        rows = self._conn.execute("SELECT cart_id, data FROM carts").fetchall()
        return [_cart_from_json(r["cart_id"], r["data"]) for r in rows]

    def close(self) -> None:
        self._conn.close()
