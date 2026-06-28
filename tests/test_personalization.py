"""Rule-based template selection: copy varies by attempt, cart value, country, language.

The resolver picks the most-specific template whose rules match the cart's context, with a
per-(family, channel) default fallback and a final fall back to the control family. These
tests inject a purpose-built template set so selection behaviour is asserted in isolation.
"""

from __future__ import annotations

import unittest
from decimal import Decimal

from cart_recovery.core.models import (
    Cart,
    CartItem,
    Channel,
    ContactInfo,
    IdentityKind,
    User,
    cart_attributes,
)
from cart_recovery.support.personalization import PersonalizationEngine, Template
from cart_recovery.support.targeting import Audience, Operator, Rule


def _make(
    *,
    locale: str = "en-US",
    country: str = "US",
    price: str = "100.00",
    kind: IdentityKind = IdentityKind.KNOWN,
) -> tuple[Cart, User]:
    """A cart + its owning user (language/country/kind live on the user now)."""
    user = User(
        user_id="ref-c1",
        kind=kind,
        contact=ContactInfo(
            email="x@example.com", first_name="Sam", locale=locale, country=country
        ),
    )
    cart = Cart("c1", "ref-c1")
    cart.items.append(CartItem("SKU", "Wool Coat", 1, Decimal(price)))
    return cart, user


def _engine(templates: list[Template]) -> PersonalizationEngine:
    return PersonalizationEngine(templates=templates)


_DEFAULT = Template("control", Channel.EMAIL, "default", body="Hi {name}, your cart awaits.")


class CartAttributesTests(unittest.TestCase):
    def test_country_comes_from_explicit_field_not_locale(self) -> None:
        # Region is a profile field; language still derives from the locale's first subtag.
        cart, user = _make(locale="zh-Hant-TW", country="TW")
        attrs = cart_attributes(cart, user)
        self.assertEqual(attrs["country"], "TW")
        self.assertEqual(attrs["language"], "zh")

    def test_country_defaults_to_us(self) -> None:
        cart, user = _make()
        self.assertEqual(cart_attributes(cart, user)["country"], "US")


class TemplateSelectionTests(unittest.TestCase):
    def test_selects_by_attempt(self) -> None:
        last_chance = Template(
            "control",
            Channel.EMAIL,
            "last_chance",
            body="Last chance {name}!",
            when=Audience((Rule("attempt", Operator.GTE, 3),)),
        )
        engine = _engine([_DEFAULT, last_chance])
        cart, user = _make()
        self.assertIn("awaits", engine.render(cart, user, Channel.EMAIL, "control", attempt=1).body)
        self.assertIn(
            "Last chance", engine.render(cart, user, Channel.EMAIL, "control", attempt=3).body
        )

    def test_selects_by_cart_value(self) -> None:
        vip = Template(
            "control",
            Channel.EMAIL,
            "vip",
            body="A little extra for you, {name}.",
            when=Audience((Rule("cart_value", Operator.GTE, Decimal("300")),)),
        )
        engine = _engine([_DEFAULT, vip])
        hv_cart, hv_user = _make(price="410.00")
        lv_cart, lv_user = _make(price="120.00")
        self.assertIn("extra", engine.render(hv_cart, hv_user, Channel.EMAIL, "control").body)
        self.assertIn("awaits", engine.render(lv_cart, lv_user, Channel.EMAIL, "control").body)

    def test_selects_by_country(self) -> None:
        gb = Template(
            "control",
            Channel.EMAIL,
            "gb",
            body="Mind the gap in your basket, {name}.",
            when=Audience((Rule("country", Operator.EQ, "GB"),)),
        )
        engine = _engine([_DEFAULT, gb])
        gb_cart, gb_user = _make(country="GB")
        us_cart, us_user = _make(country="US")
        self.assertIn("basket", engine.render(gb_cart, gb_user, Channel.EMAIL, "control").body)
        self.assertIn("awaits", engine.render(us_cart, us_user, Channel.EMAIL, "control").body)

    def test_language_fallback_via_rule(self) -> None:
        es = Template(
            "control",
            Channel.EMAIL,
            "es",
            body="Hola {name}, tu carrito te espera.",
            when=Audience((Rule("language", Operator.EQ, "es"),)),
        )
        engine = _engine([_DEFAULT, es])
        es_cart, es_user = _make(locale="es-ES")
        fr_cart, fr_user = _make(locale="fr-FR")
        self.assertIn("Hola", engine.render(es_cart, es_user, Channel.EMAIL, "control").body)
        self.assertIn("awaits", engine.render(fr_cart, fr_user, Channel.EMAIL, "control").body)

    def test_falls_back_to_control_family(self) -> None:
        # 'discount' has no EMAIL template; resolver falls back to the control family.
        engine = _engine([_DEFAULT])
        cart, user = _make()
        self.assertIn("awaits", engine.render(cart, user, Channel.EMAIL, "discount").body)

    def test_tie_break_prefers_registration_order(self) -> None:
        first = Template(
            "control",
            Channel.EMAIL,
            "first",
            body="First wins.",
            when=Audience((Rule("country", Operator.EQ, "US"),)),
        )
        second = Template(
            "control",
            Channel.EMAIL,
            "second",
            body="Second.",
            when=Audience((Rule("language", Operator.EQ, "en"),)),
        )
        engine = _engine([first, second, _DEFAULT])
        cart, user = _make()
        self.assertIn("First wins", engine.render(cart, user, Channel.EMAIL, "control").body)

    def test_render_is_deterministic(self) -> None:
        engine = _engine([_DEFAULT])
        cart, user = _make()
        a = engine.render(cart, user, Channel.EMAIL, "control")
        b = engine.render(cart, user, Channel.EMAIL, "control")
        self.assertEqual(a.body, b.body)

    def test_fields_are_substituted(self) -> None:
        engine = _engine([_DEFAULT])
        cart, user = _make()
        body = engine.render(cart, user, Channel.EMAIL, "control").body
        self.assertIn("Sam", body)
        self.assertNotIn("{name}", body)


if __name__ == "__main__":
    unittest.main()
