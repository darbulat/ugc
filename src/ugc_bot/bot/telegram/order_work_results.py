"""A single Telegram prompt for each order side."""

import asyncio
import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import timedelta
from re import fullmatch
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.order_work_results import (
    OrderWorkResults,
    result_title,
)
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.clock import SystemClock
from ugc_bot.infrastructure.db.repositories.order_work_results import (
    OrderWorkResultsRepository,
)

logger = logging.getLogger(__name__)
router = Router(name="order_work_results")
RESULTS_CALLBACK = "wr:list:0"
PAGE_SIZE = 8
LABELS = {
    "worked": "Работа состоялась",
    "working": "Ещё работаем",
    "not_agreed": "Не состоялась",
    "problem": "Нужен разбор",
    "waiting": "Итог пока не отмечен",
}
ACTIONS = {"w": "worked", "p": "working", "n": "not_agreed"}


def build_work_results(config, transactions):
    if transactions is None or not config.db.database_url.startswith(
        "postgresql"
    ):
        return None
    return OrderWorkResults(
        OrderWorkResultsRepository(),
        transactions,
        SystemClock(),
    )


def work_url(base, order_id, creator_id=None, action=None):
    url = f"{base.rstrip('/')}/miniapp/app.html?work_order={order_id.hex}"
    if creator_id is not None:
        url += f"&work_creator={creator_id.hex}"
    if action is not None:
        url += f"&work_action={action}"
    return url


def _app_button(text, base, order_id, creator_id=None, action=None):
    return InlineKeyboardButton(
        text=text,
        web_app=WebAppInfo(url=work_url(base, order_id, creator_id, action)),
    )


def _message(base, order_id, audience, row):
    title = result_title(row)
    if audience == "client":
        rows = [[_app_button("Открыть итоги заказа", base, order_id)]]
        text = (
            f"Подбор по заказу «{title}» завершён. "
            "Посмотрите и отметьте результаты по блогерам."
        )
    else:
        creator_id = row["creator_id"]
        rows = _action_rows(base, order_id, creator_id, audience)
        text = f"Как прошла работа по заказу «{title}»?"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _claim(service, job):
    order_id, recipient_id, audience = (
        job["order_id"],
        job["recipient_id"],
        job["audience"],
    )
    now = service.clock.now()
    cutoff = now - timedelta(days=7)
    repo = service.repository
    async with service.transactions.transaction() as session:
        if not await repo.lock_order(order_id, session=session):
            return None
        rows = await repo.list(recipient_id, order_id, session=session)
        if audience == "client":
            rows = [row for row in rows if row["client_id"] == recipient_id]
            if (
                not rows
                or rows[0]["order_status"] != "closed"
                or max(row["contact_at"] for row in rows) > cutoff
                or all(
                    row["client_answer"] not in (None, "working")
                    for row in rows
                )
            ):
                return None
        else:
            rows = [
                row
                for row in rows
                if row["creator_id"] == recipient_id
                and row["contact_at"] <= cutoff
                and row["url"] is None
                and row["client_answer"] in (None, "working")
                and row["creator_answer"] in (None, "working")
            ]
            if not rows:
                return None
        row = rows[0]
        chat = row[f"{audience}_chat"]
        if row[f"{audience}_status"] != "active" or not fullmatch(
            r"[1-9][0-9]*", chat or ""
        ):
            return None
        if not await repo.claim(
            order_id, recipient_id, audience, now, session=session
        ):
            return None
        return int(chat), row


async def deliver_work_result_notices(service, bot, base):
    async with service.transactions.transaction() as session:
        jobs = await service.repository.pending(
            service.clock.now(), session=session
        )
    for job in jobs:
        prepared = await _claim(service, job)
        if prepared is None:
            continue
        chat, row = prepared
        text, markup = _message(base, job["order_id"], job["audience"], row)
        try:
            message = await bot.send_message(
                chat_id=chat, text=text, parse_mode=None, reply_markup=markup
            )
        except Exception as error:
            # An ambiguous Telegram result must not produce a repeat request.
            logger.warning(
                "Work result notice unconfirmed: %s", type(error).__name__
            )
            continue
        if message.chat.id != chat or type(message.message_id) is not int:
            continue
        async with service.transactions.transaction() as session:
            await service.repository.acknowledge(
                job["order_id"],
                job["recipient_id"],
                job["audience"],
                message.message_id,
                session=session,
            )


async def run_work_results(config, container, bot):
    service = build_work_results(config, container.transaction_manager)
    if service is None:
        return
    collaboration = None
    if config.financial.core_enabled:
        from ugc_bot.application.services.collaboration_service import (
            CollaborationService,
        )

        collaboration = CollaborationService(
            container.build_repos()["collaboration_repo"], service.clock
        )
    while True:
        try:
            await deliver_work_result_notices(
                service, bot, config.webhook.webhook_base_url
            )
        except Exception as error:
            logger.warning("Work result scheduler: %s", type(error).__name__)
        if collaboration is not None:
            try:
                await _settle_results(service, collaboration)
            except Exception as error:
                logger.warning(
                    "Work result accounting batch: %s", type(error).__name__
                )
        await asyncio.sleep(30)


async def _settle_results(service, collaboration):
    async with service.transactions.transaction() as session:
        assignments = await service.repository.pending_financial_results(
            session=session
        )
    for assignment_id in assignments:
        try:
            async with service.transactions.transaction() as session:
                await collaboration.record_direct_work_result(
                    assignment_id, session=session
                )
        except Exception as error:
            logger.warning("Work result accounting: %s", type(error).__name__)


def _pair_key(order_id, creator_id):
    return (
        urlsafe_b64encode(order_id.bytes + creator_id.bytes)
        .decode()
        .rstrip("=")
    )


