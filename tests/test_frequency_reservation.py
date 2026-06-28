"""Atomic frequency reservation (reviewer concern #1).

The frequency cap used to be a check-then-act: the ``SuppressionEngine`` *read* the user's
send count, and the increment only landed after the provider call. Two triggers for the same
user could both read headroom and both send. ``UserService.reserve_send`` folds the cap
re-check and the commit into one atomic step, so the slot can only be won once; a failed
publish rolls it back via ``release_send``.
"""

from __future__ import annotations

import threading
import unittest
from datetime import datetime, timedelta

from cart_recovery.core.models import ContactInfo, IdentityKind, User
from cart_recovery.infrastructure.user_store import InMemoryUserStore
from cart_recovery.pipeline.user_service import UserService
from tests._support import add_known_cart, build_runtime


class _RendezvousDict(dict):
    """A ``daily_sends`` dict whose ``.get()`` — the per-day cap-check read inside
    ``reserve_send`` — is a two-party rendezvous: the first reservation to read the count
    blocks until a second reservation also reads it, so both capture the same *stale* value
    before either commits its increment. That is the precise check-then-act window CPython's
    GIL otherwise hides (the whole read-check-write of a short function runs without yielding,
    so naive threads almost never interleave there).

    If ``reserve_send`` is a genuine critical section, the second reservation can't reach its
    read while the first holds the lock, so the first simply times out and proceeds, and the
    second then reads the committed count and is rejected. The timeout is hit only on the
    correctly-serialized path, so the test is deterministic either way.
    """

    def __init__(self) -> None:
        super().__init__()
        self._arrivals = 0
        self._lock = threading.Lock()
        self._both_read = threading.Event()

    def get(self, *args, **kwargs):
        value = super().get(*args, **kwargs)
        with self._lock:
            self._arrivals += 1
            first = self._arrivals == 1
        if first:
            self._both_read.wait(timeout=0.3)
        else:
            self._both_read.set()
        return value


class ReservationAtomicityTests(unittest.TestCase):
    def test_only_one_of_two_racing_reservations_wins(self) -> None:
        # Both "workers" saw headroom (count 0) under a daily cap of 1; only one may commit.
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        now = rt.clock.now()
        kw = dict(max_per_day=1, max_per_window=5, window=timedelta(days=7))

        self.assertTrue(rt.users.reserve_send(cart.user_id, now, **kw))
        self.assertFalse(rt.users.reserve_send(cart.user_id, now, **kw))
        self.assertEqual(rt.users.sends_today(cart.user_id, now), 1)

    def test_release_rolls_back_a_reservation(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        now = rt.clock.now()
        kw = dict(max_per_day=1, max_per_window=5, window=timedelta(days=7))

        self.assertTrue(rt.users.reserve_send(cart.user_id, now, **kw))
        rt.users.release_send(cart.user_id, now)  # publish failed -> give the slot back
        self.assertEqual(rt.users.sends_today(cart.user_id, now), 0)
        # The freed slot can be reserved again.
        self.assertTrue(rt.users.reserve_send(cart.user_id, now, **kw))

    def test_window_cap_blocks_reservation(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        now = rt.clock.now()
        kw = dict(max_per_day=9, max_per_window=1, window=timedelta(days=7))

        self.assertTrue(rt.users.reserve_send(cart.user_id, now, **kw))
        self.assertFalse(rt.users.reserve_send(cart.user_id, now, **kw))


class ConcurrentReservationTests(unittest.TestCase):
    def test_two_genuinely_concurrent_reservations_only_one_wins(self) -> None:
        # Two worker threads reserve the same user's single daily slot at the same instant,
        # forced to both pass their cap check before either commits. The cap is the
        # authority: exactly one may win, regardless of the interleaving.
        inner = InMemoryUserStore()
        inner.upsert(
            User(
                user_id="u1",
                kind=IdentityKind.KNOWN,
                contact=ContactInfo(),
                daily_sends=_RendezvousDict(),
            )
        )
        users = UserService(store=inner)
        now = datetime(2026, 1, 1, 12, 0, 0)
        kw = dict(max_per_day=1, max_per_window=5, window=timedelta(days=7))

        results: dict[int, bool] = {}

        def worker(i: int) -> None:
            results[i] = users.reserve_send("u1", now, **kw)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(results.values()), 1)  # exactly one reservation won
        self.assertEqual(users.sends_today("u1", now), 1)


class FrequencyCapEndToEndTests(unittest.TestCase):
    def test_shared_user_daily_cap_holds_across_two_carts(self) -> None:
        # Two carts owned by one shopper, both abandoned, both with a reminder due at the
        # same instant. A per-user daily cap of 1 must let exactly one notification out.
        rt = build_runtime(max_messages_per_user_per_day=1)
        add_known_cart(rt, "c1", user_id="shared")
        add_known_cart(rt, "c2", user_id="shared")

        rt.advance(timedelta(minutes=16))  # both abandon + schedule
        anchor = rt.carts.get("c1").abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))  # both first reminders due

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        freq_skips = sum(
            n for reason, n in rt.metrics.skipped.items() if reason.startswith("freq_cap")
        )
        self.assertGreaterEqual(freq_skips, 1)


if __name__ == "__main__":
    unittest.main()
