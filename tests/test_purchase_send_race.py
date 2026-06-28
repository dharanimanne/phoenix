"""Purchase-vs-send race: revalidate cart state immediately before publishing.

The dispatcher captures the cart version when it decides to fire, then re-reads and
re-checks suppression just before calling the provider. A purchase that lands in that
window (here: while the message is being rendered) is caught, so we don't notify a cart
that has already converted. The irreducible already-in-flight provider race can only be
bounded, not eliminated.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from cart_recovery.core.models import JobStatus
from tests._support import add_known_cart, build_runtime


class _PurchasingRenderer:
    """Personalization stub that triggers a concurrent purchase mid-render."""

    def __init__(self, real, carts, cart_id: str) -> None:
        self._real = real
        self._carts = carts
        self._cart_id = cart_id
        self._fired_once = False

    def render(self, cart, user, channel, template_id, *, attempt, cycle):
        if not self._fired_once:
            self._fired_once = True
            self._carts.purchase(self._cart_id)  # the race: purchase lands before send
        return self._real.render(
            cart, user, channel, template_id, attempt=attempt, cycle=cycle
        )


class PurchaseSendRaceTests(unittest.TestCase):
    def test_purchase_during_render_is_caught_before_send(self) -> None:
        rt = build_runtime()
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))  # abandon + schedule
        rt.dispatcher._personalization = _PurchasingRenderer(
            rt.dispatcher._personalization, rt.carts, "c1"
        )
        rt.advance_to(cart.abandoned_at + timedelta(minutes=30))  # stage 0 due

        # The cart converted mid-flight: nothing was sent, the job was suppressed.
        self.assertEqual(rt.dispatcher.outbox, [])
        stage0 = [j for j in rt.job_store.all_jobs() if j.stage == 0][0]
        self.assertEqual(stage0.status, JobStatus.SKIPPED)
        self.assertEqual(stage0.last_error, "already_purchased")


if __name__ == "__main__":
    unittest.main()
