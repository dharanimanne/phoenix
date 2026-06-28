"""Durable end-to-end recovery: a scheduled trigger still fires after a full restart.

The original implementation persisted only jobs, so a job that survived a restart fired
into the void (its cart, consent, and frequency state were gone) and was suppressed as
`cart_missing`. Here the authoritative cart state and the cross-identity guardrails
(consent / opt-out / daily sends) are persisted too, so a brand-new Runtime over the same
files rehydrates everything the dispatcher needs and the reminder actually goes out.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta

from cart_recovery import RecoveryConfig, Runtime
from cart_recovery.infrastructure.cart_store import SqliteCartStore
from cart_recovery.infrastructure.guardrails_store import SqliteGuardrailsStore
from cart_recovery.infrastructure.job_store import SqliteJobStore
from tests._support import add_known_cart, single_variant_experiments


class DurableRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        d = tempfile.mkdtemp()
        self._jobs = os.path.join(d, "jobs.db")
        self._carts = os.path.join(d, "carts.db")
        self._guard = os.path.join(d, "guard.db")
        self._open: list = []

    def tearDown(self) -> None:
        for store in self._open:
            store.close()

    def _runtime(self) -> Runtime:
        config = RecoveryConfig(holdout_percent=0)
        jobs, carts, guard = (
            SqliteJobStore(self._jobs),
            SqliteCartStore(self._carts),
            SqliteGuardrailsStore(self._guard),
        )
        self._open += [jobs, carts, guard]
        return Runtime(
            config=config,
            job_store=jobs,
            cart_store=carts,
            guardrails_store=guard,
            experiments=single_variant_experiments(config),
        )

    def test_scheduled_job_fires_after_full_runtime_restart(self) -> None:
        rt1 = self._runtime()
        add_known_cart(rt1, "c1")
        rt1.advance(timedelta(minutes=16))  # abandon + schedule 3 reminders
        anchor = rt1.carts.get("c1").abandoned_at
        self.assertEqual(len(rt1.job_store.pending_for_cart("c1")), 3)

        # Full restart: brand-new Runtime over the same files. Nothing carried in memory.
        rt2 = self._runtime()
        self.assertIsNotNone(rt2.carts.get("c1"))           # cart rehydrated
        self.assertTrue(rt2.eligibility.eligible_channels(rt2.carts.get("c1")))  # consent too

        rt2.advance_to(anchor + timedelta(minutes=30))      # first reminder due
        self.assertEqual(len(rt2.dispatcher.outbox), 1)     # it actually fired
        self.assertEqual(rt2.metrics.skipped.get("cart_missing", 0), 0)

    def test_consent_revocation_survives_restart(self) -> None:
        from cart_recovery.core.models import Channel

        rt1 = self._runtime()
        cart = add_known_cart(rt1, "c1")
        rt1.guardrails.revoke_consent(cart.identity.ref, Channel.EMAIL)
        rt1.advance(timedelta(minutes=16))  # ineligible -> nothing scheduled
        self.assertEqual(rt1.job_store.pending_for_cart("c1"), [])

        # After restart the withdrawal is still in force (not silently re-enabled).
        rt2 = self._runtime()
        self.assertFalse(rt2.guardrails.has_consent("user-c1", Channel.EMAIL))
        self.assertEqual(rt2.eligibility.eligible_channels(rt2.carts.get("c1")), [])


if __name__ == "__main__":
    unittest.main()
