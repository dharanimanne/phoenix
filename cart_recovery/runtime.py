"""Composition root: wires every component onto one in-memory bus and drives time.

`tick()` (a) runs due abandonment checks and (b) fires due jobs. The injected clock makes
the system reproducible — tests/demo advance time explicitly and assert what fires.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.events import CartPurchasedEvent
from cart_recovery.core.models import JobStatus
from cart_recovery.infrastructure.cart_store import CartStore
from cart_recovery.infrastructure.channels import default_channels
from cart_recovery.infrastructure.clock import Clock, FakeClock
from cart_recovery.infrastructure.event_bus import InMemoryEventBus
from cart_recovery.infrastructure.job_store import InMemoryJobStore, JobStore
from cart_recovery.infrastructure.user_store import UserStore
from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.pipeline.detector import AbandonmentDetector
from cart_recovery.pipeline.dispatcher import NotificationDispatcher
from cart_recovery.pipeline.scheduler import NotificationScheduler
from cart_recovery.pipeline.user_service import UserService
from cart_recovery.support.eligibility import EligibilityEngine
from cart_recovery.support.experimentation import (
    HOLDOUT,
    HOLDOUT_ARM_KEY,
    Experiment,
    ExperimentRegistry,
    ExposureLog,
    build_default_experiments,
)
from cart_recovery.support.metrics import MetricsCollector
from cart_recovery.support.personalization import PersonalizationEngine
from cart_recovery.support.suppression import SuppressionEngine

_DEFAULT_START = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)


class Runtime:
    def __init__(
        self,
        config: Optional[RecoveryConfig] = None,
        clock: Optional[Clock] = None,
        job_store: Optional[JobStore] = None,
        experiments: Optional[dict[str, Experiment]] = None,
        cart_store: Optional[CartStore] = None,
        user_store: Optional[UserStore] = None,
    ) -> None:
        self.config = config or RecoveryConfig()
        self.clock = clock or FakeClock(_DEFAULT_START)
        self.bus = InMemoryEventBus()
        self.metrics = MetricsCollector()
        # Per-assignment lineage — survives experiment retunes, unlike re-derivation.
        self.exposures = ExposureLog()
        # Outcome ledger: (cart_id, cycle) already counted as a recovery, so a redelivered
        # purchase event doesn't inflate the numerator.
        self._recorded_recoveries: set[tuple[str, int]] = set()

        # The user (shopper) aggregate — owner of contact/consent/frequency, keyed on a
        # stable id. Replaces the old per-identity Guardrails.
        self.users = UserService(store=user_store, metrics=self.metrics)
        self.carts = CartService(self.bus, self.clock, self.users, store=cart_store)
        self.experiments = ExperimentRegistry(
            experiments or build_default_experiments(self.config), self.users
        )
        self.job_store = job_store or InMemoryJobStore()
        self.personalization = PersonalizationEngine()
        self.suppression = SuppressionEngine(self.config, self.users)
        self.eligibility = EligibilityEngine(self.config, self.users)
        self.channels = default_channels()

        # Components subscribe to the bus in their constructors.
        self.scheduler = NotificationScheduler(
            self.bus,
            self.carts,
            self.job_store,
            self.experiments,
            self.eligibility,
            self.config,
            self.metrics,
            self.exposures,
        )
        self.detector = AbandonmentDetector(
            self.bus,
            self.carts,
            self.config,
            self.clock,
        )
        self.dispatcher = NotificationDispatcher(
            self.carts,
            self.job_store,
            self.suppression,
            self.experiments,
            self.personalization,
            self.channels,
            self.users,
            self.eligibility,
            self.config,
            self.metrics,
            self.exposures,
        )
        self._wire_purchase_handling()

    def _wire_purchase_handling(self) -> None:
        def on_purchase(event: CartPurchasedEvent) -> None:
            cart = self.carts.get(event.cart_id)
            if cart is None:
                return
            # Proactive teardown of future triggers — an optimisation. The dispatcher's
            # suppression check remains the correctness guarantee if this is ever missed.
            # The count feeds the cancellation-rate health metric (high => we schedule too
            # eagerly and should tune the abandonment threshold).
            cancelled = self.job_store.cancel_pending_for_cart(event.cart_id, event.occurred_at)
            if cancelled:
                self.metrics.record_cancelled(cancelled)
            # Attribution: a purchase on a cart that had been abandoned is a recovery.
            # Attribute by the *stored* holdout assignment (immutable lineage), never by
            # recomputing from live config — config retunes and identity stitching must
            # not retroactively move a subject between control and treatment. A cart with
            # no recorded assignment was never in the experiment, so it isn't attributed.
            #
            # The outcome key is (cart, cycle): one recovery per abandonment cycle, so a
            # redelivered purchase event can't double-count the numerator.
            if cart.cycle > 0:
                outcome_key = (cart.cart_id, cart.cycle)
                if outcome_key in self._recorded_recoveries:
                    return
                arm = self.exposures.arm_for(cart.cart_id, cart.cycle, HOLDOUT, "schedule")
                if arm is not None:
                    self._recorded_recoveries.add(outcome_key)
                    self.metrics.record_recovered(arm == HOLDOUT_ARM_KEY)

        self.bus.subscribe(CartPurchasedEvent, on_purchase)

    # -- operations --------------------------------------------------------- #
    def replay_dead(self, job_id: Optional[str] = None) -> int:
        """Controlled DLQ replay: reset dead-lettered jobs to PENDING so the dispatcher
        re-attempts them (e.g. after a provider outage is resolved). Replays one job when
        ``job_id`` is given, otherwise the whole DLQ. Returns the number requeued."""
        now = self.clock.now()
        targets = [j for j in self.job_store.dead_jobs() if job_id is None or j.job_id == job_id]
        for job in targets:
            job.status = JobStatus.PENDING
            job.attempts = 0
            job.fire_at = now
            job.lease_until = None
            job.last_error = None
            self.job_store.update(job)
        return len(targets)

    # -- driving time ------------------------------------------------------- #
    def tick(self) -> None:
        now = self.clock.now()
        self.detector.run_due_checks(now)
        self.dispatcher.run_due(now)

    def advance(self, delta: timedelta) -> None:
        self.clock.advance(delta)
        self.tick()

    def advance_to(self, when: datetime) -> None:
        self.clock.advance_to(when)
        self.tick()
