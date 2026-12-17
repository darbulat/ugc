"""Order links and consent-based handoff outside paid selection."""

import re
from datetime import datetime, timezone
from uuid import UUID, uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select, update
from starlette.requests import Request

from ugc_bot.admin.auth import admin_login_redirect
from ugc_bot.admin.offer_visitors import order_visitors
from ugc_bot.application.creator_offer_cards import (
    client_contact_links,
    client_contact_text,
)
from ugc_bot.bot.offer_links import TTL, available, link_payload
from ugc_bot.domain.creator_invites import instagram_handle
from ugc_bot.domain.enums import OrderStatus, UserStatus
from ugc_bot.domain.offer_intake import RESERVE_WINDOW
from ugc_bot.infrastructure.db.models import (
    OfferDispatchModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.offer_links import CONTACTS, VISITS
from ugc_bot.infrastructure.db.order_selection import picked_order_count
from ugc_bot.infrastructure.db.repositories.creator_invites import (
    matching_creator_profiles,
    telegram_handle,
)
from ugc_bot.infrastructure.db.work_cities import check_location

STATES = {
    "saved": "Сохранён без отправки",
    "sending": "Отправляется",
    "sent": "Передан заказчику",
    "failed": "Не доставлен",
    "unknown": "Проверьте доставку у заказчика",
}
INVALID = "Проверьте Instagram и Telegram. Укажите два ника одного человека."


async def _order(db, oid, *, lock=False):
    stmt = select(OrderModel).where(OrderModel.order_id == oid)
    order = await db.scalar(stmt.with_for_update() if lock else stmt)
    return order if await available(db, order) else None


def _direct(order):
    return order.offer_reserve_until is None and (
        order.complimentary or not order.financial_version
    )


async def panel(db, oid, bot):
    order = await _order(db, oid)
    visitors = await order_visitors(db, oid)
    if not order:
        if visitors:
            return dict(visitors=visitors, link=None, direct=False)
        return None

    def link(identity, private=False):
        name = bot.bot_username.strip().lstrip("@")
        payload = link_payload(bot.bot_token, identity, private)
        return f"https://t.me/{name}?start={payload}"

    rows = await db.execute(
        select(CONTACTS)
        .where(CONTACTS.c.order_id == oid)
        .order_by(CONTACTS.c.created_at.desc())
    )
    cutoff = datetime.now(timezone.utc) - TTL
    leads = [
        dict(
            **row._mapping,
            label="В составе · статус передачи в разделе «Креаторы»"
            if row.state == "saved" and row.consent
            else STATES[row.state],
            link=link(row.id, True)
            if row.created_at.replace(tzinfo=timezone.utc) > cutoff
            else None,
        )
        for row in rows
    ]
    sent = await db.scalar(
        select(func.count())
        .select_from(VISITS)
        .where(VISITS.c.order_id == oid, VISITS.c.state == "sent")
    )
    return dict(
        link=link(oid),
        reserve_until=order.offer_reserve_until,
        direct=_direct(order),
        leads=leads,
        sent=sent,
        visitors=visitors,
    )


async def _lead(db, oid, ig, tg):
    rows = (
        await db.execute(
            select(CONTACTS).where(
                CONTACTS.c.order_id == oid,
                or_(CONTACTS.c.instagram == ig, CONTACTS.c.telegram == tg),
            )
        )
    ).all()
    if rows:
        if len(rows) != 1 or (rows[0].instagram, rows[0].telegram) != (ig, tg):
            raise ValueError
        return rows[0].id, rows[0].state
    identity = uuid4()
    await db.execute(
        CONTACTS.insert().values(
            id=identity,
            order_id=oid,
            instagram=ig,
            telegram=tg,
            state="saved",
            created_at=datetime.now(timezone.utc),
        )
    )
    return identity, "saved"


async def _prepare(db, oid, form):
    order = await _order(db, oid, lock=True)
    if not order or not _direct(order):
        return "Ручная передача здесь недоступна."
    ig = instagram_handle(str(form.get("instagram", "")))
    tg = telegram_handle(str(form.get("telegram", "")))
    matches = await db.run_sync(matching_creator_profiles, ig, tg)
    if order.advertiser_id in matches or await db.scalar(
        select(OfferDispatchModel.order_id).where(
            OfferDispatchModel.order_id == oid,
            OfferDispatchModel.blogger_id.in_(matches),
            OfferDispatchModel.accepted.is_not(None),
        )
    ):
        return "Этот профиль уже связан с заказом. Проверьте отклики."
    main = form.get("operation") == "main"
    if main and matches:
        return "Анкета изменилась. Обновите страницу и повторите проверку."
    if matches and form.get("operation") == "send":
        try:
            await db.run_sync(check_location, order, next(iter(matches)))
        except ValueError:
            return "География креатора не подходит для заказа."
    identity, state = await _lead(db, oid, ig, tg)
    if form.get("operation") not in ("main", "send") or state not in (
        "saved",
        "failed",
    ):
        return STATES[state]
    source = form.get("source")
    if form.get("consent") != "1" or source not in (
        "instagram",
        "telegram",
        "threads",
        "other",
    ):
        return "Сохранено. Подтвердите согласие и выберите источник."
    if main and await _picked(db, oid) >= order.bloggers_needed:
        return "В основном составе нет свободных мест."
    client = await db.get(UserModel, order.advertiser_id)
    if (
        not client
        or not client.telegram_id
        or client.status != UserStatus.ACTIVE
    ):
        return "Отправка недоступна. Проверьте Telegram заказчика."
    await db.execute(
        update(CONTACTS)
        .where(CONTACTS.c.id == identity)
        .values(
            state="sending",
            consent=source,
            in_main=main,
            created_at=datetime.now(timezone.utc),
        )
    )
    locale = client.language or "ru"
    text = client_contact_text(
        order_title=order.creator_offer_card["title"],
        name="@" + ig,
        phone=None,
        locale=locale,
        barter=order.price <= 0,
    )
    links = client_contact_links(
        profile=f"https://instagram.com/{ig}", handle="@" + tg, locale=locale
    )
    return identity, client.telegram_id, text, links


async def _picked(db, oid):
    return await db.scalar(
        select(picked_order_count()).where(OrderModel.order_id == oid)
    )


async def _finish_delivery(db, oid, identity, state):
    order = await db.get(OrderModel, oid, with_for_update=True)
    main = await db.scalar(
        select(CONTACTS.c.in_main).where(CONTACTS.c.id == identity)
    )
    await db.execute(
        update(CONTACTS)
        .where(CONTACTS.c.id == identity)
        .values(state=state, in_main=main and state != "failed")
    )
    if not main or order.status not in (OrderStatus.ACTIVE, OrderStatus.CLOSED):
        return
    full = await _picked(db, oid) >= order.bloggers_needed
    if state == "sent" and full and order.status == OrderStatus.ACTIVE:
        now = datetime.now(timezone.utc)
        order.status = OrderStatus.CLOSED
        order.completed_at = order.completed_at or now
        order.offer_reserve_until = (
            order.offer_reserve_until or now + RESERVE_WINDOW
        )
    elif state == "failed" and not full and order.offer_reserve_until:
        # A concurrent response filled the last slot while Telegram was pending.
        order.status = OrderStatus.ACTIVE
        order.completed_at = order.offer_reserve_until = None


async def handoff(tm, oid, form, token):
    try:
        async with tm.transaction() as db:
            result = await _prepare(db, oid, form)
    except ValueError:
        return INVALID
    if isinstance(result, str):
        return result
    identity, address, text, links = result
    try:
        async with Bot(token=token) as bot:
            await bot.send_message(
                chat_id=address,
                text=text,
                parse_mode=None,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=label, url=url)]
                        for label, url in links
                    ]
                ),
            )
        state = "sent"
    except (TelegramForbiddenError, TelegramBadRequest):
        state = "failed"
    except Exception:
        state = "unknown"
    async with tm.transaction() as db:
        await _finish_delivery(db, oid, identity, state)
    return STATES[state]


