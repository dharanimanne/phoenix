"""A replayed abandonment must not double-count experiment metrics (review finding 3).

Jobs and exposures dedupe on the idempotency key, but the scheduler used to record the
holdout exposure and increment the eligible-treated denominator on *every* invocation,
before the deduplicating job insert. Replaying one ``CartAbandonedEvent`` therefore moved
the denominator from 1 to 2 while the job count stayed at 3 — biasing the incremental-
recovery rate. Recording is now idempotent per ``{cart_id, cycle}``.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.events import CartAbandonedEvent
from tests._support import add_known_cart, build_runtime


class ReplayIdempotentMetricsTests(unittest.TestCase):
    def test_replayed_abandonment_does_not_double_count_metrics(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon + schedule once

        treated = rt.metrics.abandoned_eligible_treated
        exposures = dict(rt.metrics.exposures)
        scheduled = rt.metrics.scheduled
        jobs = len(rt.job_store.all_jobs())
        self.assertEqual(treated, 1)
        self.assertEqual(jobs, 3)

        # Replay the exact abandonment event the detector already emitted.
        cart = rt.carts.get("c1")
        rt.bus.publish(
            CartAbandonedEvent(
                cart_id="c1", abandoned_at=cart.abandoned_at, cycle=cart.cycle
            )
        )

        # Jobs already deduped on the idempotency key; the denominator, exposures, and
        # scheduled counter must be just as idempotent.
        self.assertEqual(len(rt.job_store.all_jobs()), jobs)
        self.assertEqual(rt.metrics.abandoned_eligible_treated, treated)
        self.assertEqual(dict(rt.metrics.exposures), exposures)
        self.assertEqual(rt.metrics.scheduled, scheduled)


if __name__ == "__main__":
    unittest.main()
