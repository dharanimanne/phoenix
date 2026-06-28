"""The mock provider models idempotency instead of merely echoing the key."""
from __future__ import annotations

import unittest

from cart_recovery.core.models import Channel, ContactInfo
from cart_recovery.infrastructure.channels import EmailChannel, RenderedMessage


class ChannelIdempotencyTests(unittest.TestCase):
    def test_duplicate_key_is_logged_only_once(self) -> None:
        channel = EmailChannel()
        contact = ContactInfo(email="user@example.com")
        message = RenderedMessage(Channel.EMAIL, "Cart reminder")

        with self.assertLogs(
            "cart_recovery.infrastructure.channels", level="INFO"
        ) as captured:
            first = channel.send(contact, message, "cart:1:0")
            second = channel.send(contact, message, "cart:1:0")

        sends = [line for line in captured.output if "WOULD SEND" in line]
        self.assertEqual(len(sends), 1)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
