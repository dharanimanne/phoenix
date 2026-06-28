"""Dumb, time-indexed scheduler: one persisted job per reminder stage on abandonment.

Respects the holdout, only schedules contactable carts, and places each job at
`abandoned_at + offset`. Stores only `{cart, stage, cycle, fire_at, idempotency_key}` —
channel/content/variant are resolved late by the dispatcher, so creative/channel
experiments change without rescheduling.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import timedelta

from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import NotificationJob
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.core.events import CartAbandonedEvent
from cart_recovery.core.models import Cart
from cart_recovery.support.experimentation import (
    HOLDOUT,
    TIMING,
    ExperimentRegistry,
    ExposureLog,
    record_exposure,
)
from cart_recovery.infrastructure.job_store import JobStore
from cart_recovery.support.eligibility import EligibilityEngine, Ineligibility
from cart_recovery.support.metrics import MetricsCollector

logger = logging.getLogger(__name__)


class NotificationScheduler:
    def __init__(
        self,
        bus: EventBus,
        carts: CartService,
        job_store: JobStore,
        experiments: ExperimentRegistry,
        eligibility: EligibilityEngine,
        config: RecoveryConfig,
        metrics: MetricsCollector,
        exposures: ExposureLog,
    ) -> None:
        self._bus = bus
        self._carts = carts
        self._job_store = job_store
        self._experiments = experiments
        self._eligibility = eligibility
        self._config = config
        self._metrics = metrics
        self._exposures = exposures
        bus.subscribe(CartAbandonedEvent, self.on_abandoned)

    def _jitter_for(self, idempotency_key: str) -> timedelta:
        """Deterministic per-job spread: hash(key) mod the configured window. Reuses the
        same sha256 bucketing idiom as experiment assignment, so it's reproducible."""
        window = int(self._config.jitter_window.total_seconds())
        if window <= 0:
            return timedelta(0)
        digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
        return timedelta(seconds=int(digest, 16) % window)

    def on_abandoned(self, event: CartAbandonedEvent) -> None:
        cart = self._carts.get(event.cart_id)
        if cart is None or not cart.has_items():
            return

        # Eligibility-first: establish that we may lawfully contact this cart on *some*
        # channel (reachable + consented + in-jurisdiction) BEFORE randomising it into the
        # experiment or counting it in the eligible-abandoned denominator. An ineligible
        # cart never belongs in the experiment's numerator or denominator.
        # (A production system hands these off to a retargeting/ads audience instead.)
        if not self._eligibility.eligible_channels(cart):
            reason = self._eligibility.reason(cart)
            if reason is Ineligibility.UNREACHABLE:
                self._metrics.record_unreachable()
            else:
                self._metrics.record_ineligible()
            logger.warning("cart %s ineligible (%s) — not scheduling", cart.cart_id, reason.value)
            return

        # Holdout is the control group — it receives nothing, which is exactly what
        # makes the incremental recovery rate measurable.
        holdout_exp = self._experiments.get(HOLDOUT)
        holdout = self._experiments.assign_required(holdout_exp, cart)
        record_exposure(
            self._exposures, self._metrics, self._experiments,
            cart=cart, experiment=HOLDOUT, arm=holdout,
            at=event.abandoned_at, decision_point="schedule",
        )
        in_holdout = holdout.value
        self._metrics.record_abandoned(in_holdout)
        if in_holdout:
            logger.info("cart %s in holdout — not scheduling", cart.cart_id)
            return

        # TIMING binds here — the offsets *are* the schedule. Timing is a *conditional*
        # experiment: enrolled carts get their arm's cadence; everyone else falls back to
        # the default offsets and is recorded as not being in the experiment.
        timing_exp = self._experiments.get(TIMING)
        timing = self._experiments.assign(timing_exp, cart)
        if timing is not None:  # only enrolled carts are exposed to a timing arm
            record_exposure(
                self._exposures, self._metrics, self._experiments,
                cart=cart, experiment=TIMING, arm=timing,
                at=event.abandoned_at, decision_point="schedule",
            )
        offsets = timing.value if timing is not None else self._config.reminder_offsets
        # Build the batch, then write it in one shot (one transaction on a SQL backend).
        jobs: list[NotificationJob] = []
        for stage, offset in enumerate(offsets):
            idempotency_key = f"{cart.cart_id}:{event.cycle}:{stage}"
            fire_at = (
                event.abandoned_at + offset + self._config.jitter
                + self._jitter_for(idempotency_key)
            )
            jobs.append(
                NotificationJob(
                    job_id=str(uuid.uuid4()),
                    cart_id=cart.cart_id,
                    fire_at=fire_at,
                    stage=stage,
                    cycle=event.cycle,
                    idempotency_key=idempotency_key,
                )
            )
        scheduled = self._job_store.add_many(jobs)  # store dedups on idempotency_key
        for _ in range(scheduled):
            self._metrics.record_scheduled()
        logger.info(
            "scheduled %d trigger(s) for cart %s (timing=%s)",
            scheduled, cart.cart_id, timing.key if timing is not None else "default",
        )
