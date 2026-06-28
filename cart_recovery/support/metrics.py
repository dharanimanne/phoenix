"""Online aggregate metrics — rolled-up business KPIs (vs. the ``ExposureLog``'s
per-assignment lineage). Surfaces the north-star:

    incremental recovery rate = recovery rate (treated) − recovery rate (holdout)

over the *eligible-abandoned* denominator, plus additive operational counters.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field


@dataclass
class MetricsCollector:
    abandoned_eligible_treated: int = 0
    abandoned_eligible_holdout: int = 0
    unreachable: int = 0
    ineligible: int = 0
    scheduled: int = 0
    fired: int = 0
    deferred: int = 0
    dead_lettered: int = 0
    recovered_treated: int = 0
    recovered_holdout: int = 0
    skipped: Counter = field(default_factory=Counter)
    # Per-(experiment, arm) enrollment — the aggregate roll-up of the ExposureLog, so each
    # experiment's arms can actually be compared (the holdout vs. treated split alone can't).
    exposures: Counter = field(default_factory=Counter)

    # ---- recorders (called by components) ---- #
    def record_abandoned(self, in_holdout: bool) -> None:
        if in_holdout:
            self.abandoned_eligible_holdout += 1
        else:
            self.abandoned_eligible_treated += 1

    def record_unreachable(self) -> None:
        self.unreachable += 1

    def record_ineligible(self) -> None:
        # Reachable but not sendable: no marketing consent, or outside an allowed region.
        self.ineligible += 1

    def record_scheduled(self) -> None:
        self.scheduled += 1

    def record_fired(self) -> None:
        self.fired += 1

    def record_deferred(self) -> None:
        # Held back by a per-channel tick budget — will be retried on a later tick.
        self.deferred += 1

    def record_skipped(self, reason: str) -> None:
        self.skipped[reason] += 1

    def record_dead(self) -> None:
        self.dead_lettered += 1

    def record_exposure(self, experiment: str, arm: str) -> None:
        self.exposures[(experiment, arm)] += 1

    def record_recovered(self, in_holdout: bool) -> None:
        if in_holdout:
            self.recovered_holdout += 1
        else:
            self.recovered_treated += 1

    # ---- derived ---- #
    @property
    def treated_recovery_rate(self) -> float:
        return (
            self.recovered_treated / self.abandoned_eligible_treated
            if self.abandoned_eligible_treated
            else 0.0
        )

    @property
    def holdout_recovery_rate(self) -> float:
        return (
            self.recovered_holdout / self.abandoned_eligible_holdout
            if self.abandoned_eligible_holdout
            else 0.0
        )

    @property
    def incremental_recovery_rate(self) -> float:
        """The headline: lift attributable to the system vs. a no-notification holdout."""
        return self.treated_recovery_rate - self.holdout_recovery_rate

    def summary(self) -> str:
        lines = [
            "── Metrics ─────────────────────────────────────────────",
            f"  Eligible-abandoned (treated):  {self.abandoned_eligible_treated}",
            f"  Eligible-abandoned (holdout):  {self.abandoned_eligible_holdout}",
            f"  Triggers scheduled:            {self.scheduled}",
            f"  Triggers fired:                {self.fired}",
            f"  Dead-lettered:                 {self.dead_lettered}",
            f"  Unreachable carts:             {self.unreachable}",
            f"  Ineligible carts (no consent): {self.ineligible}",
            f"  Recovered (treated):           {self.recovered_treated}",
            f"  Recovered (holdout):           {self.recovered_holdout}",
            f"  Treated recovery rate:         {self.treated_recovery_rate:.0%}",
            f"  Holdout recovery rate:         {self.holdout_recovery_rate:.0%}",
            f"  >> Incremental recovery rate:  {self.incremental_recovery_rate:+.0%}",
        ]
        if self.skipped:
            lines.append("  Suppressed (operational), by reason:")
            for reason, n in sorted(self.skipped.items()):
                lines.append(f"      {reason:18} {n}")
        if self.exposures:
            lines.append("  Experiment exposures, by arm:")
            for (experiment, arm), n in sorted(self.exposures.items()):
                lines.append(f"      {experiment}:{arm:14} {n}")
        lines.append("────────────────────────────────────────────────────────")
        return "\n".join(lines)
