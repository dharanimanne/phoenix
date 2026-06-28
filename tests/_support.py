"""Shared helpers for the test-suite.

All tests build a *deterministic* runtime: holdout disabled and a single timing/content
variant, so assignment is fixed and we can assert exactly which triggers fire. The
holdout path and bucketing are themselves exercised explicitly in test_experiment_guest.
"""

from __future__ import annotations

from decimal import Decimal

from cart_recovery import RecoveryConfig, Runtime
from cart_recovery.core.models import (
    CartItem,
    Channel,
    ContactInfo,
    IdentityKind,
)
from cart_recovery.support.experimentation import (
    CONTENT,
    HOLDOUT,
    TIMING,
    Arm,
    ContentPayload,
    DiversionUnit,
    Experiment,
    build_holdout_experiment,
)

_CONTROL = ContentPayload("control", (Channel.EMAIL, Channel.PUSH, Channel.SMS))


def single_variant_experiments(config: RecoveryConfig, offsets=None) -> dict:
    """One timing + one content arm so assignment is fixed and assertions are exact.

    Holdout still honours ``config.holdout_percent`` so the holdout path can be driven.
    """
    return {
        HOLDOUT: build_holdout_experiment(config),
        TIMING: Experiment(
            TIMING,
            DiversionUnit.IDENTITY,
            (Arm("standard", 100, offsets or config.reminder_offsets),),
        ),
        CONTENT: Experiment(CONTENT, DiversionUnit.IDENTITY, (Arm("control", 100, _CONTROL),)),
    }


def build_runtime(holdout_percent: int = 0, offsets=None, **config_overrides) -> Runtime:
    config = RecoveryConfig(holdout_percent=holdout_percent, **config_overrides)
    return Runtime(
        config=config,
        experiments=single_variant_experiments(config, offsets),
    )


def _grant_consent_for_handles(rt: Runtime, user_id: str) -> None:
    """Record marketing consent for every channel this user is reachable on.

    A handle is reachability, not permission (see EligibilityEngine), so fixtures grant
    consent explicitly to mirror a shopper who opted in. Tests that exercise the
    no-consent path pass ``consent=False``.
    """
    user = rt.users.get(user_id)
    for channel in user.contact.reachable_channels():
        rt.users.grant_consent(user_id, channel)


def add_known_cart(
    rt: Runtime,
    cart_id: str = "c1",
    *,
    user_id: str | None = None,
    email: str | None = "user@example.com",
    first_name: str | None = "Sam",
    push_token: str | None = None,
    phone: str | None = None,
    country: str = "US",
    sku: str = "SKU1",
    name: str = "Wool Coat",
    price: str = "180.00",
    consent: bool = True,
):
    user_id = user_id or f"user-{cart_id}"
    rt.users.ensure(
        user_id,
        IdentityKind.KNOWN,
        ContactInfo(
            email=email,
            first_name=first_name,
            push_token=push_token,
            phone=phone,
            country=country,
        ),
    )
    rt.carts.create_cart(cart_id, user_id)
    rt.carts.add_item(cart_id, CartItem(sku, name, 1, Decimal(price)))
    if consent:
        _grant_consent_for_handles(rt, user_id)
    return rt.carts.get(cart_id)


def add_guest_cart(
    rt: Runtime,
    cart_id: str = "g1",
    *,
    user_id: str | None = None,
    email: str | None = None,
    push_token: str | None = None,
    phone: str | None = None,
    country: str = "US",
    sku: str = "SKU9",
    name: str = "Linen Shirt",
    price: str = "90.00",
    consent: bool = True,
):
    user_id = user_id or f"device-{cart_id}"
    rt.users.ensure(
        user_id,
        IdentityKind.GUEST,
        ContactInfo(
            email=email,
            push_token=push_token,
            phone=phone,
            first_name=None,
            country=country,
        ),
    )
    rt.carts.create_cart(cart_id, user_id)
    rt.carts.add_item(cart_id, CartItem(sku, name, 1, Decimal(price)))
    if consent:
        _grant_consent_for_handles(rt, user_id)
    return rt.carts.get(cart_id)
