"""The job runner — resolves and fires due triggers. Where the correctness rules live:

  1. Claim due jobs under a lease (no double-run across workers).
  2. SuppressionEngine decides "should this still fire?" at trigger time — the
     authoritative cancellation check.
  3. Idempotency key guards against duplicates.
  4. Resolve experiment variant -> channel -> content *now*, not at schedule time.
  5. PUBLISH, then mark FIRED (never the reverse); the mock deduplicates retry keys.

Sends are mocked; what would have gone out is captured in `outbox` for verification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Optional

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Cart, Channel, JobStatus, NotificationJob, User
from cart_recovery.infrastructure.channels import (
    NotificationChannel,
    PermanentDeliveryError,
    RenderedMessage,
    SendResult,
)
from cart_recovery.infrastructure.job_store import JobStore
from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.pipeline.user_service import UserService
from cart_recovery.support.eligibility import EligibilityEngine
from cart_recovery.support.experimentation import (
    CONTENT,
    Arm,
    ContentPayload,
    ExperimentRegistry,
    ExposureLog,
)
from cart_recovery.support.metrics import MetricsCollector
from cart_recovery.support.personalization import PersonalizationEngine
from cart_recovery.support.suppression import SuppressionEngine

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Resolved:
    """Everything resolved at trigger time for one job — threaded between the dispatch
    phases (resolve -> recheck/re-render -> publish -> commit) so each stays a small method."""

    user: User
    channel: Channel
    message: RenderedMessage
    content_arm: Arm
    content: ContentPayload
    expected_version: int


class NotificationDispatcher:
    def __init__(
        self,
        carts: CartService,
        job_store: JobStore,
        suppression: SuppressionEngine,
        experiments: ExperimentRegistry,
        personalization: PersonalizationEngine,
        channels: dict[Channel, NotificationChannel],
        users: UserService,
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
        self._users = users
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
                logger.error("dead-lettered %s (permanent): %s", job.idempotency_key, exc)
            except Exception as exc:  # transient: provider outage, timeout, client bug
                self._handle_failure(job, now, f"exception: {exc}")
                logger.warning(
                    "send raised for %s: %s — %s",
                    job.idempotency_key,
                    exc,
                    "dead-lettered" if job.status is JobStatus.DEAD else f"retry at {job.fire_at}",
                )
        return fired

    def _run_one(self, job: NotificationJob, now: datetime) -> bool:
        """Resolve and fire a single claimed job. Returns whether it fired. Raises to the
        caller on a send failure so the batch loop can isolate it. Each numbered phase is a
        helper below; the ORDER here is load-bearing (reserve -> publish -> mark FIRED)."""
        cart = self._carts.get(job.cart_id)

        # A delayed worker may see several journey stages due at once. Sending every stale
        # stage back-to-back is worse than skipping ahead to the latest relevant reminder.
        if self._is_superseded(job, now):
            return self._skip(job, "superseded")

        # (1) Trigger-time should-fire check == cancellation authority.
        decision = self._suppression.evaluate(cart, job, now)
        if not decision.should_fire:
            logger.debug("skipped %s: %s", job.idempotency_key, decision.reason)
            return self._skip(job, decision.reason)

        # (2) Idempotency — never send the same (cart, cycle, stage) twice.
        if self._job_store.already_succeeded(job.idempotency_key):
            logger.debug("skipped %s: duplicate", job.idempotency_key)
            return self._skip(job, "duplicate")

        # (3) Resolve variant -> channel -> content -> message at trigger time.
        resolved = self._resolve_send(job, cart)
        if resolved is None:
            logger.warning("skipped %s: unreachable at send time", job.idempotency_key)
            return self._skip(job, "unreachable")

        # (3b) Re-read cart and policy after rendering. Cart version catches state races;
        # the unconditional eligibility lookup also catches consent/opt-out changes that
        # are not cart mutations. The final provider-call window remains irreducible here.
        fresh = self._carts.get(job.cart_id)
        recheck = self._suppression.evaluate(fresh, job, now)
        if not recheck.should_fire:
            logger.info("skipped %s before send: %s (raced)", job.idempotency_key, recheck.reason)
            return self._skip(job, recheck.reason)
        # fresh is non-None here — the re-check returned above on cart_missing.
        # Re-resolve the user too: consent/contact can change between schedule and send.
        user = self._users.require(fresh.user_id)
        fresh_channel = self._pick_channel(fresh, resolved.content)
        if fresh_channel is None:
            logger.info("skipped %s before send: ineligible", job.idempotency_key)
            return self._skip(job, "ineligible")
        resolved = self._rerender_if_changed(job, fresh, user, fresh_channel, resolved)
        cart = fresh

        # (3c) Per-channel rate budget: defer (leave PENDING + due, release the lease) so a
        # later tick drains it. A spike is delayed, never dropped.
        if self._check_tick_budget(job, resolved.channel):
            return False

        # (4) RESERVE the frequency slot before publishing. This folds the per-day +
        # rolling-window cap re-check and the commit into one atomic step, so two triggers
        # for the same user can't both pass a shared cap. A full cap means skip; a failed
        # publish releases the slot (in _publish).
        reserved = self._users.reserve_send(
            cart.user_id,
            now,
            max_per_day=self._config.max_messages_per_user_per_day,
            max_per_window=self._config.max_messages_per_user_per_window,
            window=self._config.user_fatigue_window,
        )
        if not reserved:
            logger.info("skipped %s: frequency cap reached at reserve", job.idempotency_key)
            return self._skip(job, "freq_cap_reserve")

        # (5) Publish; a pre-acceptance failure releases the reservation and returns None.
        result = self._publish(job, resolved, cart, now)
        if result is None:
            return False

        # (6) Provider accepted -> FIRED is terminal; post-send bookkeeping is best-effort.
        self._commit_fired(job, resolved, cart, now)
        return True

    # -- dispatch phases ---------------------------------------------------- #
    def _skip(self, job: NotificationJob, reason: str) -> bool:
        """Finalize a job as SKIPPED, record the metric, and report 'did not fire' (False).
        Callers emit their own (level-specific) log line before calling this."""
        self._finish(job, JobStatus.SKIPPED, reason)
        self._metrics.record_skipped(reason)
        return False

    def _is_superseded(self, job: NotificationJob, now: datetime) -> bool:
        """True if a later stage of the same cycle is already due — skip ahead to it."""
        return any(
            candidate.cycle == job.cycle
            and candidate.stage > job.stage
            and candidate.fire_at <= now
            for candidate in self._job_store.pending_for_cart(job.cart_id)
        )

    def _resolve_send(self, job: NotificationJob, cart: Cart) -> Optional[_Resolved]:
        """Resolve content arm -> channel -> rendered message at trigger time (so
        creative/channel can change without rescheduling). Returns None if unreachable.
        cart is non-None here — suppression returned above on cart_missing."""
        user = self._users.require(cart.user_id)  # owns contact/consent — resolved late
        expected_version = cart.version  # optimistic token for the pre-publish re-check
        content_arm = self._experiments.assign_required(self._experiments.get(CONTENT), cart)
        content = content_arm.value
        channel = self._pick_channel(cart, content)
        if channel is None:
            return None
        message = self._personalization.render(
            cart,
            user,
            channel,
            content.template_id,
            attempt=job.stage + 1,
            cycle=job.cycle,
        )
        return _Resolved(
            user=user,
            channel=channel,
            message=message,
            content_arm=content_arm,
            content=content,
            expected_version=expected_version,
        )

    def _rerender_if_changed(
        self,
        job: NotificationJob,
        fresh: Cart,
        user: User,
        fresh_channel: Channel,
        resolved: _Resolved,
    ) -> _Resolved:
        """Adopt the freshly-resolved user, and re-render against the fresh cart if its
        version moved or the eligible channel changed since the first resolve."""
        channel = resolved.channel
        message = resolved.message
        if fresh.version != resolved.expected_version or fresh_channel != resolved.channel:
            channel = fresh_channel
            message = self._personalization.render(
                fresh,
                user,
                channel,
                resolved.content.template_id,
                attempt=job.stage + 1,
                cycle=job.cycle,
            )
        return replace(resolved, user=user, channel=channel, message=message)

    def _check_tick_budget(self, job: NotificationJob, channel: Channel) -> bool:
        """True (and defers the job) if this channel has hit its per-tick send quota."""
        budget = self._config.max_sends_per_channel_per_tick
        if budget is not None and self._tick_sends.get(channel, 0) >= budget:
            job.lease_until = None
            self._job_store.update(job)
            self._metrics.record_deferred()
            logger.info("deferred %s: %s tick budget reached", job.idempotency_key, channel.value)
            return True
        return False

    def _publish(
        self, job: NotificationJob, resolved: _Resolved, cart: Cart, now: datetime
    ) -> Optional[SendResult]:
        """Publish to the provider. Returns the result on acceptance, or None on a handled
        pre-acceptance failure (reservation released, retry/dead-letter applied). A raised
        provider error releases the reservation and RE-RAISES so the batch loop isolates it
        — never swallow it here."""
        try:
            result = self._channels[resolved.channel].send(
                resolved.user.contact, resolved.message, idempotency_key=job.idempotency_key
            )
        except BaseException as exc:
            self._users.release_send(cart.user_id, now)  # never accepted — give the slot back
            # Attribute the failure to its channel here, where the channel is in scope (the
            # batch loop that classifies/re-raises no longer has it). Mirror run_due's split.
            kind = "permanent" if isinstance(exc, PermanentDeliveryError) else "transient"
            self._metrics.record_channel_failure(resolved.channel.value, kind)
            raise
        if not result.ok:
            self._users.release_send(cart.user_id, now)  # rejected — give the slot back
            self._metrics.record_channel_failure(resolved.channel.value, "transient")
            self._handle_failure(job, now, result.error)
            if job.status is JobStatus.DEAD:
                logger.error(
                    "dead-lettered %s after %d attempts: %s",
                    job.idempotency_key,
                    job.attempts,
                    result.error,
                )
            else:
                logger.warning(
                    "send failed for %s: %s — retry scheduled at %s",
                    job.idempotency_key,
                    result.error,
                    job.fire_at,
                )
            return None
        return result

    def _commit_fired(
        self, job: NotificationJob, resolved: _Resolved, cart: Cart, now: datetime
    ) -> None:
        """Provider accepted -> FIRED is terminal and must NEVER be reverted. Persist FIRED
        first, record the delivery surface, then run the remaining bookkeeping best-effort
        behind a guard that only logs a reconciliation warning."""
        self._finish(job, JobStatus.FIRED, None)
        channel = resolved.channel
        self._tick_sends[channel] = self._tick_sends.get(channel, 0) + 1
        self.outbox.append((job, resolved.message))
        try:
            self._carts.record_notification(cart, now)
            self._record_exposure(
                cart,
                CONTENT,
                resolved.content_arm,
                now,
                decision_point=f"trigger:{job.stage}",
            )
            self._metrics.record_fired()
            self._metrics.record_channel_send(channel.value)  # per-channel denominator
            # Guardrail (cost) + health (dispatch lag) signals, captured at the fire point.
            self._metrics.record_cost(self._config.channel_send_cost.get(channel, Decimal("0")))
            self._metrics.record_lag((now - job.fire_at).total_seconds())
        except Exception as exc:
            # The delivery already happened and FIRED is committed; surface the gap for
            # out-of-band reconciliation rather than retrying (which could double-send).
            logger.error(
                "post-send bookkeeping failed for %s after delivery: %s — job stays FIRED, "
                "needs reconciliation",
                job.idempotency_key,
                exc,
            )
        logger.info(
            "fired %s via %s (template=%s)",
            job.idempotency_key,
            channel.value,
            resolved.message.template_version,
        )

    # -- helpers ------------------------------------------------------------ #
    def _record_exposure(
        self,
        cart: Cart,
        experiment: str,
        arm: Arm,
        at: datetime,
        *,
        decision_point: str,
    ) -> None:
        """Pin the trigger-time arm to both the lineage log and the aggregate roll-up."""
        is_new = self._exposures.record(
            cart_id=cart.cart_id,
            user_id=cart.user_id,
            experiment=experiment,
            arm=arm.key,
            at=at,
            experiment_version=self._experiments.get(experiment).version,
            cycle=cart.cycle,
            decision_point=decision_point,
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

    def _handle_failure(self, job: NotificationJob, now: datetime, error: Optional[str]) -> None:
        # Never re-open a job the provider already accepted: a FIRED job is terminal, so a
        # post-acceptance exception must not push it back to PENDING for retry.
        if job.status is JobStatus.FIRED:
            logger.error("refusing to retry already-delivered %s: %s", job.idempotency_key, error)
            return
        self._metrics.record_transient_error()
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
            self._metrics.record_retry()
        self._job_store.update(job)

    def _dead_letter(self, job: NotificationJob, error: Optional[str]) -> None:
        """Route a job straight to the DLQ without further retries (permanent failure).

        A permanent delivery failure is a hard bounce — the provider tells us immediately the
        handle is undeliverable — so it feeds the bounce-rate guardrail."""
        job.attempts += 1
        self._metrics.record_bounced()
        self._mark_dead(job, error)
        self._job_store.update(job)

    def _mark_dead(self, job: NotificationJob, error: Optional[str]) -> None:
        """The terminal DEAD transition -> dead-letter queue for inspection/replay.
        Shared by the exhausted-retry and permanent-failure paths; caller persists."""
        job.last_error = error
        job.status = JobStatus.DEAD
        job.lease_until = None
        self._metrics.record_dead()

    def _finish(self, job: NotificationJob, status: JobStatus, error: Optional[str]) -> None:
        job.status = status
        job.last_error = error
        self._job_store.update(job)
