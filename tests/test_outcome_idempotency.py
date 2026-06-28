"""Outcomes are deduplicated and content decisions are recorded per sent stage.

A duplicate purchase event must not inflate the recovery numerator. Content is resolved at
each trigger, so every successfully sent stage records its own decision.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.events import CartPurchasedEvent
from cart_recovery.core.models import Channel
from cart_recovery.support.experimentation import (
    CONTENT,
    Arm,
    ContentPayload,
    DiversionUnit,
    Experiment,
)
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

    def test_content_decision_is_recorded_once_per_successful_stage(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon -> schedule 3 stages
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))
        rt.advance_to(cart.abandoned_at + timedelta(hours=1))
        rt.advance_to(cart.abandoned_at + timedelta(hours=24))
        self.assertEqual(len(rt.dispatcher.outbox), 3)

        records = [e for e in rt.exposures.records if e.experiment == CONTENT]
        self.assertEqual(
            {e.decision_point for e in records},
            {"trigger:0", "trigger:1", "trigger:2"},
        )
        self.assertEqual(rt.metrics.exposures[(CONTENT, "control")], 3)

    def test_content_decisions_capture_the_version_used_by_each_stage(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        rt.experiments.experiments[CONTENT] = Experiment(
            CONTENT,
            DiversionUnit.IDENTITY,
            (
                Arm(
                    "discount",
                    100,
                    ContentPayload("discount", (Channel.EMAIL,)),
                ),
            ),
            version="v2",
        )
        rt.advance_to(cart.abandoned_at + timedelta(hours=1))

        records = [e for e in rt.exposures.records if e.experiment == CONTENT]
        self.assertEqual(
            {(e.decision_point, e.arm, e.experiment_version) for e in records},
            {
                ("trigger:0", "control", "v1"),
                ("trigger:1", "discount", "v2"),
            },
        )


if __name__ == "__main__":
    unittest.main()
