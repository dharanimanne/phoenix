"""Experiment integrity across identity stitching.

A shopper has one stable *experimentation subject* (`Cart.subject_id`) that survives a
guest -> known promotion, so they never re-bucket between holdout and treatment. Outcomes
are attributed by joining the *stored* assignment (the ExposureLog), not by recomputing
from live config.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery import RecoveryConfig
from cart_recovery.support.experimentation import (
    CONTENT,
    HOLDOUT,
    build_holdout_experiment,
)
from tests._support import add_guest_cart, add_known_cart, build_runtime


class StableSubjectTests(unittest.TestCase):
    def test_promotion_preserves_subject_and_assignment(self) -> None:
        rt = build_runtime(holdout_percent=10)
        cart = add_guest_cart(rt, "g1", email="g@example.com")
        self.assertEqual(cart.subject_id, "device-g1")

        holdout = rt.experiments.get(HOLDOUT)
        content = rt.experiments.get(CONTENT)
        before = (rt.experiments.assign(holdout, cart), rt.experiments.assign(content, cart))

        rt.carts.link_guest_to_user("g1", "user-42")

        # Identity changed; the diversion subject did not.
        self.assertEqual(cart.identity.ref, "user-42")
        self.assertEqual(cart.subject_id, "device-g1")
        after = (rt.experiments.assign(holdout, cart), rt.experiments.assign(content, cart))
        self.assertEqual(before, after)


class AttributionFromLogTests(unittest.TestCase):
    def test_recovery_attributed_by_stored_assignment_not_live_config(self) -> None:
        rt = build_runtime(holdout_percent=0)  # cart is 'treated'
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon -> HOLDOUT='treated' exposure logged

        # Retune the live experiment so a *recompute* would say this cart is in holdout.
        rt.experiments.experiments[HOLDOUT] = build_holdout_experiment(
            RecoveryConfig(holdout_percent=100)
        )
        rt.carts.purchase("c1")  # a recovery

        # Attributed by the stored 'treated' assignment, not the retuned live config.
        self.assertEqual(rt.metrics.recovered_treated, 1)
        self.assertEqual(rt.metrics.recovered_holdout, 0)

    def test_exposure_records_carry_version_and_subject(self) -> None:
        rt = build_runtime(holdout_percent=0)
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        recs = rt.exposures.for_cart("c1")
        self.assertTrue(recs)
        for e in recs:
            self.assertEqual(e.identity_ref, "user-c1")   # the stable subject
            self.assertEqual(e.experiment_version, rt.experiments.salt)


if __name__ == "__main__":
    unittest.main()
