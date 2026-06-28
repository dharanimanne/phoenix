"""A min-heap keyed by due time — answers "what's due now?" without scanning everything.

Both the abandonment detector's per-cart watches and the in-memory job store use this so a
tick costs O(due · log n), proportional to what is *actually* due, not the total pending set.
(`SqliteJobStore` gets the same property from its `(status, fire_at)` index.)

Entries are never removed eagerly when something is rescheduled or cancelled. Instead the
caller re-validates each popped key against its own authoritative state — *lazy
invalidation* — so a stale entry (an old due time for a key that has since moved or gone) is
simply skipped. This keeps the heap a pure accelerator with no cross-references to maintain.
"""

from __future__ import annotations

import heapq
import itertools
from datetime import datetime
from typing import Iterator


class DueHeap:
    def __init__(self) -> None:
        # (due_at, tie-break seq, key). The monotonic seq keeps ordering total and stable
        # so heapq never has to compare keys.
        self._heap: list[tuple[datetime, int, str]] = []
        self._seq = itertools.count()

    def push(self, due_at: datetime, key: str) -> None:
        heapq.heappush(self._heap, (due_at, next(self._seq), key))

    def drain_due(self, now: datetime) -> Iterator[tuple[datetime, str]]:
        """Yield ``(due_at, key)`` for every entry due at or before ``now``, popping as it
        goes. A consumer that stops early (e.g. on hitting a claim limit) leaves the rest in
        the heap for next time; entries dated after ``now`` are never touched. Pushing a
        *future*-dated entry mid-drain (re-arming) is safe — it won't surface this pass."""
        while self._heap and self._heap[0][0] <= now:
            due_at, _, key = heapq.heappop(self._heap)
            yield due_at, key

    def __len__(self) -> int:
        return len(self._heap)
