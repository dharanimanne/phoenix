"""Cart writes use optimistic concurrency, not a blind overwrite (reviewer concern #3).

``Cart.version`` was incremented and compared at render time, but the durable write was an
unconditional ``INSERT OR REPLACE`` — so a stale writer could clobber a newer state. The
``SqliteCartStore`` now does a compare-and-swap on ``version`` and raises ``ConcurrencyError``
when the row has moved on under the writer.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from cart_recovery.core.models import Cart
from cart_recovery.infrastructure.cart_store import ConcurrencyError, SqliteCartStore


class OptimisticLockingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._path = os.path.join(tempfile.mkdtemp(), "carts.db")
        self._store = SqliteCartStore(self._path)

    def tearDown(self) -> None:
        self._store.close()

    def test_stale_write_raises_concurrency_error(self) -> None:
        self._store.upsert(Cart(cart_id="c1", user_id="u1"))  # version 0 inserted

        # Two readers load independent copies at the same version.
        a = self._store.get("c1")
        b = self._store.get("c1")

        # Writer A commits first: CAS 0 -> 1 succeeds.
        a.version += 1
        self._store.upsert(a)

        # Writer B based its change on the now-stale version 0 and must be rejected.
        b.version += 1
        with self.assertRaises(ConcurrencyError):
            self._store.upsert(b)

        # The store still holds A's value, un-clobbered.
        self.assertEqual(self._store.get("c1").version, 1)

    def test_sequential_writes_succeed(self) -> None:
        self._store.upsert(Cart(cart_id="c1", user_id="u1"))
        for expected in (1, 2, 3):
            cart = self._store.get("c1")
            cart.version += 1
            self._store.upsert(cart)
            self.assertEqual(self._store.get("c1").version, expected)


if __name__ == "__main__":
    unittest.main()
