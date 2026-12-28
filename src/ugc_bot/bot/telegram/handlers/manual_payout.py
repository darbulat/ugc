"""Private operator replies only. A receipt never initiates a transfer."""

import hashlib
import re
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from aiohttp import ClientError

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services import manual_payout
from ugc_bot.domain.enums import MessengerType
from ugc_bot.payout_delivery import payout_button, rub

router = Router()
_MSK = ZoneInfo("Europe/Moscow")
_HINT = (
    "Ответьте на это сообщение чеком (фото или PDF до 5 МБ). "
    "В подписи укажите сумму в рублях, номер операции и время по Москве, "
    "например «1250,50 ABC123 14:25:30». За другой день добавьте в конце "
    "дату ДД.ММ.ГГГГ."
)
_STOP = "Проверьте статус и права доступа. Не повторяйте перевод."


async def _principal(roles, sender, service):
    if (
        not service
        or not service.config.core_enabled
        or not service.config.payouts_enabled
    ):
        raise ValueError
    user = await roles.get_user(str(sender), MessengerType.TELEGRAM)
    if (
        not user
        or not user.admin
        or user.status != "active"
        or user.telegram_id != str(sender)
    ):
        raise ValueError
    return AuthenticatedMessengerPrincipal(
        user.user_id, "telegram", str(sender)
    )


def _instructions(view, details, resumed):
    if view["state"] == "blocked":
        return _STOP
    if not details:
        return (
            f"НДФЛ · {view['request_id']}\nНачислено "
            f"{rub(view['amount_minor'])}. "
            "Ответьте суммой НДФЛ по расчёту бухгалтера "
            "в целых рублях, включая 0."
        )
    if details.get("rub_method") == "СБП":
        route = f"СБП · {details['sbp_phone']} · {details['sbp_bank']}"
    else:
        route = f"Счёт · {details['bank_account']}"
        route += f" · БИК {details.get('ru_bank_bik', '—')}"
    warning = (
        "Уже в работе. Проверьте выписку, не переводите повторно.\n"
        if resumed
        else ""
    )
    return (
        f"Перевод · {view['execution_id']}\n{warning}"
        f"Заявка №{view['request_id'][-8:]}\n"
        f"{details['recipient_name']} · {details['legal_status']}\n{route}\n"
        f"Счёт списания · {view['bank_account']}\n"
        f"НДФЛ · {rub(view['ndfl_minor'])}\n"
        f"К переводу вручную · {rub(view['net_minor'])}\n\n{_HINT}"
    )


async def _prepare(bot, actor, ref, tax, service, transactions):
    # An operator who has not started the bot must not claim the transfer.
    await bot.send_chat_action(int(actor.external_id), "typing")
    async with transactions.transaction() as db:
        data = await manual_payout.prepare(service, actor, ref, tax, session=db)
        text = _instructions(*data)
    await bot.send_message(
        int(actor.external_id),
        text,
        parse_mode=None,
        protect_content=True,
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("payrub:"))
async def payout_action(
    callback: CallbackQuery,
    bot: Bot,
    config,
    user_role_service,
    payout_service,
    transaction_manager,
):
    message = callback.message
    try:
        if (
            not callback.data
            or not isinstance(message, Message)
            or not message.from_user
            or message.from_user.id != bot.id
            or message.forward_origin
        ):
            raise ValueError
        if not message.reply_markup or not any(
            b.callback_data == callback.data
            for row in message.reply_markup.inline_keyboard
            for b in row
        ):
            raise ValueError
        _, action, key = callback.data.split(":")
        actor = await _principal(
            user_role_service, callback.from_user.id, payout_service
        )
        if action == "take":
            target = config.referral.referral_support_chat_id.strip()
            if not target or target not in {
                str(message.chat.id),
                "@" + (message.chat.username or ""),
            }:
                raise ValueError
            try:
                await _prepare(
                    bot,
                    actor,
                    UUID(key),
                    None,
                    payout_service,
                    transaction_manager,
                )
            except (TelegramAPIError, ClientError, TimeoutError):
                await callback.answer(
                    "Откройте личный чат с ботом и запросите реквизиты снова.",
                    show_alert=True,
                )
                return
            await callback.answer("Проверьте личные сообщения бота.")
            return
        if (
            action != "paid"
            or message.chat.type != "private"
            or message.chat.id != callback.from_user.id
        ):
            raise ValueError
        async with transaction_manager.transaction() as db:
            result = await manual_payout.confirm(
                payout_service, actor, UUID(key), session=db
            )
        text = (
            "Выплачено"
            if result["state"] == "paid"
            else "Нужна сверка. Не повторяйте перевод."
        )
    except ValueError:
        await callback.answer(_STOP, show_alert=True)
        return
    await callback.answer(text, show_alert=True)
    await message.edit_text(f"{text} · заявка №{result['request_id'][-8:]}")


