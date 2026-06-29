"""Online aggregate metrics — rolled-up business KPIs (vs. the ``ExposureLog``'s
per-assignment lineage). Surfaces the north-star:

    incremental recovery rate = recovery rate (treated) − recovery rate (holdout)

over the *eligible-abandoned* denominator, plus additive operational counters.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal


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
    # Per-channel dispatch dimension — so a flaky provider is observable, not hidden in the
    # global transient/bounce counters. Keyed by the channel's string value (this module
    # stays free of domain imports, as `skipped` keys by a string reason).
    channel_sends: Counter = field(default_factory=Counter)  # successful fires, by channel
    # keyed by (channel, kind) where kind is "transient" | "permanent".
    channel_failures: Counter = field(default_factory=Counter)

    # ---- guardrail metrics (customer-experience + spend) ---- #
    opted_out: int = 0  # marketing opt-outs recorded (rate vs. fired)
    notification_cost_total: Decimal = Decimal("0")  # summed per-send unit cost
    # Hard bounces — captured synchronously from the provider's send result (a permanent
    # delivery failure). Spam complaints and engagement are intentionally not modeled: they
    # only arrive asynchronously, which we've chosen to keep out of this design.
    bounced: int = 0  # hard bounces (undeliverable handle)

    # Future work (deliberately out of scope here): spam-complaint rate, engagement-drop-from-
    # over-notification, and conversion-cannibalization all need an asynchronous feedback
    # channel and/or cohort isolation beyond these online counters.

    # ---- system-health metrics ---- #
    cancelled_after_scheduling: int = 0  # jobs torn down post-schedule (e.g. purchase)
    retries: int = 0  # transient-failure re-attempts scheduled
    transient_errors: int = 0  # transient send failures observed
    # Dispatch queue lag: how late a job fires vs. its fire_at (seconds).
    lag_total_seconds: float = 0.0
    lag_max_seconds: float = 0.0
    lag_count: int = 0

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

    def record_channel_send(self, channel: str) -> None:
        self.channel_sends[channel] += 1

    def record_channel_failure(self, channel: str, kind: str) -> None:
        # kind: "transient" (retried/soft-reject) or "permanent" (hard bounce).
        self.channel_failures[(channel, kind)] += 1

    def record_recovered(self, in_holdout: bool) -> None:
        if in_holdout:
            self.recovered_holdout += 1
        else:
            self.recovered_treated += 1

    # ---- guardrail recorders ---- #
    def record_opted_out(self) -> None:
        self.opted_out += 1

    def record_cost(self, amount: Decimal) -> None:
        self.notification_cost_total += amount

    def record_bounced(self) -> None:
        self.bounced += 1

    # ---- system-health recorders ---- #
    def record_cancelled(self, n: int) -> None:
        self.cancelled_after_scheduling += n

    def record_retry(self) -> None:
        self.retries += 1

    def record_transient_error(self) -> None:
        self.transient_errors += 1

    def record_lag(self, seconds: float) -> None:
        # Lag can be slightly negative if a job is claimed a hair early; clamp at 0.
        seconds = max(seconds, 0.0)
        self.lag_total_seconds += seconds
        self.lag_max_seconds = max(self.lag_max_seconds, seconds)
        self.lag_count += 1

    # ---- derived ---- #
    @property
    def opt_out_rate(self) -> float:
        """Opt-outs per fired notification — the headline customer-friction guardrail."""
        return self.opted_out / self.fired if self.fired else 0.0

    @property
    def bounce_rate(self) -> float:
        """Hard bounces per provider-reaching attempt (delivered + bounced)."""
        attempts = self.fired + self.bounced
        return self.bounced / attempts if attempts else 0.0

    @property
    def cancellation_rate(self) -> float:
        """Fraction of scheduled triggers torn down before firing — tunes the abandonment
        threshold (a high rate means we schedule too eagerly)."""
        return self.cancelled_after_scheduling / self.scheduled if self.scheduled else 0.0

    @property
    def avg_lag_seconds(self) -> float:
        return self.lag_total_seconds / self.lag_count if self.lag_count else 0.0

    # ---- recovery rates ---- #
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
            f"  Ineligible carts (policy):     {self.ineligible}",
            f"  Recovered (treated):           {self.recovered_treated}",
            f"  Recovered (holdout):           {self.recovered_holdout}",
            f"  Treated recovery rate:         {self.treated_recovery_rate:.0%}",
            f"  Holdout recovery rate:         {self.holdout_recovery_rate:.0%}",
            f"  >> Incremental recovery rate:  {self.incremental_recovery_rate:+.0%}",
            "  ── Guardrails ───────────────────────────────────────",
            f"  Opt-outs (rate):               {self.opted_out} ({self.opt_out_rate:.1%})",
            f"  Hard bounces (rate):           {self.bounced} ({self.bounce_rate:.1%})",
            f"  Notification cost (total):     ${self.notification_cost_total:.4f}",
            "  ── System health ────────────────────────────────────",
            f"  Cancelled after scheduling:    {self.cancelled_after_scheduling} "
            f"({self.cancellation_rate:.0%})",
            f"  Retries / transient errors:    {self.retries} / {self.transient_errors}",
            f"  Dispatch lag avg / max (s):    {self.avg_lag_seconds:.1f} / "
            f"{self.lag_max_seconds:.1f}",
        ]
        if self.skipped:
            lines.append("  Suppressed (operational), by reason:")
            for reason, n in sorted(self.skipped.items()):
                lines.append(f"      {reason:18} {n}")
        if self.exposures:
            lines.append("  Experiment exposures, by arm:")
            for (experiment, arm), n in sorted(self.exposures.items()):
                lines.append(f"      {experiment}:{arm:14} {n}")
        if self.channel_failures:
            lines.append("  Failures by channel (sent / transient / permanent, fail-rate):")
            channels = sorted(
                {channel for channel, _ in self.channel_failures}
                | set(self.channel_sends)
            )
            for channel in channels:
                sent = self.channel_sends[channel]
                transient = self.channel_failures[(channel, "transient")]
                permanent = self.channel_failures[(channel, "permanent")]
                failures = transient + permanent
                attempts = sent + failures
                rate = failures / attempts if attempts else 0.0
                lines.append(
                    f"      {channel:8} {sent} / {transient} / {permanent} ({rate:.0%})"
                )
        lines.append("────────────────────────────────────────────────────────")
        return "\n".join(lines)