def _action_rows(base, order_id, creator_id, audience):
    key = _pair_key(order_id, creator_id)
    labels = dict(LABELS)
    if audience == "client":
        labels["worked"] = "Принять работу"
    return [
        [_app_button("Сдать ссылку", base, order_id, creator_id, "link")],
        *[
            [
                InlineKeyboardButton(
                    text=labels[answer], callback_data=f"wr:{action}:{key}"
                )
            ]
            for action, answer in ACTIONS.items()
        ],
    ]


async def _principal(person, user_role_service):
    if person is None:
        return None
    user = await user_role_service.get_user(
        external_id=str(person.id), messenger_type=MessengerType.TELEGRAM
    )
    if user is None:
        return None
    return AuthenticatedMessengerPrincipal(
        user.user_id, "telegram", str(person.id)
    )


def _list_keyboard(rows, page, order_id=None):
    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    buttons = []
    for row in rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        title = row["title"]
        if row["role"] == "client":
            title = f"{row['creator_name'] or 'Блогер'} · {title}"
        key = _pair_key(row["order_id"], row["creator_id"])
        buttons.append(
            [
                InlineKeyboardButton(
                    text=title[:64], callback_data=f"wr:show:{key}"
                )
            ]
        )
    navigation = []
    prefix = f"wr:order:{order_id.hex}" if order_id is not None else "wr:list"
    for label, target in (("←", page - 1), ("→", page + 1)):
        if 0 <= target < total_pages:
            navigation.append(
                InlineKeyboardButton(
                    text=label, callback_data=f"{prefix}:{target}"
                )
            )
    if navigation:
        buttons.append(navigation)
    return InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


@router.message(Command("work_results"))
async def show_work_results(
    message: Message, user_role_service, order_work_results_service=None
):
    if order_work_results_service is None or message.chat.type != "private":
        return
    principal = await _principal(message.from_user, user_role_service)
    if principal is None:
        return
    service = order_work_results_service
    try:
        async with service.transactions.transaction() as session:
            rows = await service.list(principal, None, session=session)
    except PermissionError:
        return
    await message.answer(
        "Результаты работ"
        if rows
        else "Здесь появятся работы после передачи контактов.",
        reply_markup=_list_keyboard(rows, 0),
        parse_mode=None,
    )


@router.callback_query(lambda callback: (callback.data or "").startswith("wr:"))
async def handle_work_result(
    callback: CallbackQuery,
    user_role_service,
    config,
    order_work_results_service=None,
):
    message = callback.message
    service = order_work_results_service
    if (
        not isinstance(message, Message)
        or message.chat.id != callback.from_user.id
        or service is None
    ):
        await callback.answer("Результат недоступен.")
        return
    principal = await _principal(callback.from_user, user_role_service)
    if principal is None:
        await callback.answer("Результат недоступен.")
        return
    try:
        async with service.transactions.transaction() as session:
            text, markup = await _callback_view(
                service,
                principal,
                callback.data,
                config.webhook.webhook_base_url,
                session=session,
            )
    except (PermissionError, ValueError):
        await callback.answer("Не удалось открыть или сохранить результат.")
        return
    await callback.answer()
    if message.text == text and message.reply_markup == markup:
        return
    try:
        await message.edit_text(text, reply_markup=markup, parse_mode=None)
    except TelegramBadRequest as exc:
        # Another callback may already have applied this exact edit.
        reason = exc.message.lower().removeprefix("bad request: ")
        if reason.partition(":")[0] != "message is not modified":
            raise


async def _callback_view(service, principal, data, base, *, session):
    _, action, key, *rest = data.split(":")
    if action in ("list", "order"):
        order_id = UUID(key) if action == "order" else None
        page = (
            int(rest[0])
            if order_id is not None and rest
            else int(key)
            if order_id is None
            else 0
        )
        rows = await service.list(principal, order_id, session=session)
        return (
            "Результаты работ"
            if rows
            else "Здесь появятся работы после передачи контактов.",
            _list_keyboard(rows, page, order_id),
        )
    if rest or not fullmatch(r"[a-zA-Z0-9_-]{43}", key):
        raise ValueError("invalid_work_result_pair")
    raw = urlsafe_b64decode(key + "=")
    order_id, creator_id = UUID(bytes=raw[:16]), UUID(bytes=raw[16:])
    if action in ACTIONS:
        row = await service.answer(
            principal,
            order_id,
            creator_id,
            answer=ACTIONS[action],
            session=session,
        )
    else:
        rows = await service.list(principal, order_id, session=session)
        row = next(
            (entry for entry in rows if entry["creator_id"] == creator_id), None
        )
        if row is None or action != "show":
            raise ValueError("order_work_result_not_found")
    text = f"{row['title']}\n{LABELS[row['state']]}"
    if row["role"] == "client":
        text += f"\n{row['creator_name'] or 'Блогер'}"
        if row.get("contact_at"):
            sent = row["contact_at"].astimezone(ZoneInfo("Europe/Moscow"))
            text += f"\nКонтакт передан {sent:%d.%m.%Y %H:%M:%S} мск"
    buttons = _action_rows(base, order_id, creator_id, row["role"])
    if row["role"] == "client":
        from ugc_bot.application.contact_buttons import report_button

        button = report_button(order_id, creator_id)
        buttons.append(
            [InlineKeyboardButton(text=button.label, callback_data=button.data)]
        )
    if row["url"]:
        buttons.pop(0)
    buttons.append(
        [_app_button("Причина, оценка и детали", base, order_id, creator_id)]
    )
    buttons.append(
        [
            InlineKeyboardButton(
                text="← Результаты работ", callback_data=RESULTS_CALLBACK
            )
        ]
    )
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)
