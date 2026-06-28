"""Composition root: wires every component onto one in-memory bus and drives time.

`tick()` (a) runs due abandonment checks and (b) fires due jobs. The injected clock makes
the system reproducible — tests/demo advance time explicitly and assert what fires.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.infrastructure.channels import default_channels
from cart_recovery.infrastructure.clock import Clock, FakeClock
from cart_recovery.config import RecoveryConfig
from cart_recovery.pipeline.detector import AbandonmentDetector
from cart_recovery.pipeline.dispatcher import NotificationDispatcher
from cart_recovery.infrastructure.event_bus import InMemoryEventBus
from cart_recovery.core.events import CartPurchasedEvent
from cart_recovery.support.experimentation import (
    HOLDOUT,
    Experiment,
    ExperimentRegistry,
    ExposureLog,
    build_default_experiments,
)
from cart_recovery.infrastructure.job_store import InMemoryJobStore, JobStore
from cart_recovery.support.metrics import MetricsCollector
from cart_recovery.support.personalization import PersonalizationEngine
from cart_recovery.pipeline.scheduler import NotificationScheduler
from cart_recovery.support.suppression import Guardrails, SuppressionEngine

_DEFAULT_START = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)


class Runtime:
    def __init__(
        self,
        config: Optional[RecoveryConfig] = None,
        clock: Optional[Clock] = None,
        job_store: Optional[JobStore] = None,
        experiments: Optional[dict[str, Experiment]] = None,
    ) -> None:
        self.config = config or RecoveryConfig()
        self.clock = clock or FakeClock(_DEFAULT_START)
        self.bus = InMemoryEventBus()
        self.metrics = MetricsCollector()
        # Per-assignment lineage — survives experiment retunes, unlike re-derivation.
        self.exposures = ExposureLog()

        self.carts = CartService(self.bus, self.clock)
        self.experiments = ExperimentRegistry(
            experiments or build_default_experiments(self.config)
        )
        self.job_store = job_store or InMemoryJobStore()
        self.guardrails = Guardrails()
        self.personalization = PersonalizationEngine()
        self.suppression = SuppressionEngine(self.config, self.guardrails)
        self.channels = default_channels()

        # Components subscribe to the bus in their constructors.
        self.scheduler = NotificationScheduler(
            self.bus, self.carts, self.job_store, self.experiments,
            self.config, self.metrics, self.exposures,
        )
        self.detector = AbandonmentDetector(
            self.bus, self.carts, self.config, self.clock,
        )
        self.dispatcher = NotificationDispatcher(
            self.carts, self.job_store, self.suppression, self.experiments,
            self.personalization, self.channels, self.guardrails,
            self.config, self.metrics, self.exposures,
        )
        self._wire_purchase_handling()

    def _wire_purchase_handling(self) -> None:
        def on_purchase(event: CartPurchasedEvent) -> None:
            cart = self.carts.get(event.cart_id)
            if cart is None:
                return
            # Proactive teardown of future triggers — an optimisation. The dispatcher's
            # suppression check remains the correctness guarantee if this is ever missed.
            self.job_store.cancel_pending_for_cart(event.cart_id, event.occurred_at)
            # Attribution: a purchase on a cart that had been abandoned is a recovery.
            if cart.cycle > 0:
                holdout = self.experiments.get(HOLDOUT)
                in_holdout = self.experiments.assign_required(holdout, cart).value
                self.metrics.record_recovered(in_holdout)

        self.bus.subscribe(CartPurchasedEvent, on_purchase)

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
