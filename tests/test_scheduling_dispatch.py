"""Dispatch: each reminder stage fires exactly once at its offset, re-ticking the same
instant does not refire, and the message is personalised at trigger time."""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import Channel, JobStatus
from tests._support import add_known_cart, build_runtime


class DispatchTests(unittest.TestCase):
    def _abandon(self, rt):
        add_known_cart(rt)
        rt.advance(timedelta(minutes=16))
        return rt.carts.get("c1")

    def test_stages_fire_once_each_and_are_idempotent(self) -> None:
        rt = build_runtime()
        anchor = self._abandon(rt).abandoned_at

        rt.advance_to(anchor + timedelta(minutes=30))   # stage 0
        self.assertEqual(len(rt.dispatcher.outbox), 1)

        rt.tick()  # re-tick same instant -> no double fire
        self.assertEqual(len(rt.dispatcher.outbox), 1)

        rt.advance_to(anchor + timedelta(hours=1))      # stage 1
        self.assertEqual(len(rt.dispatcher.outbox), 2)

        rt.advance_to(anchor + timedelta(hours=24))     # stage 2
        self.assertEqual(len(rt.dispatcher.outbox), 3)

        fired = [j for j in rt.job_store.all_jobs() if j.status is JobStatus.FIRED]
        self.assertEqual(len(fired), 3)

    def test_message_is_personalised(self) -> None:
        rt = build_runtime()
        anchor = self._abandon(rt).abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))

        _, message = rt.dispatcher.outbox[0]
        self.assertEqual(message.channel, Channel.EMAIL)  # only reachable channel
        self.assertIn("Sam", message.body)
        self.assertIn("Wool Coat", message.body)

    def test_idempotency_key_shape(self) -> None:
        rt = build_runtime()
        self._abandon(rt)
        keys = sorted(j.idempotency_key for j in rt.job_store.all_jobs())
        self.assertEqual(keys, ["c1:1:0", "c1:1:1", "c1:1:2"])

    def test_only_latest_stage_fires_when_multiple_stages_are_overdue(self) -> None:
        rt = build_runtime()
        cart = self._abandon(rt)

        rt.advance_to(cart.abandoned_at + timedelta(hours=24))

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        fired_job, _ = rt.dispatcher.outbox[0]
        self.assertEqual(fired_job.stage, 2)
        superseded = [
            j for j in rt.job_store.all_jobs() if j.last_error == "superseded"
        ]
        self.assertEqual({j.stage for j in superseded}, {0, 1})
        self.assertTrue(all(j.status is JobStatus.SKIPPED for j in superseded))


if __name__ == "__main__":
    unittest.main()
