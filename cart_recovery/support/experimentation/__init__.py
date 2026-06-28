"""Generic, config-driven experimentation.

Public surface:
  * framework — ``Arm``, ``Experiment``, ``DiversionUnit`` (domain-agnostic mechanics)
  * registry  — ``ExperimentRegistry`` (cart-aware orchestration; a pure decision-maker)
  * exposure  — ``ExposureLog`` (append-only per-assignment lineage, written by callers)
  * catalog   — ``ContentPayload`` and the default cart-recovery experiments
"""

from cart_recovery.support.experimentation.catalog import (
    CONTENT,
    HOLDOUT,
    HOLDOUT_ARM_KEY,
    TIMING,
    ContentPayload,
    build_content_experiment,
    build_default_experiments,
    build_holdout_experiment,
    build_timing_experiment,
)
from cart_recovery.support.experimentation.exposure import (
    Exposure,
    ExposureLog,
    record_exposure,
)
from cart_recovery.support.experimentation.framework import (
    EVERYONE,
    Arm,
    Audience,
    DiversionUnit,
    Experiment,
    Operator,
    Rule,
)
from cart_recovery.support.experimentation.registry import ExperimentRegistry

__all__ = [
    "Arm",
    "DiversionUnit",
    "Experiment",
    "Operator",
    "Rule",
    "Audience",
    "EVERYONE",
    "ExperimentRegistry",
    "Exposure",
    "ExposureLog",
    "record_exposure",
    "ContentPayload",
    "build_default_experiments",
    "build_holdout_experiment",
    "build_timing_experiment",
    "build_content_experiment",
    "HOLDOUT",
    "HOLDOUT_ARM_KEY",
    "TIMING",
    "CONTENT",
]