def _caption(text, sent):
    match = re.fullmatch(
        r"([0-9]{1,16}(?:[.,][0-9]{1,2})?)\s+"
        r"([A-Za-zА-Яа-яЁё0-9./:_-]{1,128})\s+"
        r"([0-9]{2}:[0-9]{2}(?::[0-9]{2})?)"
        r"(?:\s+([0-9]{2}\.[0-9]{2}\.[0-9]{4}))?",
        text.strip(),
    )
    if not match:
        raise ValueError
    amount, reference, clock, day = match.groups()
    day = day or sent.astimezone(_MSK).strftime("%d.%m.%Y")
    fmt = "%d.%m.%Y %H:%M" + (":%S" if clock.count(":") == 2 else "")
    settled = datetime.strptime(day + " " + clock, fmt).replace(tzinfo=_MSK)
    if settled > sent:
        raise ValueError
    return int(Decimal(amount.replace(",", ".")) * 100), reference, settled


async def _digest(message, bot):
    file = message.photo[-1] if message.photo else message.document
    limit = 5 * 1024 * 1024
    if not file or not file.file_size or file.file_size > limit:
        raise ValueError
    with BytesIO() as data:
        await bot.download(file, destination=data, timeout=15)
        raw = data.getvalue()
    if len(raw) != file.file_size or not raw.startswith(
        (b"%PDF-", b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")
    ):
        raise ValueError
    return hashlib.sha256(raw).hexdigest()


@router.message(
    F.chat.type == "private",
    F.reply_to_message.text.regexp(r"^(НДФЛ|Перевод) · [0-9a-f-]{36}\n"),
)
async def payout_reply(
    message: Message,
    bot: Bot,
    user_role_service,
    payout_service,
    transaction_manager,
):
    prompt = message.reply_to_message
    if (
        not prompt
        or not prompt.text
        or not prompt.from_user
        or prompt.from_user.id != bot.id
        or prompt.forward_origin
        or not message.from_user
        or message.from_user.id != message.chat.id
    ):
        return
    try:
        actor = await _principal(
            user_role_service, message.from_user.id, payout_service
        )
        kind, key = prompt.text.splitlines()[0].split(" · ")
        if kind == "НДФЛ":
            if not re.fullmatch(r"[0-9]{1,16}", message.text or ""):
                raise ValueError("payout_ndfl_invalid")
            await _prepare(
                bot,
                actor,
                UUID(key),
                int(message.text or "") * 100,
                payout_service,
                transaction_manager,
            )
            return
        try:
            amount, reference, settled = _caption(
                message.caption or "", message.date
            )
            digest = await _digest(message, bot)
        except (ValueError, TelegramAPIError, ClientError, TimeoutError):
            await message.answer(
                "Проверьте файл и подпись. "
                + _HINT.replace("это сообщение", "сообщение с реквизитами")
            )
            return
        async with transaction_manager.transaction() as db:
            receipt, view = await manual_payout.attach(
                payout_service,
                actor,
                UUID(key),
                message_id=message.message_id,
                digest=digest,
                amount=amount,
                reference=reference,
                settled=settled,
                session=db,
            )
        await message.reply(
            f"Заявка №{view['request_id'][-8:]} · {rub(amount)} "
            f"· {view['masked_label']}\n"
            f"Операция {reference} от {settled:%d.%m.%Y %H:%M:%S} МСК.\n"
            "Подтвердите, только если банк провёл платёж и вы сверили "
            "счёт списания, получателя и сумму с реквизитами заявки.",
            reply_markup=payout_button("Выплачено", "paid", receipt),
            protect_content=True,
            parse_mode=None,
        )
    except (TelegramAPIError, ClientError, TimeoutError):
        await message.answer(_STOP)
    except ValueError as exc:
        await message.answer(
            {
                "payout_ndfl_invalid": "НДФЛ укажите в целых рублях.",
                "payout_bank_amount_or_currency_mismatch": (
                    "Проверьте сумму перевода по чеку."
                ),
                "payout_bank_settlement_proof_incomplete": (
                    "Уточните дату и время до секунд по Москве."
                ),
                "payout_receipt_reused": "Чек уже учтён.",
            }.get(str(exc), _STOP)
        )
