"""Persistence: scheduled triggers survive a process restart when backed by SQLite,
satisfying the brief's 'persisted jobs/tasks' requirement."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta

from cart_recovery import RecoveryConfig, Runtime
from cart_recovery.infrastructure.job_store import SqliteJobStore
from tests._support import add_known_cart, single_variant_experiments


class PersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.mkdtemp()
        self._path = os.path.join(self._dir, "jobs.db")

    def _runtime(self, store: SqliteJobStore) -> Runtime:
        config = RecoveryConfig(holdout_percent=0)
        return Runtime(
            config=config,
            job_store=store,
            experiments=single_variant_experiments(config),
        )

    def test_jobs_survive_restart(self) -> None:
        store1 = SqliteJobStore(self._path)
        rt1 = self._runtime(store1)
        add_known_cart(rt1)
        rt1.advance(timedelta(minutes=16))
        self.assertEqual(len(store1.pending_for_cart("c1")), 3)
        store1.close()

        # Simulate a process restart: a brand-new store over the same file.
        store2 = SqliteJobStore(self._path)
        survived = store2.pending_for_cart("c1")
        self.assertEqual(len(survived), 3)

        # And they remain claimable/fireable after the restart.
        earliest = min(j.fire_at for j in survived)
        claimed = store2.claim_due(earliest, timedelta(minutes=5))
        self.assertGreaterEqual(len(claimed), 1)
        store2.close()


if __name__ == "__main__":
    unittest.main()
