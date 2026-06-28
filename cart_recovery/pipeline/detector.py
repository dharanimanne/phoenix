"""Derives the "abandoned" signal via debounced per-cart checks (no full-table scan).

Invariants: a due check *re-validates against real last-activity* before declaring
abandonment (the false-positive guard); the anchor is `last_activity + threshold`, not the
tick time, so downstream offsets stay correct however coarsely time is advanced.
"""
from __future__ import annotations

import logging
from datetime import datetime

from cart_recovery.pipeline.cart_service import CartService
from cart_recovery.infrastructure.clock import Clock
from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import CartStatus
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.core.events import CartAbandonedEvent, CartActivityEvent, CartPurchasedEvent

logger = logging.getLogger(__name__)


class AbandonmentDetector:
    def __init__(
        self, bus: EventBus, carts: CartService, config: RecoveryConfig, clock: Clock
    ) -> None:
        self._bus = bus
        self._carts = carts
        self._config = config
        self._clock = clock
        # cart_id -> the time we may next evaluate it for abandonment.
        self._watch: dict[str, datetime] = {}
        # cart_id -> activity timestamp the current watch was armed from (debounce).
        self._armed_from: dict[str, datetime] = {}

        bus.subscribe(CartActivityEvent, self._on_activity)
        bus.subscribe(CartPurchasedEvent, self._on_purchase)

    # -- event handlers ----------------------------------------------------- #
    def _on_activity(self, event: CartActivityEvent) -> None:
        cart = self._carts.get(event.cart_id)
        if cart is None or not cart.has_items():
            self._drop(event.cart_id)
            return

        # Debounce: only re-anchor when we've moved past the debounce window since the
        # last arming point (or this is the first activity). Either way the watch time
        # trails last_activity + X, and the fire-time re-validation keeps us correct.
        anchor = self._armed_from.get(event.cart_id)
        if anchor is None or (event.occurred_at - anchor) >= self._config.debounce_window:
            self._armed_from[event.cart_id] = event.occurred_at

        self._watch[event.cart_id] = (
            cart.last_activity_at + self._config.abandonment_inactivity_threshold
        )

    def _on_purchase(self, event: CartPurchasedEvent) -> None:
        self._drop(event.cart_id)

    # -- time-driven evaluation -------------------------------------------- #
    def run_due_checks(self, now: datetime) -> None:
        for cart_id in [cid for cid, when in self._watch.items() if when <= now]:
            cart = self._carts.get(cart_id)
            if (
                cart is None
                or not cart.has_items()
                or cart.status is not CartStatus.ACTIVE
            ):
                self._drop(cart_id)
                continue

            idle = now - cart.last_activity_at
            if idle >= self._config.abandonment_inactivity_threshold:
                anchor = (
                    cart.last_activity_at + self._config.abandonment_inactivity_threshold
                )
                self._carts.mark_abandoned(cart, anchor)
                logger.info(
                    "cart %s abandoned at %s (cycle %d)", cart_id, anchor, cart.cycle
                )
                self._bus.publish(CartAbandonedEvent(cart_id, anchor, cart.cycle))
                self._drop(cart_id)
            else:
                # The user was active more recently than this check assumed; push it out.
                self._watch[cart_id] = (
                    cart.last_activity_at + self._config.abandonment_inactivity_threshold
                )

    # -- internal ----------------------------------------------------------- #
    def _drop(self, cart_id: str) -> None:
        self._watch.pop(cart_id, None)
        self._armed_from.pop(cart_id, None)
