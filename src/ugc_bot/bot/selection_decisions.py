"""One explicit owner question. No public links or automatic reminders."""

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ugc_bot.application.services.creator_transfer_service import (
    CreatorTransferService,
)
from ugc_bot.infrastructure.clock import SystemClock
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    SqlCreatorTransfers,
)
from ugc_bot.infrastructure.db.selection_decisions import (
    request_failed,
    request_price,
)
from ugc_bot.infrastructure.messenger.notice_receipts import (
    TelegramNoticeReceipts,
)

RESULTS = {
    "sent": "Контакт передан.",
    "rejected": "Предложение отклонено.",
    "reserve": "Креатор в резерве.",
    "queued": "Креатор в подборе. Передача запланирована.",
    "asked": "Цена отправлена на согласование.",
    "failed": "Сообщение не доставлено.",
    "unknown": "Проверьте доставку в Telegram.",
    "sending": "Отправка уже идёт.",
}


async def ask(tm, bot, oid, cid, operator):
    async with tm.transaction() as db:
        eid, chat, title, handle, price, currency = await request_price(
            db, oid, cid, operator
        )
    amount = (
        f"{price:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")
    )
    unit = "₽" if currency == "RUB" else currency
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Профиль в Instagram",
                    url=f"https://instagram.com/{handle}/",
                )
            ],
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"pricepick:{action}:{eid.hex}"
                )
                for action, label in (
                    ("approve", "Согласовать"),
                    ("reject", "Отклонить"),
                )
            ],
        ]
    )
    try:
        await bot.send_message(
            chat_id=chat,
            text=(
                f"«{title}»\n@{handle} предлагает {amount} {unit}.\n\n"
                "Согласовать стоимость работы? Если есть место, "
                "автор войдёт в подбор, иначе останется в резерве. "
                "Деньги не списываются."
            ),
            parse_mode=None,
            reply_markup=keyboard,
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        async with tm.transaction() as db:
            await request_failed(db, eid)
        return "failed"
    except Exception:
        return "unknown"
    return "asked"


async def finish(state, tm, bot, oid, cid, operator):
    if state == "handoff":
        service = CreatorTransferService(
            SqlCreatorTransfers(require_approval=True),
            tm,
            TelegramNoticeReceipts(bot),
            SystemClock(),
        )
        try:
            state = await service.send(oid, cid, operator=operator)
        except ValueError:
            return "Состав сохранён. Проверьте передачу контакта в админке."
    return RESULTS[state]
