"""Generic, domain-agnostic experiment mechanics.

An ``Experiment`` is a named set of weighted ``Arm``s (weights sum to 100) plus the unit it
diverts on; business logic reads the chosen arm's typed ``value``, so a new experiment is
*data*, not code. Arm selection is **pure and deterministic** on ``(salt, name, unit-key)``
— which lets the dispatcher re-derive the same arm at trigger time without persisting it,
and makes distinct experiments bucket independently.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from typing import Any, Generic, Mapping, TypeVar

# Targeting primitives live in the shared module so personalization can reuse them without
# depending on the experimentation package; re-exported here for back-compat.
from cart_recovery.support.targeting import EVERYONE, Audience, Operator, Rule

__all__ = [
    "Operator",
    "Rule",
    "Audience",
    "EVERYONE",
    "DiversionUnit",
    "Arm",
    "Experiment",
]

T = TypeVar("T")


class DiversionUnit(Enum):
    """Which stable key an experiment splits the population on.

    IDENTITY is the user/device ref (stable across a shopper's carts); CART is per-cart.
    Extend with new members as genuinely new units are needed — the resolver that maps a
    unit to a key lives in the (cart-aware) registry, not here.
    """

    IDENTITY = "identity"
    CART = "cart"


@dataclass(frozen=True)
class Arm(Generic[T]):
    """One treatment of an experiment: a key, its share of traffic, and a typed payload."""

    key: str
    weight: int  # 0..100; arms within an experiment must sum to 100
    value: T


@dataclass(frozen=True)
class Experiment(Generic[T]):
    name: str
    unit: DiversionUnit
    arms: tuple[Arm[T], ...]
    audience: Audience = EVERYONE  # universal by default
    version: str = "v1"  # immutable label for decision lineage

    def eligible(self, attrs: Mapping[str, Any]) -> bool:
        """Whether a cart with these attributes is in this experiment's population."""
        return self.audience.matches(attrs)

    def __post_init__(self) -> None:
        if not self.arms:
            raise ValueError(f"experiment {self.name!r} must have at least one arm")
        keys = [arm.key for arm in self.arms]
        if len(set(keys)) != len(keys):
            raise ValueError(f"experiment {self.name!r} has duplicate arm keys: {keys}")
        for arm in self.arms:
            # A correct sum can still hide nonsense like (-10, 110); the cumulative-weight
            # walk in `assign` would then route *all* traffic to one arm. Enforce each arm's
            # documented 0..100 range so malformed weights (and invalid holdout percentages)
            # fail loudly at construction.
            if not 0 <= arm.weight <= 100:
                raise ValueError(
                    f"experiment {self.name!r} arm {arm.key!r} weight {arm.weight} "
                    "out of range 0..100"
                )
        total = sum(arm.weight for arm in self.arms)
        if total != 100:
            raise ValueError(
                f"experiment {self.name!r} arm weights must sum to 100, got {total}"
            )

    def assign(self, unit_key: str, salt: str) -> Arm[T]:
        """Deterministically pick one arm for ``unit_key``.

        Hashes ``salt:name:unit_key`` into a 0..99 bucket, then walks the arms by
        cumulative weight — the first arm whose running total exceeds the bucket wins.
        """
        digest = hashlib.sha256(f"{salt}:{self.name}:{unit_key}".encode()).hexdigest()
        bucket = int(digest, 16) % 100
        cumulative = 0
        for arm in self.arms:
            cumulative += arm.weight
            if bucket < cumulative:
                return arm
        return self.arms[-1]  # unreachable when weights sum to 100; defensive
