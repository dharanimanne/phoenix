"""Events that flow over the event bus — the contracts between components.

Keeping these as small frozen dataclasses makes the communication paths explicit:
  Cart frontends ──CartActivityEvent──▶ AbandonmentDetector
  Cart frontends ──CartPurchasedEvent─▶ AbandonmentDetector / Suppression / Metrics
  AbandonmentDetector ──CartAbandonedEvent──▶ NotificationScheduler
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


def _new_event_id() -> str:
    return str(uuid.uuid4())


class CartEventKind(str, Enum):
    ITEM_ADDED = "item_added"
    ITEM_UPDATED = "item_updated"
    ITEM_REMOVED = "item_removed"
    CHECKOUT_STARTED = "checkout_started"


@dataclass(frozen=True)
class CartActivityEvent:
    """Any meaningful cart mutation. The detector debounces these to (re)arm a check."""
    cart_id: str
    kind: CartEventKind
    occurred_at: datetime
    # Unique id so consumers can dedup a redelivered event (the general primitive; the
    # outcome path also dedups on its semantic key — see runtime.on_purchase).
    event_id: str = field(default_factory=_new_event_id)


@dataclass(frozen=True)
class CartPurchasedEvent:
    cart_id: str
    occurred_at: datetime
    event_id: str = field(default_factory=_new_event_id)


@dataclass(frozen=True)
class CartAbandonedEvent:
    """Derived signal emitted by the detector once X has elapsed with no activity."""
    cart_id: str
    abandoned_at: datetime           # the anchor: last_activity + X
    cycle: int
    event_id: str = field(default_factory=_new_event_id)
