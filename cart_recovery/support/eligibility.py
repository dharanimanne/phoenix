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
from cart_recovery.core.models import Cart, Channel
from cart_recovery.support.suppression import Guardrails


class Ineligibility(str, Enum):
    """Why a cart has no sendable channel (for metrics / observability)."""
    UNREACHABLE = "unreachable"      # no contact handle on any channel
    NO_CONSENT = "no_consent"        # reachable, but no marketing consent
    JURISDICTION = "jurisdiction"    # outside an allowed region


class EligibilityEngine:
    def __init__(self, config: RecoveryConfig, guardrails: Guardrails) -> None:
        self._config = config
        self._guardrails = guardrails

    def eligible_channels(self, cart: Cart) -> list[Channel]:
        """Channels that are reachable AND consented AND jurisdiction-allowed, in order."""
        if not self._jurisdiction_ok(cart):
            return []
        ref = cart.identity.ref
        return [
            c
            for c in cart.contact.reachable_channels()
            if self._guardrails.has_consent(ref, c)
        ]

    def reason(self, cart: Cart) -> Ineligibility:
        """Why ``eligible_channels`` is empty — call only when it is."""
        if not self._jurisdiction_ok(cart):
            return Ineligibility.JURISDICTION
        if not cart.contact.reachable_channels():
            return Ineligibility.UNREACHABLE
        return Ineligibility.NO_CONSENT

    def _jurisdiction_ok(self, cart: Cart) -> bool:
        allowed = self._config.allowed_regions
        return allowed is None or cart.contact.country in allowed
