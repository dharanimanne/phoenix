"""Source of truth for user (shopper) state — the *only* writer.

The `User` is the stable, cross-cart owner of contact handles, marketing consent, opt-out,
and delivery history. This service replaces the old per-identity ``Guardrails``: every fact
it manages is now keyed on the stable ``user_id`` (not the mutable identity ref), so a
guest -> known promotion preserves consent, opt-out, and frequency/fatigue counters instead
of silently resetting them. Every mutation writes through the ``UserStore``.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Optional

from cart_recovery.core.models import Channel, ContactInfo, IdentityKind, User
from cart_recovery.infrastructure.user_store import InMemoryUserStore, UserStore
from cart_recovery.support.metrics import MetricsCollector


class UserService:  # structurally implements core.ports.UserDirectory (read surface)
    def __init__(
        self,
        store: Optional[UserStore] = None,
        metrics: Optional[MetricsCollector] = None,
    ) -> None:
        self._store: UserStore = store or InMemoryUserStore()
        self._metrics = metrics
        # Serializes the frequency-counter read-check-write so a per-user cap holds under
        # concurrent dispatch. This is the single-process realisation of the "atomic
        # reserve" the design claims; production replaces it with a distributed conditional
        # increment (DB ``UPDATE … WHERE count < cap`` / Redis ``INCR`` with a guard).
        self._reserve_lock = threading.RLock()

    # ---- reads ---- #
    def get(self, user_id: str) -> Optional[User]:
        return self._store.get(user_id)

    def require(self, user_id: str) -> User:
        user = self._store.get(user_id)
        if user is None:
            raise KeyError(f"unknown user {user_id!r}")
        return user

    # ---- lifecycle ---- #
    def ensure(
        self, user_id: str, kind: IdentityKind, contact: ContactInfo
    ) -> User:
        """Return the existing user (unchanged) or create one. The profile is the single
        source of truth, so a second cart for the same user does NOT clobber the first
        profile/consent/history."""
        existing = self._store.get(user_id)
        if existing is not None:
            return existing
        user = User(user_id=user_id, kind=kind, contact=contact)
        self._store.upsert(user)
        return user

    def promote(
        self, user_id: str, account_ref: str, contact: ContactInfo | None = None
    ) -> None:
        """Guest -> known promotion on login. The stable ``user_id`` is deliberately left
        unchanged — only ``kind`` flips and the resolved account id is recorded — so
        consent, opt-out, and frequency/fatigue state survive the stitch (the bug fix). In
        production you'd also merge any pre-existing known-user profile here."""
        user = self.require(user_id)
        user.kind = IdentityKind.KNOWN
        user.account_ref = account_ref
        if contact is not None:
            user.contact = contact
        self._store.upsert(user)

    # ---- consent / opt-out (was Guardrails) ---- #
    def is_opted_out(self, user_id: str) -> bool:
        user = self._store.get(user_id)
        return user is not None and user.opted_out

    def opt_out(self, user_id: str) -> None:
        user = self.require(user_id)
        if user.opted_out:
            return  # idempotent — don't double-count the guardrail metric
        user.opted_out = True
        self._store.upsert(user)
        if self._metrics is not None:
            self._metrics.record_opted_out()

    def grant_consent(self, user_id: str, channel: Channel) -> None:
        user = self.require(user_id)
        user.marketing_consent.add(channel)
        self._store.upsert(user)

    def revoke_consent(self, user_id: str, channel: Channel) -> None:
        user = self.require(user_id)
        user.marketing_consent.discard(channel)
        self._store.upsert(user)

    def has_consent(self, user_id: str, channel: Channel) -> bool:
        user = self._store.get(user_id)
        return user is not None and channel in user.marketing_consent

    # ---- delivery history / frequency (was Guardrails daily_sends) ---- #
    def record_send(self, user_id: str, when: datetime) -> None:
        """Unconditionally commit a send into the delivery history. Prefer
        ``reserve_send`` on the dispatch path — it folds the cap re-check and the commit
        into one atomic step so the frequency cap can't be raced."""
        with self._reserve_lock:
            user = self.require(user_id)
            user.daily_sends[when.date()] = user.daily_sends.get(when.date(), 0) + 1
            user.send_log.append(when)
            user.last_notified_at = when
            self._store.upsert(user)

    def reserve_send(
        self,
        user_id: str,
        when: datetime,
        *,
        max_per_day: int,
        max_per_window: int,
        window: timedelta,
    ) -> bool:
        """Atomically *reserve* a send slot: re-check the per-day and rolling-window caps
        and, only if both still have headroom, commit the increment — all in one step.

        This closes the check-then-act race the ``SuppressionEngine`` read alone can't: two
        triggers for the same user can both pass suppression, but only one can win the
        reservation, so a daily cap of one sends exactly once. The single-process store makes
        this a single critical section; production needs an atomic conditional increment
        (e.g. a DB ``UPDATE ... WHERE count < cap`` or a Redis ``INCR`` with a guard).

        Returns True if the slot was reserved (and committed), False if a cap would be
        breached (no mutation). On a failed publish, call ``release_send`` to roll it back.

        The whole read-check-write runs under ``_reserve_lock`` so the cap is a true critical
        section: two triggers for the same user cannot both pass the check on stale counts and
        both commit. The single-threaded suite never exercised this; `test_frequency_reservation`
        now drives it with two real threads forced to interleave at the check.
        """
        with self._reserve_lock:
            user = self.require(user_id)
            if user.daily_sends.get(when.date(), 0) >= max_per_day:
                return False
            cutoff = when - window
            if sum(1 for ts in user.send_log if ts > cutoff) >= max_per_window:
                return False
            user.daily_sends[when.date()] = user.daily_sends.get(when.date(), 0) + 1
            user.send_log.append(when)
            user.last_notified_at = when
            self._store.upsert(user)
            return True

    def release_send(self, user_id: str, when: datetime) -> None:
        """Roll back a reservation made by ``reserve_send`` when the publish that followed it
        failed, so a transient provider error doesn't permanently consume a cap slot."""
        with self._reserve_lock:
            user = self._store.get(user_id)
            if user is None:
                return
            if user.daily_sends.get(when.date()):
                user.daily_sends[when.date()] -= 1
                if user.daily_sends[when.date()] <= 0:
                    del user.daily_sends[when.date()]
            # Remove one matching timestamp from the rolling-window log.
            if when in user.send_log:
                user.send_log.remove(when)
            user.last_notified_at = max(user.send_log) if user.send_log else None
            self._store.upsert(user)

    def sends_today(self, user_id: str, when: datetime) -> int:
        user = self._store.get(user_id)
        if user is None:
            return 0
        return user.daily_sends.get(when.date(), 0)

    def sends_in_window(
        self, user_id: str, when: datetime, window: timedelta
    ) -> int:
        """Sends to this user within ``window`` ending at ``when`` — the rolling fatigue
        signal (independent of calendar-day boundaries)."""
        user = self._store.get(user_id)
        if user is None:
            return 0
        cutoff = when - window
        return sum(1 for ts in user.send_log if ts > cutoff)
