"""Central, tunable configuration for the recovery system.

Every value a reviewer might want to challenge ("why 30 minutes?") lives here as an
explicit, named assumption rather than a magic number buried in logic.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal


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
    # Guardrails (customer-first)
    # ------------------------------------------------------------------ #
    cooldown_between_messages: timedelta = timedelta(hours=4)
    max_messages_per_cart_per_cycle: int = 3
    max_messages_per_identity_per_day: int = 3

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

    # Spreads fire times to avoid a thundering herd at peak; off here for determinism.
    jitter: timedelta = timedelta(0)
