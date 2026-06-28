"""The job runner — resolves and fires due triggers. Where the correctness rules live:

  1. Claim due jobs under a lease (no double-run across workers).
  2. SuppressionEngine decides "should this still fire?" at trigger time — the
     authoritative cancellation check.
  3. Idempotency key guards against duplicates.
  4. Resolve experiment variant -> channel -> content *now*, not at schedule time.
  5. PUBLISH, then mark FIRED (never the reverse) — idempotency key => effectively-once.

Sends are mocked; what would have gone out is captured in `outbox` for verification.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.infrastructure.channels import NotificationChannel, RenderedMessage
from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Cart, Channel, JobStatus, NotificationJob
from cart_recovery.support.experimentation import (
    CONTENT,
    Arm,
    ContentPayload,
    ExperimentRegistry,
    ExposureLog,
)
from cart_recovery.infrastructure.job_store import JobStore
from cart_recovery.support.metrics import MetricsCollector
from cart_recovery.support.personalization import PersonalizationEngine
from cart_recovery.support.suppression import Guardrails, SuppressionEngine

logger = logging.getLogger(__name__)


class NotificationDispatcher:
    def __init__(
        self,
        carts: CartService,
        job_store: JobStore,
        suppression: SuppressionEngine,
        experiments: ExperimentRegistry,
        personalization: PersonalizationEngine,
        channels: dict[Channel, NotificationChannel],
        guardrails: Guardrails,
        config: RecoveryConfig,
        metrics: MetricsCollector,
        exposures: ExposureLog,
    ) -> None:
        self._carts = carts
        self._job_store = job_store
        self._suppression = suppression
        self._experiments = experiments
        self._personalization = personalization
        self._channels = channels
        self._guardrails = guardrails
        self._config = config
        self._metrics = metrics
        self._exposures = exposures
        # What *would* have been sent — the verification surface for tests/demo.
        self.outbox: list[tuple[NotificationJob, RenderedMessage]] = []

    def run_due(self, now: datetime) -> int:
        fired = 0
        for job in self._job_store.claim_due(now, self._config.lease_duration):
            cart = self._carts.get(job.cart_id)

            # (1) Trigger-time should-fire check == cancellation authority.
            decision = self._suppression.evaluate(cart, job, now)
            if not decision.should_fire:
                self._finish(job, JobStatus.SKIPPED, decision.reason)
                self._metrics.record_skipped(decision.reason)
                logger.debug("skipped %s: %s", job.idempotency_key, decision.reason)
                continue

            # (2) Idempotency — never send the same (cart, cycle, stage) twice.
            if self._job_store.already_succeeded(job.idempotency_key):
                self._finish(job, JobStatus.SKIPPED, "duplicate")
                self._metrics.record_skipped("duplicate")
                logger.debug("skipped %s: duplicate", job.idempotency_key)
                continue

            # (3) Resolve variant -> channel -> content at trigger time. The content
            # experiment is re-derived here (deterministic, matches schedule time) so
            # creative/channel can change without rescheduling persisted jobs.
            assert cart is not None  # guaranteed by the suppression check above
            content_exp = self._experiments.get(CONTENT)
            content_arm = self._experiments.assign_required(content_exp, cart)
            self._record_exposure(cart, CONTENT, content_arm, now)
            content = content_arm.value
            channel = self._pick_channel(cart, content)
            if channel is None:
                self._finish(job, JobStatus.SKIPPED, "unreachable")
                self._metrics.record_skipped("unreachable")
                logger.warning("skipped %s: unreachable at send time", job.idempotency_key)
                continue
            message = self._personalization.render(
                cart, channel, content.template_id,
                attempt=job.stage + 1, cycle=job.cycle,
            )

            # (4) Publish, THEN commit the FIRED state.
            result = self._channels[channel].send(
                cart.contact, message, idempotency_key=job.idempotency_key
            )
            if result.ok:
                self._finish(job, JobStatus.FIRED, None)
                self._carts.record_notification(cart, now)
                self._guardrails.record_send(cart.identity.ref, now)
                self.outbox.append((job, message))
                self._metrics.record_fired()
                logger.info(
                    "fired %s via %s (template=%s)",
                    job.idempotency_key, channel.value, message.template_version,
                )
                fired += 1
            else:
                self._handle_failure(job, now, result.error)
                if job.status is JobStatus.DEAD:
                    logger.error(
                        "dead-lettered %s after %d attempts: %s",
                        job.idempotency_key, job.attempts, result.error,
                    )
                else:
                    logger.warning(
                        "send failed for %s: %s — retry scheduled at %s",
                        job.idempotency_key, result.error, job.fire_at,
                    )
        return fired

    # -- helpers ------------------------------------------------------------ #
    def _record_exposure(
        self, cart: Cart, experiment: str, arm: Arm, at: datetime
    ) -> None:
        """Pin the trigger-time arm to both the lineage log and the aggregate roll-up."""
        self._exposures.record(
            cart_id=cart.cart_id,
            identity_ref=cart.identity.ref,
            experiment=experiment,
            arm=arm.key,
            at=at,
        )
        self._metrics.record_exposure(experiment, arm.key)

    def _pick_channel(self, cart: Cart, content: ContentPayload) -> Optional[Channel]:
        """First channel in the variant's preferred order that is reachable *now*."""
        reachable = set(cart.contact.reachable_channels())
        for channel in content.preferred_channel_order:
            if channel in reachable:
                return channel
        return None

    def _handle_failure(
        self, job: NotificationJob, now: datetime, error: Optional[str]
    ) -> None:
        job.attempts += 1
        job.last_error = error
        if job.attempts >= self._config.max_attempts:
            job.status = JobStatus.DEAD  # -> dead-letter queue for inspection/replay
            self._metrics.record_dead()
        else:
            # Exponential backoff; release the lease so a worker can retry when due.
            backoff = self._config.retry_backoff_base * (2 ** (job.attempts - 1))
            job.fire_at = now + backoff
            job.status = JobStatus.PENDING
            job.lease_until = None
        self._job_store.update(job)

    def _finish(
        self, job: NotificationJob, status: JobStatus, error: Optional[str]
    ) -> None:
        job.status = status
        job.last_error = error
        self._job_store.update(job)
