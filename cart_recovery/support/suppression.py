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
from cart_recovery.core.models import Cart, CartStatus, NotificationJob


@dataclass
class Guardrails:
    """Cross-cart consent + frequency state the cart object can't hold on its own."""
    opted_out: set[str] = field(default_factory=set)             # identity refs
    _daily_sends: dict[tuple[str, date], int] = field(default_factory=dict)

    def is_opted_out(self, identity_ref: str) -> bool:
        return identity_ref in self.opted_out

    def opt_out(self, identity_ref: str) -> None:
        self.opted_out.add(identity_ref)

    def sends_today(self, identity_ref: str, when: datetime) -> int:
        return self._daily_sends.get((identity_ref, when.date()), 0)

    def record_send(self, identity_ref: str, when: datetime) -> None:
        key = (identity_ref, when.date())
        self._daily_sends[key] = self._daily_sends.get(key, 0) + 1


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
