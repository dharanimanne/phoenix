"""Suppression / cancellation: purchases cancel future triggers, a purchase race is
caught at trigger time, re-abandonment doesn't immediately restart, and per-cycle caps
hold."""

from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from cart_recovery.core.models import CartItem, CartStatus, JobStatus
from tests._support import add_known_cart, build_runtime


class SuppressionTests(unittest.TestCase):
    def _abandon(self, rt):
        add_known_cart(rt)
        rt.advance(timedelta(minutes=16))
        return rt.carts.get("c1")

    def test_purchase_cancels_pending_triggers_and_counts_recovery(self) -> None:
        rt = build_runtime()
        anchor = self._abandon(rt).abandoned_at
        rt.carts.purchase("c1")  # before any stage fires

        self.assertTrue(all(j.status is JobStatus.CANCELLED for j in rt.job_store.all_jobs()))
        rt.advance_to(anchor + timedelta(hours=24))
        self.assertEqual(rt.dispatcher.outbox, [])
        self.assertEqual(rt.metrics.recovered_treated, 1)

    def test_purchase_race_is_caught_at_trigger_time(self) -> None:
        rt = build_runtime()
        cart = self._abandon(rt)
        anchor = cart.abandoned_at
        # Simulate a purchase whose proactive cancellation was lost/delayed: the cart
        # is converted but its jobs were never torn down. The trigger-time check must
        # still refuse to fire.
        cart.status = CartStatus.RECOVERED

        rt.advance_to(anchor + timedelta(minutes=30))
        self.assertEqual(rt.dispatcher.outbox, [])
        self.assertGreaterEqual(rt.metrics.skipped["already_purchased"], 1)

    def test_reabandonment_cooldown_blocks_immediate_restart(self) -> None:
        rt = build_runtime(offsets=(timedelta(minutes=30),))  # single-stage journey
        add_known_cart(rt)
        rt.advance(timedelta(minutes=16))  # abandoned, cycle 1
        cart = rt.carts.get("c1")
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))  # stage 0 fires
        self.assertEqual(len(rt.dispatcher.outbox), 1)

        rt.carts.add_item("c1", CartItem("SKU2", "Scarf", 1, Decimal("40.00")))  # resume
        rt.advance(timedelta(minutes=16))  # re-abandoned, cycle 2
        cart = rt.carts.get("c1")
        self.assertEqual(cart.cycle, 2)

        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))
        # Cross-cycle cool-down suppresses the immediate restart.
        self.assertEqual(len(rt.dispatcher.outbox), 1)
        self.assertGreaterEqual(rt.metrics.skipped["cooldown"], 1)

    def test_per_cycle_frequency_cap(self) -> None:
        rt = build_runtime(max_messages_per_cart_per_cycle=2)
        anchor = self._abandon(rt).abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))
        rt.advance_to(anchor + timedelta(hours=1))
        rt.advance_to(anchor + timedelta(hours=24))

        self.assertEqual(len(rt.dispatcher.outbox), 2)
        self.assertGreaterEqual(rt.metrics.skipped["freq_cap_cycle"], 1)

    def test_optout_suppresses(self) -> None:
        rt = build_runtime()
        anchor = self._abandon(rt).abandoned_at
        rt.users.opt_out("user-c1")
        rt.advance_to(anchor + timedelta(minutes=30))

        self.assertEqual(rt.dispatcher.outbox, [])
        # Opting out clears all channel consent, so the scheduled job is now skipped at
        # dispatch by the eligibility re-check (no sendable channel), not a dedicated
        # opt-out suppression reason.
        self.assertGreaterEqual(rt.metrics.skipped["unreachable"], 1)


if __name__ == "__main__":
    unittest.main()
