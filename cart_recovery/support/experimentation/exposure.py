"""Append-only experiment decision log — lineage behind the aggregate metrics.
``MetricsCollector`` deliberately doesn't keep.

Schedule-time records capture enrollment; trigger-time content records are appended only
after a successful mock send and are keyed per stage. They are decision/delivery telemetry,
not proof that a customer read a message. The companion keeps them in memory.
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
    user_id: str  # the IDENTITY diversion key — stable across a shopper's carts
    experiment: str
    arm: str
    at: datetime
    experiment_version: str = ""  # explicit experiment version at decision time
    cycle: int = 0  # abandonment cycle the assignment was made for
    decision_point: str = ""  # 'schedule' or 'trigger:<stage>'


@dataclass
class ExposureLog:
    records: list[Exposure] = field(default_factory=list)
    # Exposure unit is cart-cycle specific. One shopper can own multiple carts whose cycle
    # counters both start at one; using only the subject would incorrectly collapse them.
    _seen: set[tuple[str, int, str, str, str]] = field(default_factory=set)

    def record(
        self,
        *,
        cart_id: str,
        user_id: str,
        experiment: str,
        arm: str,
        at: datetime,
        experiment_version: str = "",
        cycle: int = 0,
        decision_point: str = "",
    ) -> bool:
        """Append the exposure, returning whether it was *new* (callers only roll up the
        aggregate counter on a genuinely new exposure)."""
        unit = (cart_id, cycle, experiment, experiment_version, decision_point)
        if unit in self._seen:
            return False
        self._seen.add(unit)
        self.records.append(
            Exposure(
                cart_id,
                user_id,
                experiment,
                arm,
                at,
                experiment_version,
                cycle,
                decision_point,
            )
        )
        return True

    def arm_for(
        self, cart_id: str, cycle: int, experiment: str, decision_point: str
    ) -> Optional[str]:
        """The recorded arm for an exact cart-cycle decision."""
        for e in reversed(self.records):
            if (
                e.cart_id == cart_id
                and e.cycle == cycle
                and e.experiment == experiment
                and e.decision_point == decision_point
            ):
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

    Used by the scheduler for schedule-time decisions. Trigger-time content decisions use
    the same record shape after a successful mock send.
    """
    is_new = exposures.record(
        cart_id=cart.cart_id,
        user_id=cart.user_id,
        experiment=experiment,
        arm=arm.key,
        at=at,
        experiment_version=experiments.get(experiment).version,
        cycle=cart.cycle,
        decision_point=decision_point,
    )
    if is_new:
        metrics.record_exposure(experiment, arm.key)
