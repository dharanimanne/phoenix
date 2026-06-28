"""Cross-cart user fatigue: caps that follow the *stable user*, not the mutable identity.

Two things are verified here:
  1. The rolling-window fatigue cap stops over-notifying a user across their whole journey,
     independent of calendar-day boundaries.
  2. The regression that motivated the User aggregate: a guest -> known promotion must NOT
     reset the per-user frequency cap. Before, consent/frequency were keyed on the mutable
     identity ref, so a promotion (device-g1 -> user-42) silently reset the counter and the
     shopper could be messaged past their cap. Now the key is the stable user_id.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from tests._support import add_guest_cart, add_known_cart, build_runtime


class RollingWindowFatigueTests(unittest.TestCase):
    def test_window_cap_blocks_further_sends_within_the_window(self) -> None:
        # Two sends allowed per rolling window; the cart-cycle cap (3) is not the binder.
        rt = build_runtime(max_messages_per_user_per_window=2)
        cart = add_known_cart(rt, "c1")
        rt.advance(timedelta(minutes=16))                      # abandon + schedule 3
        anchor = cart.abandoned_at

        rt.advance_to(anchor + timedelta(minutes=30))          # stage 0 -> sent (1)
        rt.advance_to(anchor + timedelta(hours=1))             # stage 1 -> sent (2)
        rt.advance_to(anchor + timedelta(hours=24))            # stage 2 -> window-capped

        self.assertEqual(len(rt.dispatcher.outbox), 2)
        self.assertGreaterEqual(rt.metrics.skipped["freq_cap_window"], 1)


class PromotionPreservesCapTests(unittest.TestCase):
    def test_per_user_daily_cap_survives_guest_to_known_promotion(self) -> None:
        # One send per day per user. The guest gets their one message, then logs in
        # (guest -> known). A second cart owned by the *same* user must still be capped —
        # the promotion must not reset the counter.
        rt = build_runtime(max_messages_per_user_per_day=1)
        guest = add_guest_cart(rt, "g1", email="g@example.com")
        rt.advance(timedelta(minutes=16))                      # abandon g1
        rt.advance_to(guest.abandoned_at + timedelta(minutes=30))  # stage 0 -> sent (1)
        self.assertEqual(len(rt.dispatcher.outbox), 1)

        # Login: the stable user_id (device-g1) is unchanged; only kind/account flip.
        rt.users.promote("device-g1", "user-42")
        self.assertEqual(rt.users.get("device-g1").account_ref, "user-42")

        # A second cart for the SAME user. Its first reminder must be suppressed by the
        # per-user daily cap (the counter carried across the promotion).
        second = add_known_cart(rt, "c2", user_id="device-g1", email="g@example.com")
        rt.advance(timedelta(minutes=16))                      # abandon c2
        rt.advance_to(second.abandoned_at + timedelta(minutes=30))

        self.assertEqual(len(rt.dispatcher.outbox), 1)         # still just the one send
        self.assertGreaterEqual(rt.metrics.skipped["freq_cap_daily"], 1)


if __name__ == "__main__":
    unittest.main()
