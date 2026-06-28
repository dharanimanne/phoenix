"""A failing send must not poison the batch, and exhausted jobs land in a replayable DLQ.

When a provider raises mid-batch, that one job is retried/dead-lettered in isolation and
every other claimed job still fires. A permanent error dead-letters immediately; a DEAD
job can be replayed once the underlying problem is fixed.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import Channel, JobStatus
from cart_recovery.infrastructure.channels import PermanentDeliveryError, SendResult
from cart_recovery.support.experimentation import CONTENT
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


class FailureIsolationTests(unittest.TestCase):
    def test_one_raising_send_does_not_block_siblings(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(Channel.EMAIL, RuntimeError("boom"))
        # A (email -> raises) and B (push -> works) come due in the same batch.
        add_known_cart(rt, "a", email="a@example.com", push_token=None)
        add_known_cart(rt, "b", email=None, push_token="tok-b")
        rt.advance(timedelta(minutes=16))
        anchor = rt.carts.get("a").abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))

        # B fired despite A raising; no exception escaped run_due.
        sent = [m.channel for _, m in rt.dispatcher.outbox]
        self.assertIn(Channel.PUSH, sent)
        self.assertNotIn(Channel.EMAIL, sent)
        # A was retried in isolation: attempts incremented, still PENDING.
        a_jobs = [j for j in rt.job_store.all_jobs() if j.cart_id == "a" and j.stage == 0]
        self.assertEqual(a_jobs[0].attempts, 1)
        self.assertEqual(a_jobs[0].status, JobStatus.PENDING)

    def test_permanent_error_dead_letters_immediately(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(
            Channel.EMAIL, PermanentDeliveryError("invalid address")
        )
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("c1")
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        dead = [j for j in rt.job_store.all_jobs() if j.status is JobStatus.DEAD]
        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0].attempts, 1)  # no pointless retries on a permanent error
        # A permanent delivery failure is a hard bounce — captured synchronously.
        self.assertEqual(rt.metrics.bounced, 1)
        self.assertGreater(rt.metrics.bounce_rate, 0.0)

    def test_failed_send_does_not_record_content_exposure(self) -> None:
        rt = build_runtime()
        rt.channels[Channel.EMAIL] = _RaisingChannel(
            Channel.EMAIL, RuntimeError("outage")
        )
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))

        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        self.assertFalse(any(e.experiment == CONTENT for e in rt.exposures.records))

    def test_dead_job_is_replayable(self) -> None:
        rt = build_runtime(max_attempts=2)
        rt.channels[Channel.EMAIL] = _RaisingChannel(Channel.EMAIL, RuntimeError("outage"))
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("c1")
        # Drive it to DEAD: fail, back off, fail again.
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))
        rt.advance(timedelta(minutes=2))
        self.assertTrue(any(j.status is JobStatus.DEAD for j in rt.job_store.all_jobs()))

        # Outage resolved; replay the DLQ.
        from cart_recovery.infrastructure.channels import EmailChannel
        rt.channels[Channel.EMAIL] = EmailChannel()
        replayed = rt.replay_dead()
        self.assertEqual(replayed, 1)
        rt.tick()
        self.assertEqual(len(rt.dispatcher.outbox), 1)  # finally delivered


if __name__ == "__main__":
    unittest.main()
