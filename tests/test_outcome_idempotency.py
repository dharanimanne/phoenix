"""Outcomes and exposures are counted once.

A duplicate purchase event must not inflate the recovery numerator, and a subject that is
re-exposed to the same experiment within a cycle (e.g. every reminder stage re-resolving
CONTENT at trigger time) must be counted as a single exposure.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.events import CartPurchasedEvent
from cart_recovery.support.experimentation import CONTENT
from tests._support import add_known_cart, build_runtime


class OutcomeIdempotencyTests(unittest.TestCase):
    def test_duplicate_purchase_counts_recovery_once(self) -> None:
        rt = build_runtime(holdout_percent=0)
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon
        rt.carts.purchase("c1")            # recovery (publishes one event)
        self.assertEqual(rt.metrics.recovered_treated, 1)

        # Replay the purchase outcome.
        rt.bus.publish(CartPurchasedEvent("c1", rt.clock.now()))
        self.assertEqual(rt.metrics.recovered_treated, 1)

    def test_repeated_trigger_exposure_counts_once_per_cycle(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon -> schedule 3 stages
        # Advance past the last offset so all three reminders are due and fire together.
        rt.advance_to(cart.abandoned_at + timedelta(hours=24))
        self.assertEqual(len(rt.dispatcher.outbox), 3)  # all three stages fired

        # CONTENT is re-resolved at every trigger, but the subject was exposed once.
        self.assertEqual(rt.metrics.exposures[(CONTENT, "control")], 1)


if __name__ == "__main__":
    unittest.main()
