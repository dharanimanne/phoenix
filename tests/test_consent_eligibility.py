"""Consent & jurisdiction are first-class eligibility, established before randomisation.

A contact handle is reachability, not permission. A cart with a handle but no marketing
consent (or outside an allowed region) is ineligible: it is never scheduled and never
enters the experiment denominator. Consent is re-checked at dispatch.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import Channel
from tests._support import add_known_cart, build_runtime


class _ConsentRevokingRenderer:
    def __init__(self, real, users, user_id: str) -> None:
        self._real = real
        self._users = users
        self._user_id = user_id

    def render(self, cart, user, channel, template_id, *, attempt, cycle):
        self._users.revoke_consent(self._user_id, channel)
        return self._real.render(
            cart, user, channel, template_id, attempt=attempt, cycle=cycle
        )


class ConsentEligibilityTests(unittest.TestCase):
    def test_opted_out_cart_is_excluded_before_randomisation(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1", consent=True)
        rt.users.opt_out(cart.user_id)

        rt.advance(timedelta(minutes=16))

        self.assertEqual(rt.job_store.all_jobs(), [])
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 0)
        self.assertEqual(rt.metrics.abandoned_eligible_holdout, 0)

    def test_handle_without_consent_is_ineligible_and_excluded_from_denominator(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1", consent=False)  # reachable by email, but no consent
        rt.advance(timedelta(minutes=16))

        self.assertEqual(rt.job_store.all_jobs(), [])
        self.assertEqual(rt.metrics.ineligible, 1)
        self.assertEqual(rt.metrics.unreachable, 0)
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 0)
        self.assertEqual(rt.metrics.abandoned_eligible_holdout, 0)

    def test_consent_grant_makes_cart_eligible(self) -> None:
        rt = build_runtime()
        add_known_cart(rt, "c1", consent=True)
        rt.advance(timedelta(minutes=16))
        self.assertEqual(len(rt.job_store.pending_for_cart("c1")), 3)
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 1)

    def test_out_of_jurisdiction_cart_is_ineligible(self) -> None:
        rt = build_runtime(allowed_regions=frozenset({"US"}))
        add_known_cart(rt, "c1", country="DE", consent=True)
        rt.advance(timedelta(minutes=16))

        self.assertEqual(rt.job_store.all_jobs(), [])
        self.assertEqual(rt.metrics.ineligible, 1)
        self.assertEqual(rt.metrics.abandoned_eligible_treated, 0)

    def test_consent_revoked_after_scheduling_suppresses_the_send(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1", consent=True)
        rt.advance(timedelta(minutes=16))  # scheduled while consented
        self.assertEqual(len(rt.job_store.pending_for_cart("c1")), 3)

        # Consent withdrawn before the first reminder fires.
        rt.users.revoke_consent(cart.user_id, Channel.EMAIL)
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        self.assertEqual(rt.dispatcher.outbox, [])  # nothing sent

    def test_consent_revoked_during_render_suppresses_the_send(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1", consent=True)
        rt.advance(timedelta(minutes=16))
        rt.dispatcher._personalization = _ConsentRevokingRenderer(
            rt.dispatcher._personalization, rt.users, cart.user_id
        )

        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))

        self.assertEqual(rt.dispatcher.outbox, [])


if __name__ == "__main__":
    unittest.main()
