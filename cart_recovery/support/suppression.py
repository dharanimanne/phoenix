"""The single "should this still fire?" authority, consulted at trigger time.

Correctness lives here: the dispatcher re-checks live state rather than trusting that a
cancellation deleted future jobs (proactive deletion is only an optimisation). The ordered
checks encode the customer-first rules: stale-cycle, already-purchased, resumed-activity,
cool-down, per-cycle/per-day caps, and opt-out.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Cart, CartStatus, Channel, NotificationJob
from cart_recovery.infrastructure.guardrails_store import (
    GuardrailsStore,
    InMemoryGuardrailsStore,
)


@dataclass
class Guardrails:
    """Cross-cart consent + frequency state the cart object can't hold on its own.

    Backed by an optional ``GuardrailsStore`` so consent / opt-outs / frequency counters
    survive a restart; every mutation writes through. The default store is a no-op.
    """
    opted_out: set[str] = field(default_factory=set)             # identity refs
    # Affirmative marketing consent, per identity, per channel. A contact *handle* is
    # reachability, NOT permission — only a recorded grant here makes a channel sendable.
    marketing_consent: dict[str, set[Channel]] = field(default_factory=dict)
    _daily_sends: dict[tuple[str, date], int] = field(default_factory=dict)
    store: GuardrailsStore = field(default_factory=InMemoryGuardrailsStore)

    def __post_init__(self) -> None:
        loaded = self.store.load()
        if loaded is not None:
            self.opted_out = loaded["opted_out"]
            self.marketing_consent = loaded["consent"]
            self._daily_sends = loaded["daily_sends"]

    def _persist(self) -> None:
        self.store.save(
            {
                "opted_out": self.opted_out,
                "consent": self.marketing_consent,
                "daily_sends": self._daily_sends,
            }
        )

    def is_opted_out(self, identity_ref: str) -> bool:
        return identity_ref in self.opted_out

    def opt_out(self, identity_ref: str) -> None:
        self.opted_out.add(identity_ref)
        self._persist()

    def grant_consent(self, identity_ref: str, channel: Channel) -> None:
        self.marketing_consent.setdefault(identity_ref, set()).add(channel)
        self._persist()

    def revoke_consent(self, identity_ref: str, channel: Channel) -> None:
        self.marketing_consent.get(identity_ref, set()).discard(channel)
        self._persist()

    def has_consent(self, identity_ref: str, channel: Channel) -> bool:
        return channel in self.marketing_consent.get(identity_ref, set())

    def sends_today(self, identity_ref: str, when: datetime) -> int:
        return self._daily_sends.get((identity_ref, when.date()), 0)

    def record_send(self, identity_ref: str, when: datetime) -> None:
        key = (identity_ref, when.date())
        self._daily_sends[key] = self._daily_sends.get(key, 0) + 1
        self._persist()


@dataclass(frozen=True)
class SuppressionDecision:
    should_fire: bool
    reason: str = "ok"


class SuppressionEngine:
    def __init__(self, config: RecoveryConfig, guardrails: Guardrails) -> None:
        self._config = config
        self._guardrails = guardrails

    def evaluate(
        self, cart: Cart | None, job: NotificationJob, now: datetime
    ) -> SuppressionDecision:
        no = lambda reason: SuppressionDecision(False, reason)

        if cart is None:
            return no("cart_missing")

        # Stale cycle: the cart has moved on (re-abandoned into a new cycle, or
        # resumed). This single check covers both re-abandonment de-duplication and
        # the state-based half of cancellation.
        if job.cycle != cart.cycle:
            return no("stale_cycle")

        # The purchase-time race / already converted.
        if cart.status in (CartStatus.PURCHASED, CartStatus.RECOVERED):
            return no("already_purchased")

        # User resumed activity, so the cart is no longer abandoned.
        if cart.status is not CartStatus.ABANDONED:
            return no("not_abandoned")

        if not cart.has_items():
            return no("empty_cart")

        # ---- customer-first guardrails ---- #
        if self._guardrails.is_opted_out(cart.identity.ref):
            return no("opted_out")

        if cart.notifications_sent_this_cycle >= self._config.max_messages_per_cart_per_cycle:
            return no("freq_cap_cycle")

        if (
            cart.last_notified_at is not None
            and job.cycle != cart.last_notified_cycle
            and (now - cart.last_notified_at) < self._config.cooldown_between_messages
        ):
            # Cross-cycle cool-down: a re-abandoning user shouldn't be messaged again
            # too soon after the previous cycle's last message. Intra-cycle cadence is
            # governed by the schedule offsets, not the cool-down.
            return no("cooldown")

        if (
            self._guardrails.sends_today(cart.identity.ref, now)
            >= self._config.max_messages_per_identity_per_day
        ):
            return no("freq_cap_daily")

        return SuppressionDecision(True, "ok")
