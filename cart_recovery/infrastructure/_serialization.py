"""Shared datetime <-> ISO-8601 string helpers for the SQLite stores.

Each persisted store (`job_store`, `cart_store`, `user_store`) maps optional datetimes to
nullable TEXT columns the same way; this is that single definition.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse(s: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(s) if s else None
