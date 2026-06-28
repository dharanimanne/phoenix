"""Experimentation + guests: channel selection from reachability, generic greeting for
guests, unreachable carts, the holdout control, and stable (no-rebucket) assignment."""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import Channel
from cart_recovery.support.experimentation import CONTENT, HOLDOUT, TIMING
from tests._support import add_guest_cart, add_known_cart, build_runtime


class ExperimentGuestTests(unittest.TestCase):
    def test_guest_email_only_picks_email_with_generic_name(self) -> None:
        rt = build_runtime()
        add_guest_cart(rt, "g1", email="guest@example.com")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("g1")
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        _, message = rt.dispatcher.outbox[0]
        self.assertEqual(message.channel, Channel.EMAIL)
        self.assertIn("there", message.body)        # never invents a name
        self.assertNotIn("None", message.body)

    def test_guest_push_only_picks_push(self) -> None:
        rt = build_runtime()
        add_guest_cart(rt, "g1", push_token="tok-1")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("g1")
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        self.assertEqual(rt.dispatcher.outbox[0][1].channel, Channel.PUSH)

    def test_guest_with_no_handles_is_unreachable(self) -> None:
        rt = build_runtime()
        add_guest_cart(rt, "g2")  # no email / phone / push
        rt.advance(timedelta(minutes=16))

        self.assertEqual(rt.job_store.all_jobs(), [])
        self.assertEqual(rt.metrics.unreachable, 1)
        # An unreachable cart is NOT eligible, so it never enters the experiment
        # denominator (eligibility is established before randomisation).
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 0)

    def test_full_holdout_schedules_nothing(self) -> None:
        rt = build_runtime(holdout_percent=100)
        add_known_cart(rt)
        rt.advance(timedelta(minutes=16))

        self.assertEqual(rt.job_store.all_jobs(), [])
        self.assertEqual(rt.metrics.abandoned_eligible_holdout, 1)
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 0)

    def test_exposures_are_logged_for_every_arm_a_cart_gets(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))                       # abandon -> schedule
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))  # fire the first trigger

        # Per-cart lineage: holdout + timing logged at schedule time, content at trigger time.
        logged = {(e.experiment, e.arm) for e in rt.exposures.for_cart("c1")}
        self.assertEqual(
            logged,
            {(HOLDOUT, "treated"), (TIMING, "standard"), (CONTENT, "control")},
        )
        # Aggregate roll-up mirrors the lineage.
        self.assertEqual(rt.metrics.exposures[(TIMING, "standard")], 1)
        self.assertEqual(rt.metrics.exposures[(CONTENT, "control")], 1)

    def test_assignment_is_stable(self) -> None:
        rt = build_runtime(holdout_percent=10)
        cart = add_known_cart(rt)
        holdout = rt.experiments.get("global_holdout")
        self.assertEqual(
            rt.experiments.assign(holdout, cart),
            rt.experiments.assign(holdout, cart),
        )


if __name__ == "__main__":
    unittest.main()
