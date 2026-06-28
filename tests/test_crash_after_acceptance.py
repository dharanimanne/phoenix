"""A bookkeeping failure after the provider accepts must not re-deliver (reviewer concern #2).

The old order marked the job FIRED and then updated cart / user / exposure / metrics as
independent writes. If one of those later writes raised, the broad exception handler pushed
the *already-delivered* job back to PENDING, and a retry sent it again. Now, once the provider
accepts, FIRED is terminal: the remaining bookkeeping runs best-effort behind a guard, and the
retry path refuses to revert a FIRED job, so an interrupted post-send never double-sends.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import JobStatus
from tests._support import add_known_cart, build_runtime


class CrashAfterAcceptanceTests(unittest.TestCase):
    def test_post_send_failure_leaves_job_fired_and_does_not_resend(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon + schedule
        anchor = rt.carts.get("c1").abandoned_at

        # Inject a failure in post-send bookkeeping: record_notification raises *after* the
        # provider has already accepted the send.
        def boom(*_a, **_k):
            raise RuntimeError("simulated store outage after provider acceptance")

        rt.carts.record_notification = boom  # type: ignore[assignment]

        rt.advance_to(anchor + timedelta(minutes=30))  # first reminder fires

        # The send happened exactly once and the job is terminally FIRED, not re-pended.
        self.assertEqual(len(rt.dispatcher.outbox), 1)
        fired = [j for j in rt.job_store.all_jobs() if j.status is JobStatus.FIRED]
        self.assertEqual(len(fired), 1)
        self.assertEqual(
            [j for j in rt.job_store.all_jobs()
             if j.stage == 0 and j.status is JobStatus.PENDING],
            [],
        )

        # A later tick must not resend the delivered stage.
        rt.advance(timedelta(minutes=1))
        self.assertEqual(len(rt.dispatcher.outbox), 1)


if __name__ == "__main__":
    unittest.main()
