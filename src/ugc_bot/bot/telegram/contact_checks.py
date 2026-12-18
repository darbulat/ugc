"""Private Telegram callbacks and restart-safe contact follow-ups."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import or_, select, update

from ugc_bot.application.contact_buttons import decode_contact
from ugc_bot.application.services.contact_checks import (
    answer,
    contact,
    enqueue,
    expire_silent_checks,
    report,
)
from ugc_bot.application.services.order_work_results import result_title
from ugc_bot.bot.telegram.contact_delivery import send_alerts, send_attempt
from ugc_bot.bot.telegram.order_work_results import (
    _principal,
    build_work_results,
)
from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS
from ugc_bot.infrastructure.db.models import OrderModel, UserModel
from ugc_bot.infrastructure.db.repositories.invite_handoff import (
    public_telegram,
)

router = Router(name="contact_checks")
logger = logging.getLogger(__name__)


@router.callback_query(
    lambda query: (query.data or "").startswith("pricepick:")
)
async def choose_price(
    callback: CallbackQuery, user_role_service, order_work_results_service=None
):
    from ugc_bot.bot.selection_decisions import finish
    from ugc_bot.infrastructure.db.selection_decisions import owner_choice

    service = order_work_results_service
    if (
        not service
        or not isinstance(callback.message, Message)
        or callback.message.chat.id != callback.from_user.id
    ):
        await callback.answer("Откройте личный чат с ботом.")
        return
    try:
        _, choice, key = (callback.data or "").split(":")
        principal = await _principal(callback.from_user, user_role_service)
        if principal is None:
            raise PermissionError
        async with service.transactions.transaction() as db:
            await service.verify(principal, session=db)
            state, oid, cid = await owner_choice(
                db, UUID(key), principal, choice
            )
    except (ValueError, PermissionError):
        await callback.answer(
            "Предложение уже обработано или недоступно.", show_alert=True
        )
        return
    message = await finish(
        state, service.transactions, callback.bot, oid, cid, "client"
    )
    await callback.answer(message, show_alert=True)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        logger.info("Price decision saved, keyboard unavailable")


@router.callback_query(lambda query: (query.data or "").startswith("cc:"))
async def handle_contact(
    callback: CallbackQuery, user_role_service, order_work_results_service=None
):
    service = order_work_results_service
    if (
        not service
        or not isinstance(callback.message, Message)
        or callback.message.chat.id != callback.from_user.id
    ):
        await callback.answer("Откройте личный чат с ботом.")
        return
    principal = await _principal(callback.from_user, user_role_service)
    data = callback.data or ""
    try:
        if not principal:
            raise PermissionError
        if data.startswith("cc:open:"):
            result = await report(
                service, *decode_contact(data), principal=principal
            )
        else:
            _, kind, choice, key = data.split(":")
            result = await answer(service, principal, UUID(key), kind, choice)
    except (ValueError, PermissionError):
        result = "Эта отметка недоступна."
    await callback.answer(result, show_alert=True)


def notice(kind, case_id, title, name):
    buttons = []
    if kind == "warn":
        text = (
            f"Заказ «{title}». Заказчик не может с вами связаться. "
            "Пожалуйста, ответьте ему в течение 24 часов."
        )
        buttons = [
            ("Я уже ответил", "replied"),
            ("Не могу выполнить заказ", "refused"),
        ]
    elif kind == "refused":
        text = (
            f"Заказ «{title}». Блогер {name} сообщил, "
            "что не может выполнить заказ."
        )
    else:
        intro = (
            "Блогер сообщил, что ответил."
            if kind == "early"
            else "Прошло 24 часа."
        )
        text = f"Заказ «{title}». {intro} Блогер {name} вышел на связь?"
        if kind == "final":
            text += " Через 72 часа без ответа закроем проверку без санкций."
        buttons = [("Да", "yes"), ("Нет", "no")]
    markup = (
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=label,
                        callback_data=f"cc:{kind}:{action}:{case_id.hex}",
                    )
                ]
                for label, action in buttons
            ]
        )
        if buttons
        else None
    )
    return text, markup


async def claim(service):
    async with service.transactions.transaction() as db:
        now = service.clock.now()
        job = (
            (
                await db.execute(
                    select(JOBS)
                    .join(CASES, CASES.c.id == JOBS.c.case_id)
                    .where(
                        JOBS.c.sent_at.is_(None),
                        JOBS.c.due_at <= now,
                        or_(
                            JOBS.c.claimed_at.is_(None), JOBS.c.retry_at <= now
                        ),
                    )
                    .order_by(JOBS.c.due_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .first()
        )
        if job is None:
            return None
        case_id, kind = job["case_id"], job["kind"]
        row = (
            (await db.execute(select(CASES).where(CASES.c.id == case_id)))
            .mappings()
            .one()
        )
        target = update(JOBS).where(
            JOBS.c.case_id == case_id, JOBS.c.kind == kind
        )
        errors = job["errors"] or ""
        if job["sending"]:
            errors += "DeliveryTimeout "
        await db.execute(
            target.values(
                claimed_at=job["claimed_at"] or now,
                retry_at=None,
                sending=False,
                errors=errors or None,
            )
        )
        if (
            (row["outcome"] and kind != "refused")
            or (kind == "warn" and row["creator_answer"])
            or (kind == "early" and row["early_no_at"])
        ):
            return ()
        handoff = await contact(db, row["order_id"], row["creator_id"])
        if not handoff or handoff.client_id != row["client_id"]:
            return ()
        if kind == "warn":
            await enqueue(db, case_id, "final", now + timedelta(hours=24))
        if (
            kind == "early"
            and await db.scalar(
                select(JOBS.c.due_at).where(
                    JOBS.c.case_id == case_id, JOBS.c.kind == "final"
                )
            )
            <= now
        ):
            return ()
        if job["attempts"] >= 3 or (
            job["claimed_at"] and now >= job["claimed_at"] + timedelta(days=1)
        ):
            await db.execute(target.values(alert_at=now))
            return ()
        creator = await db.get(UserModel, row["creator_id"])
        user = (
            creator
            if kind == "warn"
            else await db.get(UserModel, row["client_id"])
        )
        is_max = user and user.messenger_type == "max"
        address = (
            (user.max_id if is_max else user.telegram_id) if user else None
        )
        if (
            not creator
            or not user
            or user.status not in {"active", "pause"}
            or not (address or "").isascii()
            or not address.isdigit()
            or not 1 <= len(address) <= 19
        ):
            await db.execute(
                target.values(
                    errors=errors + "RecipientUnavailable", alert_at=now
                )
            )
            return ()
        order = await db.get(OrderModel, row["order_id"])
        title = result_title(
            dict(
                creator_offer_card=order.creator_offer_card,
                offer_text=order.offer_text,
            )
        )
        sent = handoff.contact_at.astimezone(ZoneInfo("Europe/Moscow"))
        name = creator.username[:80].strip()
        handle = public_telegram(creator.telegram)
        if handle and handle.lower() not in name.lower().split():
            name = f"{name} {handle}".strip()
        name = f"{name} (контакт от {sent:%d.%m %H:%M:%S} мск)"
        attempt = job["attempts"] + 1
        # A committed lease recovers a crash without invalidating old buttons.
        await db.execute(
            target.values(
                attempts=attempt,
                sending=True,
                retry_at=now + timedelta(minutes=5),
            )
        )
        return (
            case_id,
            kind,
            attempt,
            ("max", address) if is_max else int(address),
            *notice(kind, case_id, title, name),
        )


async def deliver(service, bot, duty_id=None, admin_url=""):
    async with service.transactions.transaction() as db:
        await expire_silent_checks(db, service.clock.now())
    for _ in range(30):
        prepared = await claim(service)
        if prepared is None:
            break
        if prepared:
            await send_attempt(service, bot, *prepared)
    if duty_id:
        await send_alerts(service, bot, duty_id, admin_url)


async def contact_loop(config, container, bot):
    service = build_work_results(config, container.transaction_manager)
    if service is None:
        return
    service.config = config
    while True:
        try:
            await deliver(
                service,
                bot,
                config.order.order_review_duty_admin_id,
                config.admin.admin_base_url,
            )
        except Exception as exc:
            logger.warning("Contact check scheduler: %s", type(exc).__name__)
        await asyncio.sleep(30)
