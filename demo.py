"""Runnable demonstration of the cart-recovery core under a deterministic clock.

    python demo.py

Holdout is disabled here so every journey is visible; the holdout mechanism and the
incremental-recovery metric are exercised in the test-suite. Nothing is actually sent —
each line marked [WOULD SEND] is the mock channel showing what it *would* dispatch.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from cart_recovery import RecoveryConfig, Runtime
from cart_recovery.core.models import CartItem, Channel, ContactInfo, IdentityKind
from cart_recovery.support.experimentation import (
    CONTENT,
    HOLDOUT,
    TIMING,
    Arm,
    ContentPayload,
    DiversionUnit,
    Experiment,
    build_holdout_experiment,
    build_timing_experiment,
)


def banner(text: str) -> None:
    print("\n" + "=" * 70)
    print(text)
    print("=" * 70)


def main() -> None:
    # The demo is the *application*, so it (not the library) configures logging. INFO
    # surfaces the operational stream (the [WOULD SEND] lines, scheduling, fired/retry).
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    config = RecoveryConfig(holdout_percent=0)
    # Pin single timing + content variants so the walkthrough is deterministic and the
    # section labels line up. (Multi-variant assignment is covered in the test-suite.)
    order = (Channel.EMAIL, Channel.PUSH, Channel.SMS)
    experiments = {
        HOLDOUT: build_holdout_experiment(config),
        TIMING: Experiment(
            TIMING,
            DiversionUnit.IDENTITY,
            (Arm("standard", 100, config.reminder_offsets),),
        ),
        CONTENT: Experiment(
            CONTENT,
            DiversionUnit.IDENTITY,
            (Arm("control", 100, ContentPayload("control", order)),),
        ),
    }
    rt = Runtime(
        config=config,
        experiments=experiments,
    )
    carts = rt.carts
    threshold_min = int(config.abandonment_inactivity_threshold.total_seconds() // 60)

    banner("T+0   Customers build their carts")
    rt.users.ensure(
        "user-maya",
        IdentityKind.KNOWN,
        ContactInfo(
            email="maya@example.com", push_token="tok-maya", first_name="Maya", currency="USD"
        ),
    )
    carts.create_cart("cart-maya", "user-maya")
    carts.add_item("cart-maya", CartItem("COAT-1", "Alpaca Coat", 1, Decimal("320.00")))
    carts.add_item("cart-maya", CartItem("SCARF-1", "Silk Scarf", 2, Decimal("45.00")))
    # A handle is reachability, not permission — record marketing consent explicitly.
    rt.users.grant_consent("user-maya", Channel.EMAIL)
    rt.users.grant_consent("user-maya", Channel.PUSH)
    print("  cart-maya  : known shopper (email + push, consented) — Alpaca Coat + 2 Silk Scarf")

    rt.users.ensure(
        "device-77",
        IdentityKind.GUEST,
        ContactInfo(email="guest@example.com", currency="USD"),
    )
    carts.create_cart("cart-guest", "device-77")
    carts.add_item("cart-guest", CartItem("MUG-1", "Stoneware Mug", 4, Decimal("18.00")))
    rt.users.grant_consent("device-77", Channel.EMAIL)
    print("  cart-guest : guest, email only (consented) — 4 Stoneware Mug")

    rt.users.ensure(
        "user-quick",
        IdentityKind.KNOWN,
        ContactInfo(email="quick@example.com", first_name="Lee"),
    )
    carts.create_cart("cart-quick", "user-quick")
    carts.add_item("cart-quick", CartItem("PEN-1", "Fountain Pen", 1, Decimal("60.00")))
    carts.purchase("cart-quick")
    print("  cart-quick : checked out immediately — must never be disturbed")

    # Side demo of the conditional timing experiment (the journey above uses the pinned
    # single-variant timing). Only high-value, known carts are enrolled.
    banner("Conditional timing experiment: cadence test on high-value, known carts")
    threshold = config.high_value_threshold
    timing_exp = build_timing_experiment(config)
    print(f"  audience: identity_kind == known AND cart_value >= {threshold}")
    for cid in ("cart-maya", "cart-guest", "cart-quick"):
        cart = carts.get(cid)
        arm = rt.experiments.assign(timing_exp, cart)
        kind = rt.users.get(cart.user_id).kind.value
        if arm is None:
            verdict = "not enrolled -> default cadence"
        else:
            verdict = f"enrolled -> arm '{arm.key}' cadence={[str(o) for o in arm.value]}"
        print(f"  {cid:11}({kind:5}, {cart.total:>7}) -> {verdict}")

    banner(f"T+16m  Detector evaluates (inactivity threshold = {threshold_min}m)")
    rt.advance(timedelta(minutes=16))
    for cid in ("cart-maya", "cart-guest", "cart-quick"):
        print(f"  {cid:11}-> {carts.get(cid).status.value}")
    print("  (reminder triggers are now scheduled for the two abandoned carts)")

    anchor = carts.get("cart-maya").abandoned_at

    banner("T+45m  First reminder fires (abandonment + 30m)")
    rt.advance_to(anchor + timedelta(minutes=30))

    banner("T+1h14m  Maya returns and buys -> recovery; her remaining reminders cancel")
    rt.advance_to(anchor + timedelta(hours=1) - timedelta(minutes=1))
    carts.purchase("cart-maya")
    print(f"  cart-maya  -> {carts.get('cart-maya').status.value}")

    banner("T+1h  Second reminder window (only the guest is still in-journey)")
    rt.advance_to(anchor + timedelta(hours=1))

    banner("T+24h  Final reminder window")
    rt.advance_to(anchor + timedelta(hours=24))

    print("\n" + rt.metrics.summary())


if __name__ == "__main__":
    main()
