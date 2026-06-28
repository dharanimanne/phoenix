"""Operational observability: guardrail (opt-out, cost) and system-health (cancellation
rate, dispatch lag) metrics are recorded as the pipeline runs.

These are the signals an on-call/marketing owner watches: customer friction (opt-outs),
spend (cost), and whether the scheduler is well-tuned (cancellation rate, lag).
"""
from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from cart_recovery.core.models import Channel
from tests._support import add_known_cart, build_runtime


class GuardrailMetricsTests(unittest.TestCase):
    def test_opt_out_is_counted_once(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.users.opt_out("user-c1")
        rt.users.opt_out("user-c1")  # idempotent — must not double-count
        self.assertEqual(rt.metrics.opted_out, 1)

    def test_cost_accumulates_per_fired_send(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")  # email-only handle
        rt.advance(timedelta(minutes=16))
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))  # stage 0
        rt.advance_to(cart.abandoned_at + timedelta(hours=1))     # stage 1

        self.assertEqual(len(rt.dispatcher.outbox), 2)
        expected = rt.config.channel_send_cost[Channel.EMAIL] * 2
        self.assertEqual(rt.metrics.notification_cost_total, expected)
        self.assertGreater(rt.metrics.notification_cost_total, Decimal("0"))


class SystemHealthMetricsTests(unittest.TestCase):
    def test_purchase_cancellation_is_counted(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))   # abandon + schedule 3 reminders
        self.assertEqual(rt.metrics.scheduled, 3)

        rt.carts.purchase("c1")             # tears down the 3 pending triggers
        self.assertEqual(rt.metrics.cancelled_after_scheduling, 3)
        self.assertEqual(rt.metrics.cancellation_rate, 1.0)

    def test_dispatch_lag_is_measured_when_a_job_fires_late(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        # Fire stage 0 five minutes after it was due -> ~300s of dispatch lag.
        rt.advance_to(cart.abandoned_at + timedelta(minutes=35))

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        self.assertGreaterEqual(rt.metrics.lag_max_seconds, 300.0)
        self.assertGreater(rt.metrics.avg_lag_seconds, 0.0)


if __name__ == "__main__":
    unittest.main()
