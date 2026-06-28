"""Append-only experiment **exposure log** — the per-assignment lineage that the rolled-up
``MetricsCollector`` deliberately doesn't keep.

Each record pins which arm a unit *actually* got at decision time. That makes experiments
evaluable (join exposures to downstream outcomes by cart) and, crucially, reconstructable
after the experiment's arms/weights/salt are retuned: re-deriving a historical assignment
from the *live* config would silently give the wrong answer. In production this is an
analytics sink (a Kafka topic / warehouse table); here it's in-memory like the other seams.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Exposure:
    cart_id: str
    identity_ref: str          # the IDENTITY diversion key — stable across a shopper's carts
    experiment: str
    arm: str
    at: datetime


@dataclass
class ExposureLog:
    records: list[Exposure] = field(default_factory=list)

    def record(
        self,
        *,
        cart_id: str,
        identity_ref: str,
        experiment: str,
        arm: str,
        at: datetime,
    ) -> None:
        self.records.append(Exposure(cart_id, identity_ref, experiment, arm, at))

    def for_cart(self, cart_id: str) -> list[Exposure]:
        return [e for e in self.records if e.cart_id == cart_id]

    def counts(self) -> Counter:
        """Aggregate exposures per ``(experiment, arm)`` — the at-a-glance enrollment view."""
        tally: Counter = Counter()
        for exposure in self.records:
            tally[(exposure.experiment, exposure.arm)] += 1
        return tally
