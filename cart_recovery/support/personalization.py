"""Renders a notification, selecting the template by **rule** at trigger time.

Each template declares the context it applies to (``when``); the engine picks the
most-specific match for the cart's attributes (language, country, value, attempt), falling
back to the per-(family, channel) default. Deterministic context selection — distinct from
the experiment layer, which *randomly* picks the content family passed in as ``family``.
Guests get a neutral greeting; never invent a name.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from cart_recovery.core.models import Cart, Channel, User, cart_attributes
from cart_recovery.infrastructure.channels import RenderedMessage
from cart_recovery.support.targeting import EVERYONE, Audience, Operator, Rule

_CURRENCY_SYMBOL = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹"}


def _money(amount: Decimal, currency: str) -> str:
    symbol = _CURRENCY_SYMBOL.get(currency, "")
    text = f"{symbol}{amount:,.2f}"
    return text if symbol else f"{text} {currency}"


@dataclass(frozen=True)
class Template:
    """One channel's copy for one content family, applicable when ``when`` matches.

    ``family`` is the content-variant id the experiment chose (e.g. 'control'/'discount').
    ``version`` is a stable id for *this* copy (e.g. 'control.email.last_chance'), logged
    on every send so we can audit which template went out. ``when`` is a set of selection
    rules over the render context; the default ``EVERYONE`` makes this the per-(family,
    channel) catch-all (the base versions carry no rules).
    """

    family: str
    channel: Channel
    version: str
    body: str
    subject: Optional[str] = None
    when: Audience = EVERYONE


# Versioned template library. Selection is by rules now, not a composite key — adding a
# language, country, or attempt variant is just another Template with a `when`.
_DEFAULT_TEMPLATES: list[Template] = [
    # ---- control family, English (the per-channel defaults) ---- #
    Template(
        "control",
        Channel.EMAIL,
        "control.email.en",
        subject="You left {item_count} item(s) in your cart",
        body="Hi {name},\n"
        "Your cart still has {top_item}{more} waiting — {total} total.\n"
        "Pick up where you left off before it sells out.",
    ),
    Template(
        "control",
        Channel.SMS,
        "control.sms.en",
        body="{name}, your cart ({top_item}{more}, {total}) is waiting. Finish up: <link>",
    ),
    Template(
        "control",
        Channel.PUSH,
        "control.push.en",
        body="Still thinking it over? {top_item}{more} is in your cart.",
    ),
    # ---- discount family, English ---- #
    Template(
        "discount",
        Channel.EMAIL,
        "discount.email.en",
        subject="Your cart + 10% off inside",
        body="Hi {name},\n"
        "Your {top_item}{more} is still here — {total} total.\n"
        "Use code {discount_code} for 10% off if you check out today.",
    ),
    Template(
        "discount",
        Channel.SMS,
        "discount.sms.en",
        body="{name}, 10% off your cart ({top_item}{more}) with {discount_code}. Finish: <link>",
    ),
    Template(
        "discount",
        Channel.PUSH,
        "discount.push.en",
        body="10% off your cart with {discount_code} — {top_item}{more} is waiting.",
    ),
    # ---- control family, Spanish (language is now just a selection rule) ---- #
    Template(
        "control",
        Channel.EMAIL,
        "control.email.es",
        subject="Dejaste {item_count} artículo(s) en tu carrito",
        body="Hola {name},\n"
        "Tu carrito todavía tiene {top_item}{more} — {total} en total.\n"
        "Termina tu compra antes de que se agote.",
        when=Audience((Rule("language", Operator.EQ, "es"),)),
    ),
    # ---- control family, final-attempt urgency (illustrates attempt-based copy) ---- #
    Template(
        "control",
        Channel.EMAIL,
        "control.email.last_chance",
        subject="Last chance — your {top_item} is about to sell out",
        body="Hi {name},\n"
        "This is your final reminder: {top_item}{more} ({total}) is still in your cart, "
        "but we can't hold it much longer.\n"
        "Check out now before it's gone.",
        when=Audience((Rule("attempt", Operator.GTE, 3),)),
    ),
]


class PersonalizationEngine:
    def __init__(
        self,
        discount_code: str = "SAVE10",
        templates: Optional[list[Template]] = None,
    ) -> None:
        self._discount_code = discount_code
        self._templates = templates if templates is not None else _DEFAULT_TEMPLATES

    def render(
        self,
        cart: Cart,
        user: User,
        channel: Channel,
        family: str,
        *,
        attempt: int = 1,
        cycle: int = 0,
    ) -> RenderedMessage:
        ctx = dict(cart_attributes(cart, user))
        ctx["attempt"] = attempt
        ctx["cycle"] = cycle
        template = self._select(family, channel, ctx)

        top = cart.top_item()
        top_name = top.name if top else "your items"
        more_count = max(cart.distinct_item_count - 1, 0)
        more = f" and {more_count} more" if more_count else ""

        fields = {
            "name": user.contact.first_name or "there",
            "item_count": cart.item_count,
            "top_item": top_name,
            "more": more,
            "total": _money(cart.total, user.contact.currency),
            "discount_code": self._discount_code,
            "attempt": attempt,
        }
        return RenderedMessage(
            channel=channel,
            subject=template.subject.format(**fields) if template.subject else None,
            body=template.body.format(**fields),
            template_version=template.version,
        )

    # -- selection --------------------------------------------------------- #
    def _select(self, family: str, channel: Channel, ctx: dict) -> Template:
        """Most-specific matching template for the family, else the control-family default."""
        best = self._best_match(family, channel, ctx)
        if best is None and family != "control":
            best = self._best_match("control", channel, ctx)
        if best is None:
            raise LookupError(f"no template for family={family!r} channel={channel}")
        return best

    def _best_match(self, family: str, channel: Channel, ctx: dict) -> Optional[Template]:
        candidates = [
            (index, template)
            for index, template in enumerate(self._templates)
            if template.family == family
            and template.channel == channel
            and template.when.matches(ctx)
        ]
        if not candidates:
            return None
        # Most rules wins (most specific); ties broken by registration order (lowest index).
        _, template = max(candidates, key=lambda it: (len(it[1].when.rules), -it[0]))
        return template
