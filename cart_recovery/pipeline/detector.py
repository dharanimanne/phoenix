"""Derives the "abandoned" signal via debounced per-cart checks (no full-table scan).

Invariants: a due check *re-validates against real last-activity* before declaring
abandonment (the false-positive guard); the anchor is `last_activity + threshold`, not the
tick time, so downstream offsets stay correct however coarsely time is advanced.

Watches are held in a due-time `DueHeap`, so a tick only touches carts that are actually due
— not the whole armed set. `_watch` is the authoritative cart_id -> due-time map; a heap
entry whose due-time no longer matches `_watch` (re-armed or dropped) is a stale tombstone
and is skipped on pop.
"""

from __future__ import annotations

import logging
from datetime import datetime

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.events import CartAbandonedEvent, CartActivityEvent, CartPurchasedEvent
from cart_recovery.core.models import CartStatus
from cart_recovery.infrastructure.clock import Clock
from cart_recovery.infrastructure.due_heap import DueHeap
from cart_recovery.infrastructure.event_bus import EventBus
from cart_recovery.pipeline.cart_service import CartService

logger = logging.getLogger(__name__)


class AbandonmentDetector:
    def __init__(
        self, bus: EventBus, carts: CartService, config: RecoveryConfig, clock: Clock
    ) -> None:
        self._bus = bus
        self._carts = carts
        self._config = config
        self._clock = clock
        # cart_id -> the time we may next evaluate it (authoritative; the heap's truth source).
        self._watch: dict[str, datetime] = {}
        # cart_id -> activity timestamp the current watch was armed from (debounce).
        self._armed_from: dict[str, datetime] = {}
        # Due-time index so run_due_checks is proportional to what's due, not all watches.
        self._due: DueHeap = DueHeap()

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
            self._arm(event.cart_id, event.occurred_at, cart.last_activity_at)

    def _on_purchase(self, event: CartPurchasedEvent) -> None:
        self._drop(event.cart_id)

    # -- time-driven evaluation -------------------------------------------- #
    def run_due_checks(self, now: datetime) -> None:
        for due_at, cart_id in self._due.drain_due(now):
            # Lazy invalidation: a heap entry is live only while it matches `_watch`.
            if self._watch.get(cart_id) != due_at:
                continue
            cart = self._carts.get(cart_id)
            if cart is None or not cart.has_items() or cart.status is not CartStatus.ACTIVE:
                self._drop(cart_id)
                continue

            idle = now - cart.last_activity_at
            if idle >= self._config.abandonment_inactivity_threshold:
                anchor = cart.last_activity_at + self._config.abandonment_inactivity_threshold
                self._carts.mark_abandoned(cart, anchor)
                logger.info("cart %s abandoned at %s (cycle %d)", cart_id, anchor, cart.cycle)
                self._bus.publish(CartAbandonedEvent(cart_id, anchor, cart.cycle))
                self._drop(cart_id)
            else:
                # The user was active more recently than this check assumed; push it out.
                # The re-armed time is always > now (idle < threshold), so it won't be
                # re-drained this pass.
                self._arm(cart_id, cart.last_activity_at, cart.last_activity_at)

    # -- internal ----------------------------------------------------------- #
    def _arm(self, cart_id: str, armed_from: datetime, last_activity: datetime) -> None:
        due = last_activity + self._config.abandonment_inactivity_threshold
        # Order matters on a torn write (an exception mid-`_arm`). Push the accelerator entry
        # FIRST: extra heap entries are always safe — lazy invalidation skips any that don't
        # match `_watch` — so a partial completion leaves a harmless tombstone, never an
        # orphaned watch (an authoritative due with no heap entry to drain it). Flip the
        # authoritative `_watch` only once the entry exists; until then the previous watch and
        # its live heap entry stay valid. Set the debounce gate LAST so a torn first-arm leaves
        # it open and the next activity event can re-arm rather than being suppressed. This is
        # not atomicity — a process kill still loses all in-memory state — it just removes the
        # one reachable ordering in which authority points at a non-existent heap entry.
        self._due.push(due, cart_id)
        self._watch[cart_id] = due
        self._armed_from[cart_id] = armed_from

    def _drop(self, cart_id: str) -> None:
        # Leave any heap entry as a tombstone; it'll be skipped (no longer in `_watch`).
        self._watch.pop(cart_id, None)
        self._armed_from.pop(cart_id, None)
