"""Channel-specific eligibility — the compliance-first gate in front of the program.

A contact *handle* (email/phone/push token) is only *reachability*. Whether we may
actually market to a shopper on that channel is a separate question of **consent purpose**
and **jurisdiction**. This engine answers "which channels may we send on, right now?", and
is consulted both before a cart enters the experiment denominator (at scheduling) and again
at trigger time (so a consent revocation between schedule and send is honoured).

Cart-state / suppression / frequency remain the ``SuppressionEngine``'s job; this engine is
strictly about *may we contact this person on this channel at all*.
"""
from __future__ import annotations

from enum import Enum

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Cart, Channel, User
from cart_recovery.core.ports import UserDirectory


class Ineligibility(str, Enum):
    """Why a cart has no sendable channel (for metrics / observability)."""
    UNREACHABLE = "unreachable"      # no contact handle on any channel
    NO_CONSENT = "no_consent"        # reachable, but no marketing consent
    JURISDICTION = "jurisdiction"    # outside an allowed region
    OPTED_OUT = "opted_out"          # global marketing opt-out


class EligibilityEngine:
    def __init__(self, config: RecoveryConfig, users: UserDirectory) -> None:
        self._config = config
        self._users = users

    def eligible_channels(self, cart: Cart) -> list[Channel]:
        """Channels that are reachable AND consented AND jurisdiction-allowed, in order.

        Reachability and consent are both properties of the owning ``User``, looked up by
        the cart's stable ``user_id``."""
        user = self._users.get(cart.user_id)
        if user is None or user.opted_out:
            return []
        if not self._jurisdiction_ok(user):
            return []
        return [
            c
            for c in user.contact.reachable_channels()
            if c in user.marketing_consent
        ]

    def reason(self, cart: Cart) -> Ineligibility:
        """Why ``eligible_channels`` is empty — call only when it is."""
        user = self._users.get(cart.user_id)
        if user is None or user.opted_out:
            return Ineligibility.OPTED_OUT
        if not self._jurisdiction_ok(user):
            return Ineligibility.JURISDICTION
        if not user.contact.reachable_channels():
            return Ineligibility.UNREACHABLE
        return Ineligibility.NO_CONSENT

    def _jurisdiction_ok(self, user: User) -> bool:
        allowed = self._config.allowed_regions
        return allowed is None or user.contact.country in allowed
