"""Replaying an abandonment event must not create duplicate pending jobs.

Scheduling is idempotent on the job's ``idempotency_key`` (``{cart}:{cycle}:{stage}``):
a re-published ``CartAbandonedEvent`` is a no-op, whether the prior jobs are still
PENDING or have already fired.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta

from cart_recovery import RecoveryConfig, Runtime
from cart_recovery.core.events import CartAbandonedEvent
from cart_recovery.core.models import JobStatus
from cart_recovery.infrastructure.job_store import SqliteJobStore
from tests._support import add_known_cart, build_runtime, single_variant_experiments


class IdempotentSchedulingTests(unittest.TestCase):
    def test_replayed_event_does_not_duplicate_pending_jobs(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon -> one event, 3 jobs
        cart = rt.carts.get("c1")
        self.assertEqual(len(rt.job_store.pending_for_cart("c1")), 3)

        # Replay the exact same derived event.
        rt.bus.publish(CartAbandonedEvent("c1", cart.abandoned_at, cart.cycle))

        self.assertEqual(len(rt.job_store.pending_for_cart("c1")), 3)
        keys = [j.idempotency_key for j in rt.job_store.all_jobs()]
        self.assertEqual(len(keys), len(set(keys)))

    def test_replay_after_fire_does_not_recreate(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("c1")
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))  # fire stage 0
        fired = [j for j in rt.job_store.all_jobs() if j.status is JobStatus.FIRED]
        self.assertEqual(len(fired), 1)

        rt.bus.publish(CartAbandonedEvent("c1", cart.abandoned_at, cart.cycle))
        # The fired stage-0 job is not recreated as a new PENDING duplicate.
        stage0 = [j for j in rt.job_store.all_jobs() if j.stage == 0]
        self.assertEqual(len(stage0), 1)

    def test_sqlite_store_enforces_idempotency_key_uniqueness(self) -> None:
        d = tempfile.mkdtemp()
        path = os.path.join(d, "jobs.db")
        store = SqliteJobStore(path)
        config = RecoveryConfig(holdout_percent=0)
        rt = Runtime(
            config=config,
            job_store=store,
            experiments=single_variant_experiments(config),
        )
        add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))
        cart = rt.carts.get("c1")
        rt.bus.publish(CartAbandonedEvent("c1", cart.abandoned_at, cart.cycle))

        self.assertEqual(len(store.pending_for_cart("c1")), 3)
        store.close()


if __name__ == "__main__":
    unittest.main()
