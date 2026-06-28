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
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from cart_recovery.core.models import Cart
    from cart_recovery.support.experimentation.framework import Arm
    from cart_recovery.support.experimentation.registry import ExperimentRegistry
    from cart_recovery.support.metrics import MetricsCollector


@dataclass(frozen=True)
class Exposure:
    cart_id: str
    identity_ref: str          # the IDENTITY diversion key (subject_id) — stable across carts
    experiment: str
    arm: str
    at: datetime
    experiment_version: str = ""  # registry salt at decision time — pins the assignment
    cycle: int = 0                # abandonment cycle the assignment was made for
    decision_point: str = ""      # where the arm bound: 'schedule' | 'trigger'


@dataclass
class ExposureLog:
    records: list[Exposure] = field(default_factory=list)
    # Exposure unit = (subject, cycle, experiment, decision_point). The same subject
    # re-resolving an experiment within a cycle (e.g. CONTENT at every reminder stage) is a
    # single exposure, so the aggregate roll-up isn't inflated by re-derivation or retries.
    _seen: set[tuple[str, int, str, str]] = field(default_factory=set)

    def record(
        self,
        *,
        cart_id: str,
        identity_ref: str,
        experiment: str,
        arm: str,
        at: datetime,
        experiment_version: str = "",
        cycle: int = 0,
        decision_point: str = "",
    ) -> bool:
        """Append the exposure, returning whether it was *new* (callers only roll up the
        aggregate counter on a genuinely new exposure)."""
        unit = (identity_ref, cycle, experiment, decision_point)
        if unit in self._seen:
            return False
        self._seen.add(unit)
        self.records.append(
            Exposure(
                cart_id, identity_ref, experiment, arm, at,
                experiment_version, cycle, decision_point,
            )
        )
        return True

    def latest_arm(self, subject: str, experiment: str) -> Optional[str]:
        """The arm this subject was last assigned for ``experiment`` — the immutable
        record used to attribute outcomes (vs. recomputing from live config)."""
        for e in reversed(self.records):
            if e.identity_ref == subject and e.experiment == experiment:
                return e.arm
        return None

    def for_cart(self, cart_id: str) -> list[Exposure]:
        return [e for e in self.records if e.cart_id == cart_id]

    def counts(self) -> Counter:
        """Aggregate exposures per ``(experiment, arm)`` — the at-a-glance enrollment view."""
        tally: Counter = Counter()
        for exposure in self.records:
            tally[(exposure.experiment, exposure.arm)] += 1
        return tally


def record_exposure(
    exposures: "ExposureLog",
    metrics: "MetricsCollector",
    experiments: "ExperimentRegistry",
    *,
    cart: "Cart",
    experiment: str,
    arm: "Arm",
    at: datetime,
    decision_point: str,
) -> None:
    """Pin the decision-time arm to both the lineage log and the aggregate roll-up.

    Shared by the scheduler (``decision_point='schedule'``) and the dispatcher
    (``'trigger'``) so the exposure-keying contract — subject diversion key, cycle,
    registry salt, and the new-exposure gate on the counter — lives in one place.
    """
    is_new = exposures.record(
        cart_id=cart.cart_id,
        identity_ref=cart.subject_id,
        experiment=experiment,
        arm=arm.key,
        at=at,
        experiment_version=experiments.salt,
        cycle=cart.cycle,
        decision_point=decision_point,
    )
    if is_new:
        metrics.record_exposure(experiment, arm.key)
