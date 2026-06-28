"""The cart-recovery experiments, expressed as data. Adding or retuning one is a change
here, not in the pipeline; control arms are seeded from ``RecoveryConfig``.

Experiments today:
  * ``HOLDOUT``  — the global control. ``value`` is ``suppress: bool``; the holdout arm
    suppresses *all* notifications, which is what makes incremental recovery measurable.
  * ``TIMING``  — the reminder schedule, a *conditional* experiment (an ``audience``): only
    high-value, known carts are enrolled and bucketed into a cadence (control / faster /
    slower); everyone else falls back to the default ``reminder_offsets``. Binds at SCHEDULE
    time (the offsets *are* the schedule).
  * ``CONTENT`` — template + channel preference. Binds at TRIGGER time, so creative can
    change without rescheduling a single persisted job.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from cart_recovery.config import RecoveryConfig
from cart_recovery.core.models import Channel
from cart_recovery.support.experimentation.framework import (
    Arm,
    Audience,
    DiversionUnit,
    Experiment,
    Operator,
    Rule,
)

# Stable experiment names — used as the registry keys and as dispatch/scheduler handles.
HOLDOUT = "global_holdout"
TIMING = "reminder_timing"
CONTENT = "reminder_content"

# The control arm of the holdout experiment. A stored exposure with this arm is the
# immutable record that a subject was in the no-notification control group — used to
# attribute outcomes without recomputing from (mutable) live config.
HOLDOUT_ARM_KEY = "holdout"


@dataclass(frozen=True)
class ContentPayload:
    """What a content arm resolves to: which template to render, in which channel order."""

    template_id: str
    preferred_channel_order: tuple[Channel, ...]


def build_holdout_experiment(config: RecoveryConfig) -> Experiment[bool]:
    """Holdout as a normal experiment: the holdout arm's ``value`` is ``suppress=True``."""
    held = config.holdout_percent
    return Experiment(
        HOLDOUT,
        DiversionUnit.IDENTITY,
        (
            Arm(HOLDOUT_ARM_KEY, held, True),
            Arm("treated", 100 - held, False),
        ),
    )


def build_timing_experiment(
    config: RecoveryConfig,
) -> Experiment[tuple[timedelta, ...]]:
    """A *conditional* cadence test on high-value, known carts.

    Three arms probe the schedule around the configured baseline: ``control`` is
    ``config.reminder_offsets``, ``accelerated`` nudges earlier, ``relaxed`` later. Carts
    outside the audience are not enrolled (``assign`` returns None) and the scheduler falls
    back to the default offsets — they are not in the experiment at all.
    """
    return Experiment(
        TIMING,
        DiversionUnit.IDENTITY,
        (
            Arm("control", 34, config.reminder_offsets),
            Arm(
                "accelerated",
                33,
                (timedelta(minutes=15), timedelta(minutes=45), timedelta(hours=6)),
            ),
            Arm(
                "relaxed",
                33,
                (timedelta(hours=1), timedelta(hours=4), timedelta(hours=48)),
            ),
        ),
        audience=Audience(
            (
                Rule("identity_kind", Operator.EQ, "known"),
                Rule("cart_value", Operator.GTE, config.high_value_threshold),
            )
        ),
    )


def build_content_experiment(config: RecoveryConfig) -> Experiment[ContentPayload]:
    order = (Channel.EMAIL, Channel.PUSH, Channel.SMS)
    return Experiment(
        CONTENT,
        DiversionUnit.IDENTITY,
        (
            Arm("control", 50, ContentPayload("control", order)),
            Arm("discount", 50, ContentPayload("discount", order)),
        ),
    )


def build_default_experiments(config: RecoveryConfig) -> dict[str, Experiment[Any]]:
    return {
        HOLDOUT: build_holdout_experiment(config),
        TIMING: build_timing_experiment(config),
        CONTENT: build_content_experiment(config),
    }
