"""Spike safety: delay, don't miss.

We deliberately do not rate-limit. When a burst of triggers all come due at once, the
dispatcher drains them in bounded batches (``claim_due(limit=...)``) across ticks — so a
spike is *delayed*, never dropped — and the lease + idempotency keys guarantee no job is
sent twice. This test codifies that guarantee.
"""

from __future__ import annotations

import unittest
from datetime import timedelta

from tests._support import add_known_cart, build_runtime


class NoMissUnderSpikeTests(unittest.TestCase):
    def test_simultaneous_burst_all_fires_across_ticks(self) -> None:
        rt = build_runtime()
        n = 250  # > the claim_due batch cap of 100, so one tick can't drain it
        for i in range(n):
            add_known_cart(rt, f"c{i}", email=f"u{i}@example.com")

        # All carts share an anchor (clock is fixed during setup) -> all abandon together.
        rt.advance(timedelta(minutes=16))
        pending = sum(len(rt.job_store.pending_for_cart(f"c{i}")) for i in range(n))
        self.assertEqual(pending, n * 3)  # 3 reminders each, all scheduled

        # The first reminders all come due at the same instant.
        anchor = rt.carts.get("c0").abandoned_at
        rt.advance_to(anchor + timedelta(minutes=30))  # tick 1 (bounded batch)
        ticks = 1
        while len(rt.dispatcher.outbox) < n and ticks < 20:
            rt.tick()  # same instant; drains the next batch
            ticks += 1

        # Every one of the burst eventually fired — delayed across batches, never missed.
        self.assertEqual(len(rt.dispatcher.outbox), n)
        self.assertGreater(ticks, 1, "a >100 burst must take more than one batch")

        # No double-sends, and only the first reminder (stage 0) has fired so far.
        keys = [job.idempotency_key for job, _ in rt.dispatcher.outbox]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(k.endswith(":0") for k in keys))


if __name__ == "__main__":
    unittest.main()
