"""Compact Telegram callback. Authorization uses the actual handoff."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from re import fullmatch
from uuid import UUID

from ugc_bot.application.notice_delivery_ports import (
    ReceiptCallback,
    ReceiptCard,
)


class ContactCard(ReceiptCard):
    """Restrict the contact report button to creator introductions."""


def report_button(order_id, creator_id):
    raw = UUID(str(order_id)).bytes + UUID(str(creator_id)).bytes
    key = urlsafe_b64encode(raw).decode().rstrip("=")
    return ReceiptCallback("Не отвечает", "cc:open:" + key)


def decode_contact(data):
    if not fullmatch(r"cc:open:[a-zA-Z0-9_-]{43}", data):
        raise ValueError("invalid_contact")
    raw = urlsafe_b64decode(data[8:] + "=")
    return UUID(bytes=raw[:16]), UUID(bytes=raw[16:])
