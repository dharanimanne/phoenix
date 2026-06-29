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
from cart_recovery.infrastructure.channels import PermanentDeliveryError, SendResult
from tests._support import add_known_cart, build_runtime


class _RaisingChannel:
    """A channel whose send always raises — models a provider outage / client bug."""

    def __init__(self, channel: Channel, exc: Exception) -> None:
        self._channel = channel
        self._exc = exc

    @property
    def channel(self) -> Channel:
        return self._channel

    def send(self, contact, message, idempotency_key) -> SendResult:
        raise self._exc


class _RejectingChannel:
    """A channel whose send soft-rejects — provider returns ok=False (the retry path)."""

    def __init__(self, channel: Channel, error: str = "rejected") -> None:
        self._channel = channel
        self._error = error

    @property
    def channel(self) -> Channel:
        return self._channel

    def send(self, contact, message, idempotency_key) -> SendResult:
        return SendResult(ok=False, error=self._error)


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
        rt.advance_to(cart.abandoned_at + timedelta(hours=1))  # stage 1

        self.assertEqual(len(rt.dispatcher.outbox), 2)
        expected = rt.config.channel_send_cost[Channel.EMAIL] * 2
        self.assertEqual(rt.metrics.notification_cost_total, expected)
        self.assertGreater(rt.metrics.notification_cost_total, Decimal("0"))


class SystemHealthMetricsTests(unittest.TestCase):
    def test_purchase_cancellation_is_counted(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon + schedule 3 reminders
        self.assertEqual(rt.metrics.scheduled, 3)

        rt.carts.purchase("c1")  # tears down the 3 pending triggers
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


class PerChannelFailureMetricsTests(unittest.TestCase):
    """Failures and sends carry a per-channel dimension so a flaky provider is observable."""

    def _abandon_and_fire(self, rt, cart) -> None:
        rt.advance(timedelta(minutes=16))
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

    def test_transient_raise_is_attributed_to_its_channel(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(Channel.EMAIL, RuntimeError("outage"))
        cart = add_known_cart(rt, "c1")  # email-only handle
        self._abandon_and_fire(rt, cart)

        self.assertEqual(rt.metrics.channel_failures[(Channel.EMAIL.value, "transient")], 1)
        self.assertEqual(rt.metrics.channel_failures[(Channel.EMAIL.value, "permanent")], 0)

    def test_soft_reject_is_a_transient_channel_failure(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RejectingChannel(Channel.EMAIL)
        cart = add_known_cart(rt, "c1")
        self._abandon_and_fire(rt, cart)

        self.assertEqual(rt.metrics.channel_failures[(Channel.EMAIL.value, "transient")], 1)

    def test_permanent_error_is_attributed_and_still_counts_globally(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(
            Channel.EMAIL, PermanentDeliveryError("invalid address")
        )
        cart = add_known_cart(rt, "c1")
        self._abandon_and_fire(rt, cart)

        # New per-channel dimension...
        self.assertEqual(rt.metrics.channel_failures[(Channel.EMAIL.value, "permanent")], 1)
        # ...is additive: the global bounce counter is untouched.
        self.assertEqual(rt.metrics.bounced, 1)

    def test_successful_fire_counts_a_per_channel_send(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")  # email-only handle
        self._abandon_and_fire(rt, cart)

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        self.assertEqual(rt.metrics.channel_sends[Channel.EMAIL.value], 1)

    def test_failure_and_send_are_isolated_per_channel_in_a_mixed_batch(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(Channel.EMAIL, RuntimeError("boom"))
        # A (email -> raises) and B (push -> works) come due in the same batch.
        add_known_cart(rt, "a", email="a@example.com", push_token=None)
        add_known_cart(rt, "b", email=None, push_token="tok-b")
        rt.advance(timedelta(minutes=16))
        anchor = rt.carts.get("a").abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))

        self.assertEqual(rt.metrics.channel_failures[(Channel.EMAIL.value, "transient")], 1)
        self.assertEqual(rt.metrics.channel_failures[(Channel.PUSH.value, "transient")], 0)
        self.assertEqual(rt.metrics.channel_sends[Channel.PUSH.value], 1)
        self.assertEqual(rt.metrics.channel_sends[Channel.EMAIL.value], 0)


if __name__ == "__main__":
    unittest.main()
