"""Dumb, time-indexed scheduler: one persisted job per reminder stage on abandonment.

Respects the holdout, only schedules contactable carts, and places each job at
`abandoned_at + offset`. Stores only `{cart, stage, cycle, fire_at, idempotency_key}` —
channel/content/variant are resolved late by the dispatcher, so creative/channel
experiments change without rescheduling.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime

from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import NotificationJob
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.core.events import CartAbandonedEvent
from cart_recovery.core.models import Cart
from cart_recovery.support.experimentation import (
    HOLDOUT,
    TIMING,
    Arm,
    ExperimentRegistry,
    ExposureLog,
)
from cart_recovery.infrastructure.job_store import JobStore
from cart_recovery.support.metrics import MetricsCollector

logger = logging.getLogger(__name__)


class NotificationScheduler:
    def __init__(
        self,
        bus: EventBus,
        carts: CartService,
        job_store: JobStore,
        experiments: ExperimentRegistry,
        config: RecoveryConfig,
        metrics: MetricsCollector,
        exposures: ExposureLog,
    ) -> None:
        self._bus = bus
        self._carts = carts
        self._job_store = job_store
        self._experiments = experiments
        self._config = config
        self._metrics = metrics
        self._exposures = exposures
        bus.subscribe(CartAbandonedEvent, self.on_abandoned)

    def _record_exposure(
        self, cart: Cart, experiment: str, arm: Arm, at: datetime
    ) -> None:
        """Pin which arm this cart got, to both the lineage log and the aggregate roll-up."""
        self._exposures.record(
            cart_id=cart.cart_id,
            identity_ref=cart.identity.ref,
            experiment=experiment,
            arm=arm.key,
            at=at,
        )
        self._metrics.record_exposure(experiment, arm.key)

    def on_abandoned(self, event: CartAbandonedEvent) -> None:
        cart = self._carts.get(event.cart_id)
        if cart is None or not cart.has_items():
            return

        # Holdout is the control group — it receives nothing, which is exactly what
        # makes the incremental recovery rate measurable.
        holdout_exp = self._experiments.get(HOLDOUT)
        holdout = self._experiments.assign_required(holdout_exp, cart)
        self._record_exposure(cart, HOLDOUT, holdout, event.abandoned_at)
        in_holdout = holdout.value
        self._metrics.record_abandoned(in_holdout)
        if in_holdout:
            logger.info("cart %s in holdout — not scheduling", cart.cart_id)
            return

        # Contactable-first: nothing to schedule if we can't reach this cart at all.
        # (A production system hands these off to a retargeting/ads audience instead.)
        if not cart.contact.reachable_channels():
            logger.warning("cart %s unreachable — not scheduling", cart.cart_id)
            self._metrics.record_unreachable()
            return

        # TIMING binds here — the offsets *are* the schedule. Timing is a *conditional*
        # experiment: enrolled carts get their arm's cadence; everyone else falls back to
        # the default offsets and is recorded as not being in the experiment.
        timing_exp = self._experiments.get(TIMING)
        timing = self._experiments.assign(timing_exp, cart)
        if timing is not None:  # only enrolled carts are exposed to a timing arm
            self._record_exposure(cart, TIMING, timing, event.abandoned_at)
        offsets = timing.value if timing is not None else self._config.reminder_offsets
        scheduled = 0
        for stage, offset in enumerate(offsets):
            fire_at = event.abandoned_at + offset + self._config.jitter
            idempotency_key = f"{cart.cart_id}:{event.cycle}:{stage}"
            # Idempotent scheduling: if this exact trigger already fired, don't re-create it.
            if self._job_store.already_succeeded(idempotency_key):
                continue
            self._job_store.add(
                NotificationJob(
                    job_id=str(uuid.uuid4()),
                    cart_id=cart.cart_id,
                    fire_at=fire_at,
                    stage=stage,
                    cycle=event.cycle,
                    idempotency_key=idempotency_key,
                )
            )
            self._metrics.record_scheduled()
            scheduled += 1
        logger.info(
            "scheduled %d trigger(s) for cart %s (timing=%s)",
            scheduled, cart.cart_id, timing.key if timing is not None else "default",
        )
