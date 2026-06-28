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
from cart_recovery.infrastructure.channels import (
    NotificationChannel,
    PermanentDeliveryError,
    RenderedMessage,
)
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
from cart_recovery.support.eligibility import EligibilityEngine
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
        eligibility: EligibilityEngine,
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
        self._eligibility = eligibility
        self._config = config
        self._metrics = metrics
        self._exposures = exposures
        # What *would* have been sent — the verification surface for tests/demo.
        self.outbox: list[tuple[NotificationJob, RenderedMessage]] = []

    def run_due(self, now: datetime) -> int:
        fired = 0
        # Per-channel sends made in *this* tick, for the optional rate budget.
        self._tick_sends: dict[Channel, int] = {}
        # Each claimed job is processed in isolation: a raised provider exception (or any
        # bug) dead-letters/retries *that* job and never aborts the rest of the batch.
        for job in self._job_store.claim_due(now, self._config.lease_duration):
            try:
                if self._run_one(job, now):
                    fired += 1
            except PermanentDeliveryError as exc:
                self._dead_letter(job, f"permanent: {exc}")
                logger.error(
                    "dead-lettered %s (permanent): %s", job.idempotency_key, exc
                )
            except Exception as exc:  # transient: provider outage, timeout, client bug
                self._handle_failure(job, now, f"exception: {exc}")
                logger.warning(
                    "send raised for %s: %s — %s",
                    job.idempotency_key, exc,
                    "dead-lettered" if job.status is JobStatus.DEAD
                    else f"retry at {job.fire_at}",
                )
        return fired

    def _run_one(self, job: NotificationJob, now: datetime) -> bool:
        """Resolve and fire a single claimed job. Returns whether it fired. Raises to the
        caller on a send failure so the batch loop can isolate it."""
        cart = self._carts.get(job.cart_id)

        # (1) Trigger-time should-fire check == cancellation authority.
        decision = self._suppression.evaluate(cart, job, now)
        if not decision.should_fire:
            self._finish(job, JobStatus.SKIPPED, decision.reason)
            self._metrics.record_skipped(decision.reason)
            logger.debug("skipped %s: %s", job.idempotency_key, decision.reason)
            return False

        # (2) Idempotency — never send the same (cart, cycle, stage) twice.
        if self._job_store.already_succeeded(job.idempotency_key):
            self._finish(job, JobStatus.SKIPPED, "duplicate")
            self._metrics.record_skipped("duplicate")
            logger.debug("skipped %s: duplicate", job.idempotency_key)
            return False

        # (3) Resolve variant -> channel -> content at trigger time. The content
        # experiment is re-derived here (deterministic, matches schedule time) so
        # creative/channel can change without rescheduling persisted jobs.
        assert cart is not None  # guaranteed by the suppression check above
        expected_version = cart.version  # optimistic token for the pre-publish re-check
        content_exp = self._experiments.get(CONTENT)
        content_arm = self._experiments.assign_required(content_exp, cart)
        self._record_exposure(cart, CONTENT, content_arm, now)
        content = content_arm.value
        channel = self._pick_channel(cart, content)
        if channel is None:
            self._finish(job, JobStatus.SKIPPED, "unreachable")
            self._metrics.record_skipped("unreachable")
            logger.warning("skipped %s: unreachable at send time", job.idempotency_key)
            return False
        message = self._personalization.render(
            cart, channel, content.template_id,
            attempt=job.stage + 1, cycle=job.cycle,
        )

        # (3b) Optimistic re-check: if the cart changed since we decided to fire (the
        # version bumped — e.g. a purchase raced in while we resolved/rendered), re-run
        # the suppression authority against the *fresh* state and bail if it now says no.
        # This bounds the purchase-vs-send race; the truly in-flight window (after the
        # provider has accepted but before we commit FIRED) can't be closed, only deduped
        # by the idempotency key. A production CartStore would make this a version CAS.
        fresh = self._carts.get(job.cart_id)
        if fresh is None or fresh.version != expected_version:
            recheck = self._suppression.evaluate(fresh, job, now)
            if not recheck.should_fire:
                self._finish(job, JobStatus.SKIPPED, recheck.reason)
                self._metrics.record_skipped(recheck.reason)
                logger.info(
                    "skipped %s before send: %s (raced)",
                    job.idempotency_key, recheck.reason,
                )
                return False
            cart = fresh  # send against the latest state

        # (3c) Per-channel rate budget: if this channel has hit its tick quota, defer the
        # job (leave it PENDING + due, release the lease) so a later tick drains it. A
        # spike is delayed, never dropped.
        budget = self._config.max_sends_per_channel_per_tick
        if budget is not None and self._tick_sends.get(channel, 0) >= budget:
            job.lease_until = None
            self._job_store.update(job)
            self._metrics.record_deferred()
            logger.info(
                "deferred %s: %s tick budget reached", job.idempotency_key, channel.value
            )
            return False

        # (4) Publish, THEN commit the FIRED state. A failure (returned OR raised) is
        # handled by the caller — publish happens before the FIRED commit, so a crash in
        # between is deduped by the idempotency key handed to the provider.
        result = self._channels[channel].send(
            cart.contact, message, idempotency_key=job.idempotency_key
        )
        if not result.ok:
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
            return False

        self._finish(job, JobStatus.FIRED, None)
        self._tick_sends[channel] = self._tick_sends.get(channel, 0) + 1
        self._carts.record_notification(cart, now)
        self._guardrails.record_send(cart.identity.ref, now)
        self.outbox.append((job, message))
        self._metrics.record_fired()
        logger.info(
            "fired %s via %s (template=%s)",
            job.idempotency_key, channel.value, message.template_version,
        )
        return True

    # -- helpers ------------------------------------------------------------ #
    def _record_exposure(
        self, cart: Cart, experiment: str, arm: Arm, at: datetime
    ) -> None:
        """Pin the trigger-time arm to both the lineage log and the aggregate roll-up."""
        is_new = self._exposures.record(
            cart_id=cart.cart_id,
            identity_ref=cart.subject_id,
            experiment=experiment,
            arm=arm.key,
            at=at,
            experiment_version=self._experiments.salt,
            cycle=cart.cycle,
            decision_point="trigger",
        )
        if is_new:
            self._metrics.record_exposure(experiment, arm.key)

    def _pick_channel(self, cart: Cart, content: ContentPayload) -> Optional[Channel]:
        """First channel in the variant's preferred order that is *eligible* now —
        reachable, consented, and in-jurisdiction. Re-checked here so a consent revocation
        between schedule and trigger is honoured at send time."""
        eligible = set(self._eligibility.eligible_channels(cart))
        for channel in content.preferred_channel_order:
            if channel in eligible:
                return channel
        return None

    def _handle_failure(
        self, job: NotificationJob, now: datetime, error: Optional[str]
    ) -> None:
        job.attempts += 1
        if job.attempts >= self._config.max_attempts:
            self._mark_dead(job, error)
        else:
            # Exponential backoff; release the lease so a worker can retry when due.
            backoff = self._config.retry_backoff_base * (2 ** (job.attempts - 1))
            job.last_error = error
            job.fire_at = now + backoff
            job.status = JobStatus.PENDING
            job.lease_until = None
        self._job_store.update(job)

    def _dead_letter(self, job: NotificationJob, error: Optional[str]) -> None:
        """Route a job straight to the DLQ without further retries (permanent failure)."""
        job.attempts += 1
        self._mark_dead(job, error)
        self._job_store.update(job)

    def _mark_dead(self, job: NotificationJob, error: Optional[str]) -> None:
        """The terminal DEAD transition -> dead-letter queue for inspection/replay.
        Shared by the exhausted-retry and permanent-failure paths; caller persists."""
        job.last_error = error
        job.status = JobStatus.DEAD
        job.lease_until = None
        self._metrics.record_dead()

    def _finish(
        self, job: NotificationJob, status: JobStatus, error: Optional[str]
    ) -> None:
        job.status = status
        job.last_error = error
        self._job_store.update(job)
