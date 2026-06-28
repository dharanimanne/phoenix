"""Source of truth for cart state — the *only* writer.

Every mutation bumps `version` and publishes an event (never calls other stages directly).
"Abandoned" is set here only at the detector's request, never by the frontend.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from cart_recovery.infrastructure.clock import Clock
from cart_recovery.core.models import (
    Cart,
    CartItem,
    CartStatus,
    ContactHandles,
    Identity,
    IdentityKind,
)
from cart_recovery.infrastructure.cart_store import CartStore, InMemoryCartStore
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.core.events import CartActivityEvent, CartEventKind, CartPurchasedEvent


class CartService:
    def __init__(
        self, bus: EventBus, clock: Clock, store: Optional[CartStore] = None
    ) -> None:
        self._bus = bus
        self._clock = clock
        # Authoritative cart state lives behind a store seam. The default in-memory store
        # holds live references (identical to the old dict); a SqliteCartStore makes the
        # state durable across a restart. Every mutation writes through.
        self._store: CartStore = store or InMemoryCartStore()

    # ---- reads ---- #
    def get(self, cart_id: str) -> Optional[Cart]:
        return self._store.get(cart_id)

    # ---- lifecycle ---- #
    def create_cart(
        self, cart_id: str, identity: Identity, contact: ContactHandles
    ) -> Cart:
        cart = Cart(cart_id=cart_id, identity=identity, contact=contact)
        self._store.upsert(cart)
        return cart

    def _touch(self, cart: Cart, kind: CartEventKind, now: datetime) -> None:
        # Resumed activity: a cart that was abandoned becomes active again the moment
        # the user does something. The cycle is NOT incremented here — only when it
        # re-abandons — so we don't restart the journey on a single click.
        if cart.status is CartStatus.ABANDONED:
            cart.status = CartStatus.ACTIVE
        cart.last_activity_at = now
        cart.version += 1
        self._store.upsert(cart)
        self._bus.publish(CartActivityEvent(cart.cart_id, kind, now))

    def add_item(self, cart_id: str, item: CartItem) -> None:
        cart = self._require(cart_id)
        existing = next((i for i in cart.items if i.sku == item.sku), None)
        if existing:
            existing.quantity += item.quantity
        else:
            cart.items.append(item)
        self._touch(cart, CartEventKind.ITEM_ADDED, self._clock.now())

    def update_item_quantity(self, cart_id: str, sku: str, quantity: int) -> None:
        cart = self._require(cart_id)
        for i in cart.items:
            if i.sku == sku:
                i.quantity = quantity
        cart.items = [i for i in cart.items if i.quantity > 0]
        self._touch(cart, CartEventKind.ITEM_UPDATED, self._clock.now())

    def remove_item(self, cart_id: str, sku: str) -> None:
        cart = self._require(cart_id)
        cart.items = [i for i in cart.items if i.sku != sku]
        self._touch(cart, CartEventKind.ITEM_REMOVED, self._clock.now())

    def start_checkout(self, cart_id: str) -> None:
        cart = self._require(cart_id)
        self._touch(cart, CartEventKind.CHECKOUT_STARTED, self._clock.now())

    def purchase(self, cart_id: str) -> None:
        cart = self._require(cart_id)
        now = self._clock.now()
        # If the cart had been abandoned, this purchase is a recovery (a win).
        cart.status = (
            CartStatus.RECOVERED
            if cart.cycle > 0
            else CartStatus.PURCHASED
        )
        cart.version += 1
        self._store.upsert(cart)
        self._bus.publish(CartPurchasedEvent(cart_id, now))

    # ---- called by the detector ---- #
    def mark_abandoned(self, cart: Cart, abandoned_at: datetime) -> None:
        cart.status = CartStatus.ABANDONED
        cart.abandoned_at = abandoned_at
        cart.cycle += 1                       # new recovery cycle
        cart.notifications_sent_this_cycle = 0
        cart.version += 1
        self._store.upsert(cart)

    # ---- called by the dispatcher after a successful send ---- #
    def record_notification(self, cart: Cart, now: datetime) -> None:
        cart.last_notified_at = now
        cart.last_notified_cycle = cart.cycle
        cart.notifications_sent_this_cycle += 1
        cart.version += 1
        self._store.upsert(cart)

    # ---- identity resolution / stitching ---- #
    def link_guest_to_user(
        self, cart_id: str, user_id: str, contact: ContactHandles | None = None
    ) -> None:
        """Promote a guest cart to a known user on login. The experimentation subject
        (``cart.subject_id``) is deliberately left unchanged so the shopper keeps their
        arm. In production you'd also merge any pre-existing user cart."""
        cart = self._require(cart_id)
        cart.identity = Identity(IdentityKind.KNOWN, user_id)
        if contact is not None:
            cart.contact = contact
        cart.version += 1
        self._store.upsert(cart)

    # ---- internal ---- #
    def _require(self, cart_id: str) -> Cart:
        cart = self._store.get(cart_id)
        if cart is None:
            raise KeyError(f"unknown cart {cart_id!r}")
        return cart
