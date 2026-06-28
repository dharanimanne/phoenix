"""Notification channel seam (Strategy). Real adapters (SendGrid/Twilio/FCM) drop in here.

The sends are mocked. `send()` takes the job's `idempotency_key`; the mock remembers
successful keys so retries model the deduplication contract expected from a real adapter.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Protocol

from cart_recovery.core.models import Channel, ContactInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RenderedMessage:
    channel: Channel
    body: str
    subject: Optional[str] = None      # email only
    template_version: Optional[str] = None  # provenance: which template produced this copy


@dataclass(frozen=True)
class SendResult:
    ok: bool
    provider_message_id: Optional[str] = None
    error: Optional[str] = None


class PermanentDeliveryError(Exception):
    """A non-retryable send failure (e.g. invalid address, hard bounce, unsubscribed at
    the provider). The dispatcher dead-letters these immediately instead of backing off —
    retrying a permanent error only wastes attempts. Any other exception is treated as
    transient and retried with backoff."""


class NotificationChannel(Protocol):
    @property
    def channel(self) -> Channel: ...

    def send(
        self,
        contact: ContactInfo,
        message: RenderedMessage,
        idempotency_key: str,
    ) -> SendResult: ...


class _MockChannel:
    """Shared behaviour for the mock adapters."""

    _channel: Channel

    def __init__(self) -> None:
        self._sent: dict[str, SendResult] = {}

    @property
    def channel(self) -> Channel:
        return self._channel

    def _destination(self, contact: ContactInfo) -> Optional[str]:
        return contact.handle_for(self._channel)

    def send(
        self, contact: ContactInfo, message: RenderedMessage, idempotency_key: str
    ) -> SendResult:
        prior = self._sent.get(idempotency_key)
        if prior is not None:
            return prior
        destination = self._destination(contact)
        if destination is None:
            # Should never happen — the scheduler/dispatcher only route to reachable
            # channels — but we fail closed rather than pretend to send.
            return SendResult(ok=False, error="no_handle_for_channel")
        # The mock "send" — an INFO-level operational record. Visibility is the
        # application's choice (logging config), not a constructor flag.
        subject = f" | subject: {message.subject}" if message.subject else ""
        logger.info(
            "[WOULD SEND · %-5s] -> %s%s\n      %s",
            self._channel.value,
            destination,
            subject,
            message.body.replace(chr(10), chr(10) + "      "),
        )
        # The "publish" succeeds. provider_message_id echoes the idempotency key to
        # model provider-side dedupe.
        result = SendResult(ok=True, provider_message_id=f"mock:{idempotency_key}")
        self._sent[idempotency_key] = result
        return result


class EmailChannel(_MockChannel):
    _channel = Channel.EMAIL


class SmsChannel(_MockChannel):
    _channel = Channel.SMS


class PushChannel(_MockChannel):
    _channel = Channel.PUSH


def default_channels() -> dict[Channel, NotificationChannel]:
    return {
        Channel.EMAIL: EmailChannel(),
        Channel.SMS: SmsChannel(),
        Channel.PUSH: PushChannel(),
    }