async def add_to_roster(tm, oid, form, config):
    from ugc_bot.bot.selection_decisions import finish
    from ugc_bot.infrastructure.db.selection_decisions import manual_pick

    operator = f"admin:{config.admin.admin_username}"
    try:
        async with tm.transaction() as db:
            result = await manual_pick(db, oid, form, operator)
            if result:
                state, cid = result
                identity, _ = await _lead(
                    db,
                    oid,
                    instagram_handle(form["instagram"]),
                    telegram_handle(form["telegram"]),
                )
                await db.execute(
                    update(CONTACTS)
                    .where(CONTACTS.c.id == identity)
                    .values(
                        state="saved",
                        consent=form["source"],
                        created_at=datetime.now(timezone.utc),
                    )
                )
        if not result:
            return await handoff(
                tm, oid, dict(form, operation="main"), config.bot.bot_token
            )
    except ValueError:
        return "Проверьте согласие, ники, географию и свободное место."
    async with Bot(token=config.bot.bot_token) as bot:
        return await finish(state, tm, bot, oid, cid, operator)


def register_offer_links(app, auth, csrf, config, tm):
    bot = config.bot
    if not (
        tm
        and config.db.database_url.startswith("postgresql")
        and re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", bot.bot_username.strip())
    ):
        return

    async def load(oid):
        async with tm.transaction() as db:
            return await panel(db, oid, bot)

    app.state.offer_links = load

    @app.post("/admin/orders/{order_id}/contacts")
    async def save_offer_contact(request: Request, order_id: UUID):
        if not await auth.authenticate(request):
            return admin_login_redirect(request)
        await csrf(request)
        form = await request.form()
        if form.get("operation") == "main":
            status = await add_to_roster(tm, order_id, form, config)
        elif form.get("operation") == "save":
            status = await handoff(tm, order_id, form, bot.bot_token)
        else:
            status = "Форма изменилась. Проверьте состав и повторите действие."
        request.session["offer_link_status"] = status
        return RedirectResponse(
            str(request.url_for("admin_order_detail", order_id=order_id))
            + "#offer-links",
            303,
        )
