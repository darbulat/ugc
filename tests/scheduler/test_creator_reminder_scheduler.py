"""Check reminder buttons and receipts without contacting either messenger."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ugc_bot.application.notice_delivery_ports import (
    DeliveryFailure,
    DeliveryReceipt,
    ReceiptCard,
)
from ugc_bot.config import RoleReminderConfig
from ugc_bot.creator_reminder_history import read_history
from ugc_bot.creator_reminder_scheduler import deliver, message_for, run_once
from ugc_bot.infrastructure.db.repositories.creator_reminders import Reservation
from ugc_bot.infrastructure.messenger.notice_receipts import (
    TelegramNoticeReceipts,
    _max_message_body,
)


def settings(chat=""):
    return SimpleNamespace(
        market=SimpleNamespace(support_contact="@example", support_chat_id=chat)
    )


def item(channel="telegram", locale="ru", instagram=False, second=False):
    return Reservation(
        uuid4(), channel, "42", locale, instagram, second, datetime.now(UTC)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["ru", "en", "kk", "be", "uz"])
@pytest.mark.parametrize(
    ("instagram", "callback"),
    [(False, "blogger:resume"), (True, "profile:confirm_ig")],
)
async def test_real_keyboards_for_both_channels(locale, instagram, callback):
    bot = SimpleNamespace(
        send_message=AsyncMock(
            return_value=SimpleNamespace(
                message_id=1, chat=SimpleNamespace(id=42)
            )
        )
    )
    transport = TelegramNoticeReceipts(bot, use_web_app=False)
    draft = item("telegram", locale, instagram)
    assert await deliver(draft, settings(), transport) == ("accepted", 0)
    args = bot.send_message.await_args.kwargs
    [primary], [support] = args["reply_markup"].inline_keyboard
    assert primary.callback_data == callback
    assert support.url == "https://t.me/example" and not support.web_app
    assert primary.text.strip() and support.text.strip()
    for chat, action in (("", "support"), ("123", "support:chat")):
        message = message_for(
            replace(draft, channel="max", second=True), settings(chat)
        )
        body = _max_message_body(message)
        assert args["text"] != body["text"]
        rows = body["attachments"][0]["payload"]["buttons"]
        assert [row[0]["payload"] for row in rows] == [callback, action]
        assert all(row[0]["type"] == "callback" for row in rows)
        with pytest.raises(DeliveryFailure, match="receipt_callback_invalid"):
            _max_message_body(
                replace(
                    message, card=ReceiptCard(callbacks=message.card.callbacks)
                )
            )


@pytest.mark.asyncio
async def test_disabled_default_does_not_open_database(monkeypatch):
    monkeypatch.delenv("CREATOR_REGISTRATION_REMINDERS_ENABLED", raising=False)
    config = SimpleNamespace(role_reminder=RoleReminderConfig(_env_file=None))
    await run_once(config, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (DeliveryFailure("timeout", uncertain=True), ("unknown", 0)),
        (
            DeliveryFailure("limited", uncertain=False, retry_after_seconds=9),
            ("rejected", 9),
        ),
        (DeliveryReceipt("max", "42"), ("unknown", 0)),
        (DeliveryReceipt("telegram", ""), ("unknown", 0)),
        (TimeoutError(), ("unknown", 0)),
    ],
)
async def test_never_retry_on_failure_or_ambiguous_receipt(result, outcome):
    send = AsyncMock(side_effect=[result])
    assert (
        await deliver(item(), settings(), SimpleNamespace(send=send)) == outcome
    )
    send.assert_awaited_once()


def test_history_requires_both_complete_journals_and_matching_cohorts():
    users = [str(uuid4()) for _ in range(61)]
    lines = []
    for day, size in (("09", 61), ("15", 59)):
        at = f"2026-12-{day}T08:00:00+00:00"
        lines.extend(
            json.dumps(
                dict(event="result", at=at, recipient=uid, result="accepted")
            )
            for uid in users[:size]
        )
        lines.append(json.dumps(dict(event="send_finished", at=at)))
    history = read_history(lines)
    assert sum(len(v) == 2 for v in history.values()) == 59
    assert sum(len(v) == 1 for v in history.values()) == 2
    for invalid in (
        [],
        lines[:-1],
        lines[1:],
        lines + lines,
        [*lines[:-2], lines[-2].replace(users[58], str(uuid4())), lines[-1]],
    ):
        with pytest.raises(ValueError):
            read_history(invalid)
