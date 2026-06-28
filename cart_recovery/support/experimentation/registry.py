"""Cart-aware orchestration over the pure framework — a **pure decision-maker** (it
decides arms; it does not log).

Resolves an experiment's ``DiversionUnit`` to a key off the cart (the only place this
machinery touches the domain), then delegates the draw to ``Experiment.assign``. Callers
pass the ``Experiment`` object so its arm's payload type flows to the call site.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, TypeVar

from cart_recovery.core.models import Cart, cart_attributes
from cart_recovery.core.ports import UserDirectory
from cart_recovery.support.experimentation.framework import (
    Arm,
    DiversionUnit,
    Experiment,
)

T = TypeVar("T")


@dataclass
class ExperimentRegistry:
    experiments: dict[str, Experiment[Any]]
    # Resolves a cart's owning user — needed for audience attributes (identity_kind,
    # language, country) that now live on the User, not the cart.
    users: UserDirectory
    salt: str = "exp-v1"

    def get(self, name: str) -> Experiment[Any]:
        return self.experiments[name]

    def assign(self, experiment: Experiment[T], cart: Cart) -> Optional[Arm[T]]:
        """The arm for this cart, or None if it falls outside the experiment's audience."""
        if not experiment.eligible(self._attributes(cart)):
            return None
        return experiment.assign(self._unit_key(experiment.unit, cart), self.salt)

    def assign_required(self, experiment: Experiment[T], cart: Cart) -> Arm[T]:
        """For universal experiments that must enroll every cart (holdout/timing/content).

        Raises if an audience unexpectedly excludes the cart — a misconfiguration, since
        these experiments are meant to be population-wide.
        """
        arm = self.assign(experiment, cart)
        if arm is None:
            raise ValueError(
                f"experiment {experiment.name!r} excluded a cart it must enroll"
            )
        return arm

    def assignments(self, cart: Cart) -> dict[str, str]:
        """Every experiment's chosen arm for this cart, skipping ones it isn't enrolled in."""
        result: dict[str, str] = {}
        for experiment in self.experiments.values():
            arm = self.assign(experiment, cart)
            if arm is not None:
                result[experiment.name] = arm.key
        return result

    def _unit_key(self, unit: DiversionUnit, cart: Cart) -> str:
        if unit is DiversionUnit.IDENTITY:
            # The stable user key, NOT a mutable identity ref — so a guest -> known
            # promotion can't re-bucket the shopper mid-experiment.
            return cart.user_id
        return cart.cart_id

    def _attributes(self, cart: Cart) -> dict[str, Any]:
        """Targetable attributes pulled off a cart + its owning user, via the shared
        domain projection."""
        return cart_attributes(cart, self.users.require(cart.user_id))
