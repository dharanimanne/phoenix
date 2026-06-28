"""Detection: a cart is abandoned only after X of inactivity, and the resulting
triggers are anchored at the true abandonment moment."""
from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from cart_recovery.core.models import CartItem, CartStatus, JobStatus
from tests._support import add_known_cart, build_runtime


class DetectionTests(unittest.TestCase):
    def test_not_abandoned_before_threshold(self) -> None:
        rt = build_runtime()
        add_known_cart(rt)
        rt.advance(timedelta(minutes=10))  # threshold is 15m

        cart = rt.carts.get("c1")
        self.assertEqual(cart.status, CartStatus.ACTIVE)
        self.assertEqual(rt.job_store.all_jobs(), [])

    def test_abandoned_after_threshold_schedules_anchored_jobs(self) -> None:
        rt = build_runtime()
        add_known_cart(rt)
        rt.advance(timedelta(minutes=16))

        cart = rt.carts.get("c1")
        self.assertEqual(cart.status, CartStatus.ABANDONED)
        self.assertEqual(cart.cycle, 1)

        jobs = sorted(rt.job_store.all_jobs(), key=lambda j: j.stage)
        self.assertEqual(len(jobs), 3)
        self.assertTrue(all(j.status is JobStatus.PENDING for j in jobs))

        # Anchor is last_activity + threshold; offsets are measured from the anchor,
        # not from the tick time.
        anchor = cart.abandoned_at
        self.assertEqual(jobs[0].fire_at, anchor + timedelta(minutes=30))
        self.assertEqual(jobs[1].fire_at, anchor + timedelta(hours=1))
        self.assertEqual(jobs[2].fire_at, anchor + timedelta(hours=24))

    def test_activity_resets_the_clock(self) -> None:
        rt = build_runtime()
        add_known_cart(rt)
        rt.advance(timedelta(minutes=10))                      # still active
        rt.carts.add_item("c1", CartItem("SKU2", "Hat", 1, Decimal("20.00")))  # re-arm
        rt.advance(timedelta(minutes=10))                      # only 10m since activity

        self.assertEqual(rt.carts.get("c1").status, CartStatus.ACTIVE)
        self.assertEqual(rt.job_store.all_jobs(), [])

    def test_activity_inside_debounce_window_keeps_existing_watch(self) -> None:
        rt = build_runtime()
        add_known_cart(rt)
        original_watch = rt.detector._watch["c1"]
        rt.advance(timedelta(minutes=1))

        rt.carts.add_item(
            "c1", CartItem("SKU2", "Hat", 1, Decimal("20.00"))
        )

        self.assertEqual(rt.detector._watch["c1"], original_watch)
        rt.advance_to(original_watch)
        self.assertEqual(rt.carts.get("c1").status, CartStatus.ACTIVE)
        rt.advance(timedelta(minutes=1))
        self.assertEqual(rt.carts.get("c1").status, CartStatus.ABANDONED)


if __name__ == "__main__":
    unittest.main()
