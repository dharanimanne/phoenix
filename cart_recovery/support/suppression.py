"""The single "should this still fire?" authority, consulted at trigger time.

Correctness lives here: the dispatcher re-checks live state rather than trusting that a
cancellation deleted future jobs (proactive deletion is only an optimisation). The ordered
checks encode the customer-first rules: stale-cycle, already-purchased, resumed-activity,
cool-down, and per-cycle/per-day/rolling caps.

Consent/frequency are no longer per-identity guardrails — they are properties of the
owning ``User`` (looked up by the cart's stable ``user_id``), so a guest -> known promotion
can't reset a cap or revoke consent. Consent itself is re-checked at dispatch via the
eligibility / channel-pick path, so this engine no longer carries a separate opt-out check.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Cart, CartStatus, NotificationJob
from cart_recovery.core.ports import UserDirectory


@dataclass(frozen=True)
class SuppressionDecision:
    should_fire: bool
    reason: str = "ok"


class SuppressionEngine:
    def __init__(self, config: RecoveryConfig, users: UserDirectory) -> None:
        self._config = config
        self._users = users

    def evaluate(
        self, cart: Cart | None, job: NotificationJob, now: datetime
    ) -> SuppressionDecision:
        def no(reason: str) -> SuppressionDecision:
            return SuppressionDecision(False, reason)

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

        # ---- customer-first guardrails (all keyed on the stable user) ---- #
        # (Consent — including a full opt-out, i.e. an empty consent set — is enforced at
        # dispatch by the eligibility / channel-pick re-check, not here.)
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

        # Cross-cart per-day cap on the stable user (survives guest -> known promotion).
        if self._users.sends_today(cart.user_id, now) >= self._config.max_messages_per_user_per_day:
            return no("freq_cap_daily")

        # Cross-cart rolling-window fatigue cap — the real "stop hammering this person"
        # control, independent of calendar-day boundaries.
        if (
            self._users.sends_in_window(cart.user_id, now, self._config.user_fatigue_window)
            >= self._config.max_messages_per_user_per_window
        ):
            return no("freq_cap_window")

        return SuppressionDecision(True, "ok")
