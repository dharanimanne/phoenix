"""Shared, domain-free predicate primitives: ``Rule`` (one `<attr> <op> <value>`) and
``Audience`` (their AND). Evaluated against a generic attributes mapping, so the same
machinery drives both experiment targeting and personalization template selection.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping


class Operator(Enum):
    """Comparison used by a ``Rule``."""

    EQ = "eq"
    NEQ = "neq"
    IN = "in"
    NOT_IN = "not_in"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"

    def evaluate(self, attribute_value: Any, target: Any) -> bool:
        return _EVALUATORS[self](attribute_value, target)


# Dispatch table kept beside the enum (function values can't be enum members directly).
_EVALUATORS: dict[Operator, Callable[[Any, Any], bool]] = {
    Operator.EQ: operator.eq,
    Operator.NEQ: operator.ne,
    Operator.IN: lambda a, b: a in b,
    Operator.NOT_IN: lambda a, b: a not in b,
    Operator.GT: operator.gt,
    Operator.GTE: operator.ge,
    Operator.LT: operator.lt,
    Operator.LTE: operator.le,
}


@dataclass(frozen=True)
class Rule:
    """One condition: ``<attribute> <op> <value>``.

    Evaluated against a generic attributes mapping, so this stays domain-free. A missing
    attribute fails the rule (the subject simply doesn't match).
    """

    attribute: str
    op: Operator
    value: Any

    def matches(self, attrs: Mapping[str, Any]) -> bool:
        if self.attribute not in attrs:
            return False
        return self.op.evaluate(attrs[self.attribute], self.value)


@dataclass(frozen=True)
class Audience:
    """A set of rules combined with AND. The empty audience (``EVERYONE``) matches all."""

    rules: tuple[Rule, ...] = ()

    def matches(self, attrs: Mapping[str, Any]) -> bool:
        return all(rule.matches(attrs) for rule in self.rules)


EVERYONE = Audience()
