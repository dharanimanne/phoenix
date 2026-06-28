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
from decimal import Decimal
from typing import Optional, Protocol

from cart_recovery.core.models import (
    Cart,
    CartItem,
    CartStatus,
)
from cart_recovery.infrastructure._serialization import _iso, _parse


class ConcurrencyError(Exception):
    """A durable cart write lost an optimistic-concurrency (compare-and-swap) check: the
    stored ``version`` no longer matches the one the writer based its update on, so another
    writer raced ahead. The caller must re-read and retry rather than blindly overwrite."""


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


def _cart_to_json(cart: Cart) -> str:
    return json.dumps(
        {
            "user_id": cart.user_id,
            "items": [
                {
                    "sku": i.sku,
                    "name": i.name,
                    "quantity": i.quantity,
                    "unit_price": str(i.unit_price),
                }
                for i in cart.items
            ],
            "status": cart.status.value,
            "last_activity_at": _iso(cart.last_activity_at),
            "abandoned_at": _iso(cart.abandoned_at),
            "cycle": cart.cycle,
            "version": cart.version,
            "last_notified_at": _iso(cart.last_notified_at),
            "last_notified_cycle": cart.last_notified_cycle,
            "notifications_sent_this_cycle": cart.notifications_sent_this_cycle,
        }
    )


def _cart_from_json(cart_id: str, blob: str) -> Cart:
    d = json.loads(blob)
    cart = Cart(
        cart_id=cart_id,
        user_id=d["user_id"],
        items=[
            CartItem(i["sku"], i["name"], i["quantity"], Decimal(i["unit_price"]))
            for i in d["items"]
        ],
        status=CartStatus(d["status"]),
        last_activity_at=_parse(d["last_activity_at"]),
        abandoned_at=_parse(d["abandoned_at"]),
        cycle=d["cycle"],
        version=d["version"],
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
        # `version` is a first-class column (not just inside the JSON blob) so writes can do
        # an atomic compare-and-swap on it — the optimistic-concurrency guard.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS carts "
            "(cart_id TEXT PRIMARY KEY, data TEXT NOT NULL, version INTEGER NOT NULL)"
        )
        self._conn.commit()

    def get(self, cart_id: str) -> Optional[Cart]:
        r = self._conn.execute("SELECT data FROM carts WHERE cart_id = ?", (cart_id,)).fetchone()
        return _cart_from_json(cart_id, r["data"]) if r else None

    def upsert(self, cart: Cart) -> None:
        """Persist with optimistic concurrency. Every ``CartService`` mutation bumps
        ``cart.version`` exactly once, so the prior stored version must be ``version - 1``.
        The conditional UPDATE is a compare-and-swap: if the row moved on under us (a
        concurrent writer), it matches zero rows and we raise ``ConcurrencyError`` instead of
        clobbering — replacing the old unconditional ``INSERT OR REPLACE``."""
        new_version = cart.version
        blob = _cart_to_json(cart)
        cur = self._conn.execute(
            "UPDATE carts SET data = ?, version = ? WHERE cart_id = ? AND version = ?",
            (blob, new_version, cart.cart_id, new_version - 1),
        )
        if cur.rowcount == 0:
            # No row matched: either this is the first write (insert) or the stored version
            # raced ahead of ours (conflict).
            exists = self._conn.execute(
                "SELECT 1 FROM carts WHERE cart_id = ?", (cart.cart_id,)
            ).fetchone()
            if exists is not None:
                self._conn.rollback()
                raise ConcurrencyError(
                    f"stale write to cart {cart.cart_id!r}: expected version "
                    f"{new_version - 1}, store moved on"
                )
            self._conn.execute(
                "INSERT INTO carts (cart_id, data, version) VALUES (?, ?, ?)",
                (cart.cart_id, blob, new_version),
            )
        self._conn.commit()

    def all_carts(self) -> list[Cart]:
        rows = self._conn.execute("SELECT cart_id, data FROM carts").fetchall()
        return [_cart_from_json(r["cart_id"], r["data"]) for r in rows]

    def close(self) -> None:
        self._conn.close()
