"""Check reminder buttons and receipts without contacting either messenger."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ugc_bot import creator_reminder_history as history_cli
from ugc_bot import creator_reminder_scheduler as scheduler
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


@pytest.fixture
def journals():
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
    return users, lines


def test_history_requires_both_complete_journals_and_matching_cohorts(journals):
    users, lines = journals
    history = read_history(lines)
    assert sum(len(v) == 2 for v in history.values()) == 59
    assert sum(len(v) == 1 for v in history.values()) == 2
    for invalid in (
        [],
        lines[:-1],
        lines[1:],
        lines + lines,
        [lines[0].replace("2026-12-09", "2026-12-10"), *lines[1:]],
        [lines[0].replace("accepted", "unknown"), *lines[1:]],
        [*lines[:-2], lines[-2].replace(users[58], str(uuid4())), lines[-1]],
    ):
        with pytest.raises(ValueError):
            read_history(invalid)


def fake_container(db):
    return SimpleNamespace(
        transaction_manager=SimpleNamespace(
            transaction=lambda: nullcontext(db)
        ),
        dispose=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
async def test_history_preview_and_explicit_import(
    monkeypatch, journals, capsys, apply
):
    users, lines = journals
    db = AsyncMock()
    db.scalar.return_value = 81
    container = fake_container(db)
    enroll = AsyncMock()
    monkeypatch.setattr(history_cli, "load_config", lambda: None)
    monkeypatch.setattr(history_cli, "Container", lambda _: container)
    monkeypatch.setattr(history_cli, "enroll", enroll)
    monkeypatch.setattr(history_cli.sys, "stdin", StringIO("\n".join(lines)))
    await history_cli.main(apply)
    assert json.loads(capsys.readouterr().out) == {
        "pending_before": 81,
        "applied": apply,
    }
    container.dispose.assert_awaited_once()
    if apply:
        enroll.assert_awaited_once()
        session, imported, at = enroll.await_args.args
        assert session is db and at.tzinfo is not None
        assert set(map(str, imported)) == set(users)
        assert sum(map(len, imported.values())) == 120
    else:
        enroll.assert_not_awaited()
        assert str(db.execute.await_args.args[0]) == "SET TRANSACTION READ ONLY"


@pytest.mark.asyncio
async def test_partial_history_cannot_release_drafts(monkeypatch, journals):
    _, lines = journals
    monkeypatch.setattr(history_cli.sys, "stdin", StringIO(lines[0]))
    monkeypatch.setattr(history_cli, "load_config", lambda: pytest.fail("DB"))
    with pytest.raises(SystemExit, match="Invalid reminder journals"):
        await history_cli.main(True)


@pytest.mark.asyncio
async def test_no_database_prevents_delivery_and_import(monkeypatch, journals):
    _, lines = journals
    container = SimpleNamespace(transaction_manager=None, dispose=AsyncMock())
    for module in (history_cli, scheduler):
        monkeypatch.setattr(module, "Container", lambda _: container)
    monkeypatch.setattr(history_cli, "load_config", lambda: None)
    monkeypatch.setattr(history_cli.sys, "stdin", StringIO("\n".join(lines)))
    with pytest.raises(RuntimeError, match="Database unavailable"):
        await history_cli.main(True)
    with pytest.raises(RuntimeError, match="Database unavailable"):
        await scheduler.preview(None)
    await scheduler.run_enabled(None, container, None)
    assert container.dispose.await_count == 2


def pilot_config(monkeypatch, rows):
    config = settings()
    config.max_bot = SimpleNamespace(token="test")
    monkeypatch.setenv("CREATOR_REGISTRATION_REMINDERS_ENABLED", "true")
    monkeypatch.setenv(
        "CREATOR_REGISTRATION_REMINDERS_PILOT",
        json.dumps([str(row.user_id) for row in rows]),
    )
    config.role_reminder = RoleReminderConfig(_env_file=None)
    return config


@pytest.mark.asyncio
async def test_preview_uses_pilot_only_and_cannot_send(monkeypatch):
    rows = [item(), item("max", instagram=True, second=True)]
    config = pilot_config(monkeypatch, rows)
    db = AsyncMock()
    container = fake_container(db)
    candidates, reserve = AsyncMock(return_value=rows), AsyncMock()
    monkeypatch.setattr(scheduler, "Container", lambda _: container)
    monkeypatch.setattr(scheduler.repo, "candidates", candidates)
    monkeypatch.setattr(scheduler.repo, "reserve", reserve)
    assert await scheduler.preview(config) == {
        "eligible": 2,
        "terms": 1,
        "instagram": 1,
        "max": 1,
        "second": 1,
    }
    assert str(db.execute.await_args.args[0]) == "SET TRANSACTION READ ONLY"
    assert candidates.await_args.args[2:] == (
        True,
        frozenset(r.user_id for r in rows),
    )
    reserve.assert_not_awaited()
    container.dispose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hour", "wait_hours"), [(9, 1), (10, 24), (19, 15), (20, 14)]
)
async def test_moscow_window_and_no_immediate_replay_on_failure(
    monkeypatch, hour, wait_hours
):
    config = pilot_config(monkeypatch, [])
    batch = AsyncMock(side_effect=RuntimeError("test"))
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    clock = SimpleNamespace(
        now=lambda zone: datetime(2026, 12, 16, hour, tzinfo=zone)
    )
    monkeypatch.setattr(scheduler, "datetime", clock)
    monkeypatch.setattr(scheduler, "run_once", batch)
    monkeypatch.setattr(scheduler, "asyncio", SimpleNamespace(sleep=pause))
    with pytest.raises(asyncio.CancelledError):
        await scheduler.run_enabled(config, fake_container(None), None)
    pause.assert_awaited_once_with(wait_hours * 3600)
    if 10 <= hour < 20:
        batch.assert_awaited_once()
        routes = batch.await_args.args[2].transports
        assert set(routes) == {"telegram", "max"}
        assert routes["max"].session.closed
    else:
        batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_skip_changed_stage_then_stop_at_end_of_window(monkeypatch):
    rows = [item(), item(), item()]
    config = pilot_config(monkeypatch, rows)
    hours = iter((16, 16, 16, 17))
    clock = SimpleNamespace(
        now=lambda zone: datetime(2026, 12, 16, next(hours), tzinfo=zone)
    )
    monkeypatch.setattr(scheduler, "datetime", clock)
    monkeypatch.setattr(
        scheduler, "asyncio", SimpleNamespace(sleep=AsyncMock())
    )
    monkeypatch.setattr(
        scheduler.repo, "candidates", AsyncMock(return_value=rows)
    )
    reserve, finish = AsyncMock(side_effect=[None, rows[1]]), AsyncMock()
    monkeypatch.setattr(scheduler.repo, "reserve", reserve)
    monkeypatch.setattr(scheduler.repo, "finish", finish)
    transport = SimpleNamespace(send=AsyncMock(side_effect=TimeoutError()))
    await run_once(config, fake_container(None).transaction_manager, transport)
    assert [c.args[1] for c in reserve.await_args_list] == [
        rows[0].user_id,
        rows[1].user_id,
    ]
    transport.send.assert_awaited_once()
    finish.assert_awaited_once_with(None, rows[1], "unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["ru", "en", "kk", "be", "uz"])
async def test_first_visit_opens_existing_creator_flow(locale):
    draft = replace(
        item(locale=locale), start_profile=True, title="Winter   Festival"
    )
    bot = SimpleNamespace(
        send_message=AsyncMock(
            return_value=SimpleNamespace(
                message_id=1, chat=SimpleNamespace(id=42)
            )
        )
    )
    assert await deliver(
        draft, settings(), TelegramNoticeReceipts(bot, use_web_app=False)
    ) == ("accepted", 0)
    args = bot.send_message.await_args.kwargs
    assert "Winter Festival" in args["text"] and "Instagram" in args["text"]
    assert (
        args["reply_markup"].inline_keyboard[0][0].callback_data
        == "role:creator"
    )
    last = message_for(replace(draft, second=True, channel="max"), settings())
    assert (
        _max_message_body(last)["attachments"][0]["payload"]["buttons"][0][0][
            "payload"
        ]
        == "role:creator"
    )
    assert last.text != args["text"]
