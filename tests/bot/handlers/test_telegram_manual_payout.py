"""Use aiogram's actual filters and buttons, with a memory-only transport."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Message

from ugc_bot.bot.telegram.handlers import manual_payout as handler
from ugc_bot.payout_delivery import payout_button

NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "0.001 abc 14:25",
        "20 abc 15:01",
        "30 € 11:00",
        "1e9 ABC 11:00",
        "30 ref 25:14",
        "30 ref 14:05 31.02.2026",
    ],
)
def test_bad_proof(bad):
    with pytest.raises(ValueError):
        handler._caption(bad, NOW)


@pytest.mark.asyncio
async def test_bot_receipt_requires_private_reply_and_separate_confirmation(
    monkeypatch,
):
    ref, execution, receipt = uuid4(), uuid4(), uuid4()
    operator = dict(id=42, first_name="Operator", is_bot=False)
    me = dict(id=123, first_name="UMC", is_bot=True)
    file = b"%PDF-1.4 synthetic"

    class Offline(Bot):
        async def __call__(self, method, **kwargs):
            sent.append(method)
            return True

        async def download(self, file_id, destination, **kwargs):
            destination.write(file)

    @asynccontextmanager
    async def tx():
        yield object()

    sent = []
    bot = Offline("123:synthetic")
    service = SimpleNamespace(
        config=SimpleNamespace(
            core_enabled=True,
            payouts_enabled=True,
            manual_bank_account_id="main",
        )
    )
    user = SimpleNamespace(
        user_id=uuid4(), admin=True, telegram_id="42", status="active"
    )
    deps = dict(
        bot=bot,
        user_role_service=SimpleNamespace(
            get_user=AsyncMock(return_value=user)
        ),
        payout_service=service,
        transaction_manager=SimpleNamespace(transaction=tx),
        config=SimpleNamespace(
            referral=SimpleNamespace(referral_support_chat_id="-1001")
        ),
    )
    view = dict(
        state="executing",
        request_id=str(ref),
        execution_id=str(execution),
        bank_account="main",
        net_minor=125050,
        ndfl_minor=0,
        masked_label="СБП ••••1234",
    )
    details = dict(
        rub_method="СБП",
        recipient_name="Test",
        sbp_phone="+70000001234",
        sbp_bank="Test",
        legal_status="ИП",
    )
    prepare = AsyncMock(return_value=(view, details, False))
    attach = AsyncMock(return_value=(receipt, view))
    confirm = AsyncMock(return_value=view | {"state": "paid"})
    for name, mock in dict(
        prepare=prepare, attach=attach, confirm=confirm
    ).items():
        monkeypatch.setattr(handler.manual_payout, name, mock)

    def message(chat=42, author=me, **kw):
        return Message.model_validate(
            dict(
                message_id=7,
                date=NOW,
                chat=dict(
                    id=chat, type="private" if chat == 42 else "supergroup"
                ),
                from_user=author,
                **kw,
            ),
            context={"bot": bot},
        )

    async def click(msg):
        cb = CallbackQuery(
            id="1",
            from_user=operator,
            chat_instance="test",
            message=msg,
            data=msg.reply_markup.inline_keyboard[0][0].callback_data,
        ).as_(bot)
        await handler.router.propagate_event("callback_query", cb, **deps)

    take = payout_button("Взять в работу", "take", ref)
    await click(message(-1002, reply_markup=take))
    prepare.assert_not_awaited()
    user.admin = False
    await click(message(-1001, reply_markup=take))
    prepare.assert_not_awaited()
    user.admin = True
    await click(message(-1001, reply_markup=take))
    prepare.assert_awaited_once()
    prompt = sent[-2]
    assert prompt.chat_id == 42 and prompt.protect_content
    assert details["sbp_phone"] in prompt.text
    assert "Счёт списания · main" in prompt.text
    original = message(text=prompt.text)
    evidence = dict(
        reply_to_message=original,
        document=dict(
            file_id="file", file_unique_id="unique", file_size=len(file)
        ),
        caption="1250,50 R123 14:25:30",
    )
    await handler.router.propagate_event(
        "message", message(-1001, operator, **evidence), **deps
    )
    await handler.router.propagate_event(
        "message", message(42, operator, reply_to_message=original), **deps
    )
    attach.assert_not_awaited()
    await handler.router.propagate_event(
        "message", message(42, operator, **evidence), **deps
    )
    attach.assert_awaited_once()
    assert attach.await_args.kwargs["amount"] == 125050
    assert attach.await_args.kwargs["reference"] == "R123"
    assert attach.await_args.args[2] == execution
    button = sent[-1].reply_markup
    assert button.inline_keyboard[0][0].text == "Выплачено"
    await click(message(-1001, reply_markup=button))
    confirm.assert_not_awaited()
    await click(message(reply_markup=button))
    confirm.assert_awaited_once()
    assert confirm.await_args.args[2] == receipt
    assert sent[-1].text.startswith("Выплачено")
