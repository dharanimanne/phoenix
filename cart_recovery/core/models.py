"""Domain entities and enums — the data layer shared across all components.

Load-bearing: "abandoned" is a *derived* status (set by the detector, never the
frontend); `Cart.version` guards the purchase-time race and `cycle` tracks re-abandonment;
`NotificationJob` is deliberately minimal so variant/content can be resolved late.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Optional


class Channel(str, Enum):
    EMAIL = "email"
    SMS = "sms"
    PUSH = "push"


class CartStatus(str, Enum):
    ACTIVE = "active"
    ABANDONED = "abandoned"       # derived by the AbandonmentDetector
    RECOVERED = "recovered"       # purchased after having been abandoned (a win)
    PURCHASED = "purchased"       # purchased while active (also suppresses any jobs)


class JobStatus(str, Enum):
    PENDING = "pending"
    FIRED = "fired"
    SKIPPED = "skipped"           # should-fire check said no (suppressed/duplicate)
    CANCELLED = "cancelled"       # proactively torn down (e.g. on purchase)
    DEAD = "dead"                 # exhausted retries -> dead-letter queue


class IdentityKind(str, Enum):
    KNOWN = "known"               # resolved to a user account
    GUEST = "guest"               # anonymous device/session


@dataclass(frozen=True)
class ContactInfo:
    """A user's contact and profile data: the channel handles they can be reached on plus
    the locale/region/currency/name used to personalise and route. "Contactable" is
    first-class — the scheduler only schedules, and the dispatcher only fires, on channels
    with a handle. A frozen value object owned by the `User` (a stable, cross-cart profile)
    and replaced wholesale, never mutated in place; not duplicated per cart."""
    email: Optional[str] = None
    phone: Optional[str] = None
    push_token: Optional[str] = None
    first_name: Optional[str] = None
    locale: str = "en-US"
    # Region as a first-class profile attribute. Carried explicitly rather than parsed out
    # of `locale`: the BCP 47 region subtag isn't reliably positional (e.g. `zh-Hant-TW`
    # has the region in third place), so deriving it by index silently misroutes those tags.
    country: str = "US"
    currency: str = "USD"

    def handle_for(self, channel: Channel) -> Optional[str]:
        """The contact handle this channel sends to, or None if unreachable on it.
        Single source of truth for the channel -> handle mapping."""
        return {
            Channel.EMAIL: self.email,
            Channel.SMS: self.phone,
            Channel.PUSH: self.push_token,
        }[channel]

    def channel_available(self, channel: Channel) -> bool:
        return self.handle_for(channel) is not None

    def reachable_channels(self) -> list[Channel]:
        return [c for c in Channel if self.channel_available(c)]


@dataclass
class User:
    """The shopper — the stable, cross-cart owner of contact handles, consent, and
    delivery history.

    Keyed by a stable ``user_id`` pinned at creation (for a guest, the device/session ref).
    It is deliberately NOT changed when a guest is promoted to a known account — instead
    ``kind`` flips to KNOWN and ``account_ref`` records the resolved account — so experiment
    bucketing AND consent/frequency state survive identity stitching. This is what closes
    the gap where a promotion used to reset a shopper's caps and drop their opt-out.
    """
    user_id: str
    kind: IdentityKind
    contact: ContactInfo
    account_ref: Optional[str] = None     # known-account id captured at promotion (audit)
    # Affirmative marketing consent, per channel. A contact *handle* is reachability, NOT
    # permission — only a recorded grant here makes a channel sendable.
    opted_out: bool = False
    marketing_consent: set[Channel] = field(default_factory=set)
    # Cross-cart delivery history — keyed on the stable user, so a guest -> known promotion
    # can't reset it. ``daily_sends`` powers the per-day cap; ``send_log`` the rolling
    # fatigue window; ``last_notified_at`` the most-recent contact.
    daily_sends: dict[date, int] = field(default_factory=dict)
    send_log: list[datetime] = field(default_factory=list)
    last_notified_at: Optional[datetime] = None

    @property
    def is_guest(self) -> bool:
        return self.kind is IdentityKind.GUEST


@dataclass
class CartItem:
    sku: str
    name: str
    quantity: int
    unit_price: Decimal

    @property
    def line_total(self) -> Decimal:
        return self.unit_price * self.quantity


@dataclass
class Cart:
    cart_id: str
    # Reference to the owning `User` (the stable diversion key for IDENTITY experiments and
    # the owner of contact/consent/frequency). Pinned at creation and preserved across a
    # guest -> known promotion, so identity stitching never re-buckets the shopper.
    user_id: str
    items: list[CartItem] = field(default_factory=list)
    status: CartStatus = CartStatus.ACTIVE
    last_activity_at: Optional[datetime] = None
    abandoned_at: Optional[datetime] = None

    # Re-abandonment counter; jobs carry the cycle they belong to and stale-cycle jobs
    # are suppressed.
    cycle: int = 0
    # Optimistic-concurrency token, bumped on every mutation (purchase-race detection).
    version: int = 0

    # Per-cart/per-cycle cadence bookkeeping (distinct from the User's cross-cart fatigue
    # history); persists across cycles on purpose.
    last_notified_at: Optional[datetime] = None
    last_notified_cycle: int = 0
    notifications_sent_this_cycle: int = 0

    # --- derived helpers (used by personalization / suppression) --- #
    @property
    def item_count(self) -> int:
        return sum(i.quantity for i in self.items)

    @property
    def distinct_item_count(self) -> int:
        return len(self.items)

    @property
    def total(self) -> Decimal:
        return sum((i.line_total for i in self.items), Decimal("0"))

    def top_item(self) -> Optional[CartItem]:
        """Highest-value line — the anchor item for the recovery message."""
        return max(self.items, default=None, key=lambda i: i.line_total)

    def has_items(self) -> bool:
        return self.item_count > 0


def cart_attributes(cart: Cart, user: User) -> dict[str, Any]:
    """Project a cart + its owning user onto the attributes targeting/personalization
    rules match on.

    The single source of truth for "language = locale primary subtag" and "country = the
    explicit profile region", shared by the experiment registry and the personalization
    resolver. Language/country/identity-kind come from the User (the profile owner); value
    comes from the cart. Language is the locale's first subtag (unambiguously positional);
    region is a dedicated field (see `ContactInfo.country`), not parsed out of the locale.
    """
    return {
        "language": user.contact.locale.split("-")[0].lower(),     # 'en-US' -> 'en'
        "country": user.contact.country,                           # explicit, e.g. 'US'
        "identity_kind": user.kind.value,                          # 'known' | 'guest'
        "cart_value": cart.total,                                  # Decimal
    }


@dataclass
class NotificationJob:
    """A persisted, time-indexed trigger. Minimal by design (see module docstring)."""
    job_id: str
    cart_id: str
    fire_at: datetime
    stage: int                       # index into the reminder journey (0, 1, 2, ...)
    cycle: int                       # abandonment cycle this job belongs to
    idempotency_key: str             # f"{cart_id}:{cycle}:{stage}" — once-only guarantee
    status: JobStatus = JobStatus.PENDING
    attempts: int = 0
    lease_until: Optional[datetime] = None
    # Monotonic fencing token, bumped each time the job is claimed. A worker carries the
    # token it claimed with; a write whose token is older than the stored one (its lease was
    # reclaimed by another worker) is rejected, so a stale worker can't clobber live state.
    lease_token: Optional[int] = None
    last_error: Optional[str] = None
