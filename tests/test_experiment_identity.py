"""Experiment integrity across identity stitching.

A shopper has one stable `User` (keyed by `Cart.user_id`) that survives a guest -> known
promotion, so they never re-bucket between holdout and treatment. Outcomes are attributed
by joining the *stored* assignment (the ExposureLog), not by recomputing from live config.
"""
from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from cart_recovery import RecoveryConfig
from cart_recovery.core.models import (
    CartItem,
    Channel,
    ContactInfo,
    IdentityKind,
)
from cart_recovery.support.experimentation import (
    CONTENT,
    HOLDOUT,
    build_holdout_experiment,
)
from tests._support import add_guest_cart, add_known_cart, build_runtime


def _add_cart_for_subject(rt, cart_id: str, subject: str):
    rt.users.ensure(
        subject, IdentityKind.KNOWN, ContactInfo(email=f"{cart_id}@example.com")
    )
    rt.carts.create_cart(cart_id, subject)
    rt.carts.add_item(
        cart_id, CartItem("SKU", "Thing", 1, Decimal("100.00"))
    )
    rt.users.grant_consent(subject, Channel.EMAIL)
    return rt.carts.get(cart_id)


class StableSubjectTests(unittest.TestCase):
    def test_promotion_preserves_subject_and_assignment(self) -> None:
        rt = build_runtime(holdout_percent=10)
        cart = add_guest_cart(rt, "g1", email="g@example.com")
        self.assertEqual(cart.user_id, "device-g1")

        holdout = rt.experiments.get(HOLDOUT)
        content = rt.experiments.get(CONTENT)
        before = (rt.experiments.assign(holdout, cart), rt.experiments.assign(content, cart))

        rt.users.promote("device-g1", "user-42")

        # The user was promoted (kind -> KNOWN, account recorded); the stable key and the
        # cart's diversion subject did not change.
        user = rt.users.get("device-g1")
        self.assertEqual(user.kind, IdentityKind.KNOWN)
        self.assertEqual(user.account_ref, "user-42")
        self.assertEqual(cart.user_id, "device-g1")
        after = (rt.experiments.assign(holdout, cart), rt.experiments.assign(content, cart))
        self.assertEqual(before, after)


class AttributionFromLogTests(unittest.TestCase):
    def test_two_carts_for_one_subject_record_separate_holdout_decisions(self) -> None:
        rt = build_runtime(holdout_percent=0)
        _add_cart_for_subject(rt, "c1", "user-42")
        _add_cart_for_subject(rt, "c2", "user-42")

        rt.advance(timedelta(minutes=16))

        records = [e for e in rt.exposures.records if e.experiment == HOLDOUT]
        self.assertEqual({e.cart_id for e in records}, {"c1", "c2"})

    def test_recovery_uses_the_holdout_decision_for_that_cart_and_cycle(self) -> None:
        rt = build_runtime(holdout_percent=0)
        _add_cart_for_subject(rt, "treated", "shared-user")
        rt.advance(timedelta(minutes=16))

        rt.experiments.experiments[HOLDOUT] = build_holdout_experiment(
            RecoveryConfig(holdout_percent=100)
        )
        _add_cart_for_subject(rt, "holdout", "shared-user")
        rt.advance(timedelta(minutes=16))

        rt.carts.purchase("treated")

        self.assertEqual(rt.metrics.recovered_treated, 1)
        self.assertEqual(rt.metrics.recovered_holdout, 0)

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
            self.assertEqual(e.user_id, "user-c1")   # the stable user key
            self.assertEqual(
                e.experiment_version,
                rt.experiments.get(e.experiment).version,
            )


if __name__ == "__main__":
    unittest.main()
