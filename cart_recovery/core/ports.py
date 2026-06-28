"""Inbound read ports the outer ``support`` layer depends on.

The support engines (eligibility, suppression, experiment registry) are *trigger-time
services* — the outermost layer in ``core <- infrastructure <- pipeline <- support``. They
need only a **read view** of user state, not the concrete ``UserService`` writer that lives
in ``pipeline``. Importing that concrete service would invert the layering (and create an
import cycle, since ``UserService`` already imports ``support.metrics``).

``UserDirectory`` captures exactly that read surface as a ``Protocol`` in ``core`` — the
innermost layer both ``pipeline`` and ``support`` already depend on. ``UserService``
satisfies it structurally, so the dependency arrow now points inward (support -> core)
instead of outward (support -> pipeline).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Protocol

from cart_recovery.core.models import User


class UserDirectory(Protocol):
    """Read-only view of user (shopper) state consulted by the support layer."""

    def get(self, user_id: str) -> Optional[User]: ...

    def require(self, user_id: str) -> User: ...

    def is_opted_out(self, user_id: str) -> bool: ...

    def sends_today(self, user_id: str, when: datetime) -> int: ...

    def sends_in_window(
        self, user_id: str, when: datetime, window: timedelta
    ) -> int: ...
