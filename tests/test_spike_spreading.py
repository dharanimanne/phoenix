"""Spike smoothing: deterministic per-job jitter spreads a synchronized burst, and an
optional per-channel tick budget throttles (delays, never drops) provider load.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.support.experimentation import CONTENT
from tests._support import add_known_cart, build_runtime


class JitterSpreadTests(unittest.TestCase):
    def test_per_job_jitter_spreads_a_synchronized_burst(self) -> None:
        rt = build_runtime(jitter_window=timedelta(minutes=10))
        n = 50
        for i in range(n):
            add_known_cart(rt, f"c{i}", email=f"u{i}@example.com")
        rt.advance(timedelta(minutes=16))  # all abandon together -> scheduled with jitter

        stage0_fire_ats = {
            j.fire_at
            for i in range(n)
            for j in rt.job_store.pending_for_cart(f"c{i}")
            if j.stage == 0
        }
        # Without per-job jitter every stage-0 reminder lands on the same instant (1).
        self.assertGreater(len(stage0_fire_ats), 1)

    def test_jitter_is_deterministic(self) -> None:
        # Same key + window must always produce the same fire time (reproducibility).
        def fire_at_for_c0():
            rt = build_runtime(jitter_window=timedelta(minutes=10))
            add_known_cart(rt, "c0", email="u0@example.com")
            rt.advance(timedelta(minutes=16))
            return next(
                j.fire_at for j in rt.job_store.pending_for_cart("c0") if j.stage == 0
            )

        self.assertEqual(fire_at_for_c0(), fire_at_for_c0())


class ChannelThrottleTests(unittest.TestCase):
    def test_per_channel_tick_budget_delays_not_drops(self) -> None:
        rt = build_runtime(max_sends_per_channel_per_tick=1)
        add_known_cart(rt, "a", email="a@example.com")
        add_known_cart(rt, "b", email="b@example.com")
        rt.advance(timedelta(minutes=16))
        anchor = rt.carts.get("a").abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))  # both due; budget allows one

        self.assertEqual(len(rt.dispatcher.outbox), 1)
        content_records = [e for e in rt.exposures.records if e.experiment == CONTENT]
        self.assertEqual(len(content_records), 1)
        rt.tick()  # next tick drains the deferred one
        self.assertEqual(len(rt.dispatcher.outbox), 2)


if __name__ == "__main__":
    unittest.main()
