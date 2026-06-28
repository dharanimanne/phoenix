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
from datetime import datetime, timedelta
from typing import Optional

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.events import CartAbandonedEvent
from cart_recovery.core.models import Cart, NotificationJob
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.infrastructure.job_store import JobStore
from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.support.eligibility import EligibilityEngine, Ineligibility
from cart_recovery.support.experimentation import (
    HOLDOUT,
    TIMING,
    Arm,
    ExperimentRegistry,
    ExposureLog,
    record_exposure,
)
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
        # Abandonment cycles whose metrics/exposures have already been recorded. A replayed
        # CartAbandonedEvent re-`add`s the same idempotency keys (jobs dedupe at the store),
        # but the eligible-abandoned denominator and the holdout/timing exposures are counted
        # here, not at the store — so they need their own once-per-cycle guard. This is the
        # in-process analogue of a persisted consumer-event ledger (see §9 of the design).
        self._counted_cycles: set[str] = set()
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
        cart = self._cart_for_event(event)
        if cart is None:
            return
        if self._already_counted(event):
            return
        # Eligibility-first: a cart must be lawfully contactable on *some* channel BEFORE it
        # is randomised into an experiment or counted in the eligible-abandoned denominator.
        if not self._eligibility_gate(cart):
            return
        # Holdout is the control group — it receives nothing, which is what makes the
        # incremental recovery rate measurable.
        if self._holdout_decision(cart, event):
            return
        # TIMING binds here — the offsets *are* the schedule.
        offsets, timing_label = self._resolve_offsets(cart, event)
        jobs = self._build_jobs(cart, event, offsets)
        scheduled = self._job_store.add_many(jobs)  # store dedups on idempotency_key
        for _ in range(scheduled):
            self._metrics.record_scheduled()
        logger.info(
            "scheduled %d trigger(s) for cart %s (timing=%s)",
            scheduled,
            cart.cart_id,
            timing_label,
        )

    # -- phases ------------------------------------------------------------- #
    def _cart_for_event(self, event: CartAbandonedEvent) -> Optional[Cart]:
        """The cart to schedule, or None if it's gone or has been emptied."""
        cart = self._carts.get(event.cart_id)
        if cart is None or not cart.has_items():
            return None
        return cart

    def _already_counted(self, event: CartAbandonedEvent) -> bool:
        """Per-cycle idempotency guard. Everything after it records into metrics or the
        exposure lineage exactly once; a replayed CartAbandonedEvent for the same cycle must
        be a no-op for *measurement* (not just job creation), else it inflates the
        eligible-treated denominator while the deduped job count stays put. Marks the cycle
        counted as a side effect."""
        cycle_key = f"{event.cart_id}:{event.cycle}"
        if cycle_key in self._counted_cycles:
            logger.debug("duplicate abandonment for %s — already counted", cycle_key)
            return True
        self._counted_cycles.add(cycle_key)
        return False

    def _eligibility_gate(self, cart: Cart) -> bool:
        """True if some channel is sendable. On ineligibility, records the reason metric and
        logs; an ineligible cart never enters the experiment numerator or denominator. (A
        production system hands these off to a retargeting/ads audience instead.)"""
        if self._eligibility.eligible_channels(cart):
            return True
        reason = self._eligibility.reason(cart)
        if reason is Ineligibility.UNREACHABLE:
            self._metrics.record_unreachable()
        else:
            self._metrics.record_ineligible()
        logger.warning("cart %s ineligible (%s) — not scheduling", cart.cart_id, reason.value)
        return False

    def _holdout_decision(self, cart: Cart, event: CartAbandonedEvent) -> bool:
        """Assign + record the holdout arm and the eligible-abandoned denominator. Returns
        whether the cart is in the (no-notification) holdout."""
        holdout = self._experiments.assign_required(self._experiments.get(HOLDOUT), cart)
        self._expose(cart, HOLDOUT, holdout, event.abandoned_at)
        in_holdout = holdout.value
        self._metrics.record_abandoned(in_holdout)
        if in_holdout:
            logger.info("cart %s in holdout — not scheduling", cart.cart_id)
        return in_holdout

    def _resolve_offsets(self, cart: Cart, event: CartAbandonedEvent) -> tuple:
        """Resolve the reminder cadence. Timing is a *conditional* experiment: enrolled
        carts get (and are exposed to) their arm's offsets; everyone else falls back to the
        default offsets and is recorded as not being in the experiment. Returns
        ``(offsets, label)`` where label is the timing arm key or ``'default'``."""
        timing = self._experiments.assign(self._experiments.get(TIMING), cart)
        if timing is not None:  # only enrolled carts are exposed to a timing arm
            self._expose(cart, TIMING, timing, event.abandoned_at)
        offsets = timing.value if timing is not None else self._config.reminder_offsets
        label = timing.key if timing is not None else "default"
        return offsets, label

    def _build_jobs(self, cart: Cart, event: CartAbandonedEvent, offsets) -> list[NotificationJob]:
        """One persisted trigger per reminder stage, anchored at ``abandoned_at + offset``
        (+ jitter). Written in one shot by the caller (one transaction on a SQL backend)."""
        jobs: list[NotificationJob] = []
        for stage, offset in enumerate(offsets):
            idempotency_key = f"{cart.cart_id}:{event.cycle}:{stage}"
            fire_at = (
                event.abandoned_at
                + offset
                + self._config.jitter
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
        return jobs

    def _expose(self, cart: Cart, experiment_name: str, arm: Arm, at: datetime) -> None:
        """Pin a schedule-time arm assignment to both the exposure lineage and the aggregate
        roll-up (decision_point='schedule')."""
        record_exposure(
            self._exposures,
            self._metrics,
            self._experiments,
            cart=cart,
            experiment=experiment_name,
            arm=arm,
            at=at,
            decision_point="schedule",
        )
