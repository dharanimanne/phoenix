"""Unit tests for the generic experiment framework (no domain coupling).

These exercise the assignment mechanics directly: weighted arm selection, deterministic
re-derivation (the property the dispatcher relies on to resolve content at trigger time),
weight validation, and independence between experiments.
"""

from __future__ import annotations

import unittest

from cart_recovery.config import RecoveryConfig
from cart_recovery.support.experimentation import (
    EVERYONE,
    Arm,
    Audience,
    DiversionUnit,
    Experiment,
    Operator,
    Rule,
    build_holdout_experiment,
)


class FrameworkTests(unittest.TestCase):
    def test_experiment_has_an_explicit_default_version(self) -> None:
        experiment = Experiment(
            "versioned",
            DiversionUnit.IDENTITY,
            (Arm("only", 100, "value"),),
        )

        self.assertEqual(experiment.version, "v1")

    def test_weights_must_sum_to_100(self) -> None:
        with self.assertRaises(ValueError):
            Experiment(
                "bad",
                DiversionUnit.IDENTITY,
                (Arm("a", 30, "A"), Arm("b", 30, "B")),
            )

    def test_arm_weight_out_of_range_is_rejected(self) -> None:
        # Weights that sum to 100 but lie outside 0..100 would silently route all
        # traffic to one arm; reject them at construction.
        with self.assertRaises(ValueError):
            Experiment(
                "skew",
                DiversionUnit.IDENTITY,
                (Arm("a", -10, "A"), Arm("b", 110, "B")),
            )

    def test_invalid_holdout_percent_fails_fast(self) -> None:
        # A holdout_percent > 100 yields weights like (150, -50); the range check makes
        # this misconfiguration raise instead of silently suppressing every cart.
        with self.assertRaises(ValueError):
            build_holdout_experiment(RecoveryConfig(holdout_percent=150))

    def test_requires_at_least_one_arm(self) -> None:
        with self.assertRaises(ValueError):
            Experiment("empty", DiversionUnit.IDENTITY, ())

    def test_arm_keys_must_be_unique(self) -> None:
        with self.assertRaises(ValueError):
            Experiment(
                "dup",
                DiversionUnit.IDENTITY,
                (Arm("a", 50, "A"), Arm("a", 50, "B")),
            )

    def test_single_full_weight_arm_always_assigned(self) -> None:
        exp = Experiment("only", DiversionUnit.IDENTITY, (Arm("a", 100, "A"),))
        for key in ("k1", "k2", "k3", "anything"):
            self.assertEqual(exp.assign(key, salt="s").key, "a")

    def test_assignment_is_deterministic(self) -> None:
        exp = Experiment(
            "timing",
            DiversionUnit.IDENTITY,
            (Arm("a", 50, "A"), Arm("b", 50, "B")),
        )
        first = exp.assign("user-1", salt="s")
        self.assertEqual(first, exp.assign("user-1", salt="s"))

    def test_weighted_split_respects_proportions(self) -> None:
        exp = Experiment(
            "split",
            DiversionUnit.IDENTITY,
            (Arm("a", 70, "A"), Arm("b", 30, "B")),
        )
        keys = [f"user-{i}" for i in range(2000)]
        a = sum(1 for k in keys if exp.assign(k, salt="s").key == "a")
        share = a / len(keys)
        self.assertTrue(0.66 <= share <= 0.74, f"share of arm a was {share}")

    def test_experiments_bucket_independently(self) -> None:
        # Same arm shape + same key, different experiment name -> independent draws.
        # Not guaranteed to differ for any single key, but over many keys the two
        # experiments must disagree at least sometimes (else they're coupled).
        arms = (Arm("a", 50, "A"), Arm("b", 50, "B"))
        e1 = Experiment("exp1", DiversionUnit.IDENTITY, arms)
        e2 = Experiment("exp2", DiversionUnit.IDENTITY, arms)
        disagreements = sum(
            1
            for i in range(200)
            if e1.assign(f"k{i}", salt="s").key != e2.assign(f"k{i}", salt="s").key
        )
        self.assertGreater(disagreements, 0)


class TargetingTests(unittest.TestCase):
    def test_rule_equality(self) -> None:
        rule = Rule("identity_kind", Operator.EQ, "known")
        self.assertTrue(rule.matches({"identity_kind": "known"}))
        self.assertFalse(rule.matches({"identity_kind": "guest"}))

    def test_rule_membership(self) -> None:
        rule = Rule("country", Operator.IN, {"US", "CA"})
        self.assertTrue(rule.matches({"country": "CA"}))
        self.assertFalse(rule.matches({"country": "GB"}))

    def test_rule_comparison(self) -> None:
        rule = Rule("cart_value", Operator.GTE, 100)
        self.assertTrue(rule.matches({"cart_value": 100}))
        self.assertTrue(rule.matches({"cart_value": 250}))
        self.assertFalse(rule.matches({"cart_value": 99}))

    def test_missing_attribute_fails_the_rule(self) -> None:
        rule = Rule("country", Operator.EQ, "US")
        self.assertFalse(rule.matches({"identity_kind": "known"}))

    def test_audience_ands_all_rules(self) -> None:
        audience = Audience(
            (
                Rule("country", Operator.IN, {"US", "CA"}),
                Rule("identity_kind", Operator.EQ, "known"),
            )
        )
        self.assertTrue(audience.matches({"country": "US", "identity_kind": "known"}))
        self.assertFalse(audience.matches({"country": "US", "identity_kind": "guest"}))
        self.assertFalse(audience.matches({"country": "GB", "identity_kind": "known"}))

    def test_empty_audience_matches_everyone(self) -> None:
        self.assertTrue(EVERYONE.matches({}))
        self.assertTrue(Audience().matches({"anything": "at all"}))

    def test_experiment_defaults_to_universal_audience(self) -> None:
        exp = Experiment("t", DiversionUnit.IDENTITY, (Arm("a", 100, "A"),))
        self.assertTrue(exp.eligible({}))

    def test_experiment_eligible_respects_audience(self) -> None:
        exp = Experiment(
            "t",
            DiversionUnit.IDENTITY,
            (Arm("a", 100, "A"),),
            audience=Audience((Rule("country", Operator.EQ, "US"),)),
        )
        self.assertTrue(exp.eligible({"country": "US"}))
        self.assertFalse(exp.eligible({"country": "GB"}))


if __name__ == "__main__":
    unittest.main()
