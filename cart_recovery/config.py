"""Central, tunable configuration for the recovery system.

Every value a reviewer might want to challenge ("why 30 minutes?") lives here as an
explicit, named assumption rather than a magic number buried in logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Optional


def _default_channel_costs() -> dict:
    # Imported lazily to avoid a config -> models import at module load.
    from cart_recovery.core.models import Channel

    # Indicative per-send unit costs (a guardrail metric: spend grows with volume, so it's
    # tracked and reported alongside the customer-experience guardrails). SMS is the
    # expensive channel; push is effectively free.
    return {
        Channel.EMAIL: Decimal("0.0010"),
        Channel.SMS: Decimal("0.0075"),
        Channel.PUSH: Decimal("0.0001"),
    }


@dataclass(frozen=True)
class RecoveryConfig:
    # ------------------------------------------------------------------ #
    # Abandonment definition
    # ------------------------------------------------------------------ #
    # X — the inactivity threshold. A cart with items is a candidate for
    # abandonment once it has seen no meaningful activity for this long AND no
    # checkout/purchase has happened since the last activity. Stated as an
    # explicit, tunable assumption (the % of jobs cancelled-after-scheduling is
    # the operational signal used to tune it).
    abandonment_inactivity_threshold: timedelta = timedelta(minutes=15)

    # Debounce window (event-bombardment guard). Rapid cart edits should not reset
    # the abandonment timer on every keystroke; we throttle re-arming the detector
    # to at most once per window. Correctness is still guaranteed because the
    # detector re-validates real last-activity at fire time.
    debounce_window: timedelta = timedelta(minutes=10)

    # ------------------------------------------------------------------ #
    # Reminder journey
    # ------------------------------------------------------------------ #
    # Reminder offsets measured FROM the abandonment anchor, not "now" — so the first
    # reminder lands at last_activity + threshold + offsets[0] (detection latency stacks).
    reminder_offsets: tuple[timedelta, ...] = (
        timedelta(minutes=30),
        timedelta(hours=1),
        timedelta(hours=24),
    )

    # ------------------------------------------------------------------ #
    # Experimentation
    # ------------------------------------------------------------------ #
    # Global holdout: a randomised slice of the eligible-abandoned population that
    # receives NO notifications. This is the control group that makes the single
    # most important metric — incremental recovery rate — measurable.
    holdout_percent: int = 10

    # "High-value" cut-off — the audience gate for the conditional timing experiment.
    high_value_threshold: Decimal = Decimal("150.00")

    # ------------------------------------------------------------------ #
    # Consent / jurisdiction (compliance-first eligibility)
    # ------------------------------------------------------------------ #
    # Regions (ContactInfo.country values) we're permitted to market into. None means
    # "no jurisdiction restriction"; an empty/limited set gates everyone outside it out of
    # the recovery program (and out of the experiment denominator).
    allowed_regions: Optional[frozenset[str]] = None

    # ------------------------------------------------------------------ #
    # Guardrails (customer-first)
    # ------------------------------------------------------------------ #
    cooldown_between_messages: timedelta = timedelta(hours=4)
    max_messages_per_cart_per_cycle: int = 3
    # Cross-cart caps on the *stable user* (not the mutable identity ref) — so a guest who
    # is promoted to a known account can't slip past their own caps when the ref changes.
    max_messages_per_user_per_day: int = 3
    # Rolling-window fatigue cap: the real "stop hammering this person" control, independent
    # of calendar-day boundaries. At most N sends to a user within the trailing window.
    max_messages_per_user_per_window: int = 5
    user_fatigue_window: timedelta = timedelta(days=7)

    # ------------------------------------------------------------------ #
    # Operational
    # ------------------------------------------------------------------ #
    # Lease held on a claimed job so a second worker won't double-run it. This is
    # the in-process analogue of SELECT ... FOR UPDATE SKIP LOCKED.
    lease_duration: timedelta = timedelta(minutes=5)
    # Delivery attempts before a job is routed to the DLQ (status DEAD).
    max_attempts: int = 5
    # Base for exponential backoff on transient send failures.
    retry_backoff_base: timedelta = timedelta(minutes=1)

    # Fixed offset added to every fire time. Off by default (kept for back-compat); for
    # spreading a synchronized burst use `jitter_window` below, which is per-job.
    jitter: timedelta = timedelta(0)

    # Per-job deterministic jitter: each job is nudged by hash(idempotency_key) % window,
    # so a burst that all comes due at once is spread evenly across the window instead of
    # firing in a single thundering-herd instant. Deterministic => reproducible in tests.
    # Off (0) by default so the suite asserts exact fire times.
    jitter_window: timedelta = timedelta(0)

    # Optional per-provider safety valve: the most sends a single channel will make in one
    # dispatcher tick. When the budget is hit, remaining jobs stay PENDING and are drained
    # on later ticks (delayed, never dropped — consistent with the spike philosophy).
    # None = unbounded.
    max_sends_per_channel_per_tick: Optional[int] = None

    # Per-send unit cost by channel — summed into the notification-cost guardrail metric.
    channel_send_cost: dict = field(default_factory=_default_channel_costs)
