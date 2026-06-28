"""Event bus seam — components publish/subscribe instead of calling each other.

In-memory and synchronous here for determinism; in production a durable broker (Kafka/SQS)
provides fan-out, replay, and the buffer that absorbs spike back-pressure.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable, Protocol

Handler = Callable[[Any], None]


class EventBus(Protocol):
    def publish(self, event: Any) -> None: ...
    def subscribe(self, event_type: type, handler: Handler) -> None: ...


class InMemoryEventBus:
    def __init__(self) -> None:
        self._handlers: dict[type, list[Handler]] = defaultdict(list)
        # An audit trail of everything published — handy for assertions in tests.
        self.published: list[Any] = []

    def subscribe(self, event_type: type, handler: Handler) -> None:
        self._handlers[event_type].append(handler)

    def publish(self, event: Any) -> None:
        self.published.append(event)
        # A real broker delivers async + at-least-once, so handlers are written idempotent.
        for handler in list(self._handlers[type(event)]):
            handler(event)
