"""Audience targeting end-to-end: an experiment that enrolls only a subset of carts.

Targeting is evaluated by the registry against attributes pulled off the cart (country
from the profile, language from locale, known-vs-guest, cart value). A cart outside the
audience is *not enrolled* —
``assign`` returns None and the caller falls back to system-default behavior.
"""
from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import (
    CartItem,
    Channel,
    ContactInfo,
    IdentityKind,
)
from cart_recovery import Runtime
from cart_recovery.support.experimentation import (
    CONTENT,
    HOLDOUT,
    TIMING,
    Arm,
    Audience,
    ContentPayload,
    DiversionUnit,
    Experiment,
    ExperimentRegistry,
    Operator,
    Rule,
    build_default_experiments,
    build_holdout_experiment,
    build_timing_experiment,
)
from tests._support import build_runtime


def _targeted_experiment() -> Experiment[str]:
    """Known shoppers in US/CA with a cart worth >= 100."""
    return Experiment(
        "promo",
        DiversionUnit.IDENTITY,
        (Arm("a", 50, "A"), Arm("b", 50, "B")),
        audience=Audience(
            (
                Rule("country", Operator.IN, {"US", "CA"}),
                Rule("identity_kind", Operator.EQ, "known"),
                Rule("cart_value", Operator.GTE, Decimal("100")),
            )
        ),
    )


class TargetingIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rt = build_runtime()
        self.registry = ExperimentRegistry(
            {"promo": _targeted_experiment()}, self.rt.users
        )
        self.exp = self.registry.get("promo")

    def _make_cart(
        self,
        cart_id: str,
        *,
        kind: IdentityKind = IdentityKind.KNOWN,
        country: str = "US",
        price: str = "180.00",
    ):
        user_id = f"ref-{cart_id}"
        self.rt.users.ensure(
            user_id, kind, ContactInfo(email="x@example.com", country=country)
        )
        self.rt.carts.create_cart(cart_id, user_id)
        self.rt.carts.add_item(cart_id, CartItem("SKU", "Thing", 1, Decimal(price)))
        return self.rt.carts.get(cart_id)

    def test_eligible_cart_is_enrolled(self) -> None:
        cart = self._make_cart("c-us-known")
        arm = self.registry.assign(self.exp, cart)
        self.assertIsNotNone(arm)
        self.assertIn(arm.key, {"a", "b"})

    def test_wrong_country_not_enrolled(self) -> None:
        cart = self._make_cart("c-gb", country="GB")
        self.assertIsNone(self.registry.assign(self.exp, cart))

    def test_guest_not_enrolled(self) -> None:
        cart = self._make_cart("c-guest", kind=IdentityKind.GUEST)
        self.assertIsNone(self.registry.assign(self.exp, cart))

    def test_low_value_not_enrolled(self) -> None:
        cart = self._make_cart("c-cheap", price="40.00")
        self.assertIsNone(self.registry.assign(self.exp, cart))

    def test_assign_required_raises_when_excluded(self) -> None:
        cart = self._make_cart("c-gb2", country="GB")
        with self.assertRaises(ValueError):
            self.registry.assign_required(self.exp, cart)

    def test_enrollment_is_deterministic(self) -> None:
        cart = self._make_cart("c-stable")
        self.assertEqual(
            self.registry.assign(self.exp, cart),
            self.registry.assign(self.exp, cart),
        )


class ConditionalTimingCatalogTests(unittest.TestCase):
    def test_default_timing_is_conditional_on_high_value_known(self) -> None:
        exp = build_default_experiments(RecoveryConfig(high_value_threshold=Decimal("150")))[
            TIMING
        ]
        self.assertTrue(
            exp.eligible({"identity_kind": "known", "cart_value": Decimal("410")})
        )
        self.assertFalse(  # guests excluded even when valuable
            exp.eligible({"identity_kind": "guest", "cart_value": Decimal("410")})
        )
        self.assertFalse(  # low-value excluded even for known shoppers
            exp.eligible({"identity_kind": "known", "cart_value": Decimal("50")})
        )

    def test_timing_has_three_cadence_arms(self) -> None:
        exp = build_timing_experiment(RecoveryConfig())
        self.assertEqual({a.key for a in exp.arms}, {"control", "accelerated", "relaxed"})

    def test_threshold_comes_from_config(self) -> None:
        exp = build_timing_experiment(RecoveryConfig(high_value_threshold=Decimal("500")))
        self.assertFalse(
            exp.eligible({"identity_kind": "known", "cart_value": Decimal("410")})
        )


class ConditionalTimingSchedulingTests(unittest.TestCase):
    """End-to-end: enrolled carts get an experiment cadence; others fall back to default."""

    def _runtime(self) -> Runtime:
        config = RecoveryConfig(holdout_percent=0, high_value_threshold=Decimal("150"))
        order = (Channel.EMAIL, Channel.PUSH, Channel.SMS)
        return Runtime(
            config=config,
            experiments={
                HOLDOUT: build_holdout_experiment(config),
                TIMING: build_timing_experiment(config),
                CONTENT: Experiment(
                    CONTENT, DiversionUnit.IDENTITY,
                    (Arm("control", 100, ContentPayload("control", order)),),
                ),
            },
        )

    def _add_cart(self, rt, cart_id, *, kind, price):
        user_id = f"ref-{cart_id}"
        rt.users.ensure(
            user_id, kind,
            ContactInfo(email="x@example.com", first_name="Sam", locale="en-US"),
        )
        rt.carts.create_cart(cart_id, user_id)
        rt.carts.add_item(cart_id, CartItem("SKU", "Thing", 1, Decimal(price)))
        # A handle is reachability, not consent — grant it so the cart is eligible.
        rt.users.grant_consent(user_id, Channel.EMAIL)

    def test_high_value_known_cart_is_enrolled_in_a_cadence(self) -> None:
        rt = self._runtime()
        self._add_cart(rt, "hv", kind=IdentityKind.KNOWN, price="410.00")
        rt.advance(timedelta(minutes=16))

        arms = rt.experiments.assignments(rt.carts.get("hv"))
        self.assertIn(TIMING, arms)
        self.assertIn(arms[TIMING], {"control", "accelerated", "relaxed"})
        self.assertEqual(len(rt.job_store.pending_for_cart("hv")), 3)

    def test_low_value_cart_falls_back_to_default_offsets(self) -> None:
        rt = self._runtime()
        self._add_cart(rt, "lv", kind=IdentityKind.KNOWN, price="40.00")
        rt.advance(timedelta(minutes=16))

        arms = rt.experiments.assignments(rt.carts.get("lv"))
        self.assertNotIn(TIMING, arms)  # not in the experiment
        # Still scheduled — the default reminder cadence applies.
        self.assertEqual(len(rt.job_store.pending_for_cart("lv")), 3)


if __name__ == "__main__":
    unittest.main()
