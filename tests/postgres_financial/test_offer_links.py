"""Private PostgreSQL schema, stub Telegram provider, real offer receipts."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramForbiddenError
from fastapi import FastAPI
from sqlalchemy import select, update

from tests.helpers.factories import (
    create_test_blogger_profile,
    create_test_user,
)
from tests.postgres_financial.test_order_intake import command, service
from tests.postgres_financial.test_order_intake import intake_env as _intake_env
from ugc_bot.admin import offer_links as admin
from ugc_bot.admin.app import _activate_order
from ugc_bot.application.messenger.dto import IncomingUser
from ugc_bot.application.services.offer_response_service import (
    OfferResponseService,
)
from ugc_bot.bot import offer_links as links
from ugc_bot.domain.enums import MessengerType, OrderStatus, UserStatus
from ugc_bot.domain.offer_intake import RESERVE_WINDOW, reserve_notice
from ugc_bot.infrastructure.db.dispatch_control import CLAIMS, CONTROLS
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    OfferDispatchModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.offer_links import VISITS

intake_env = _intake_env
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def campaign(intake_env):
    env = intake_env
    container = env["container"]
    tm = container.transaction_manager
    oid = (await service(env).create(command(env))).order_id
    async with tm.transaction() as db:
        order = await db.get(OrderModel, oid)
        order.creator_offer_card = {
            "title": "Зимний фестиваль",
            "task": "Сними ролик про фестиваль",
            "deadline": "Неделя",
            "usage": "Соцсети",
            "contact": "@festival_demo",
            "barter": "Два билета",
        }
    with patch(
        "ugc_bot.admin.app._get_admin_container", return_value=container
    ):
        await _activate_order(oid, geography_update=(None, None))
    async with tm.transaction() as db:
        await env["repos"]["dispatch_control"].prepare_audience(
            oid, [], 1, session=db
        )
        await db.execute(
            update(OrderModel).where(OrderModel.order_id == oid).values(price=0)
        )
    cfg = env["config"]
    cfg.bot.bot_username = "example_bot"
    roles = container.build_bot_services()["user_role_service"]
    dispatch = container.build_offer_dispatch_service()
    user = await create_test_user(
        dispatch.user_repo, external_id=str(uuid4().int % 10**12 + 1)
    )
    handle = "demo" + uuid4().hex[:12]

    async def verify():
        await create_test_blogger_profile(
            dispatch.blogger_repo,
            user.user_id,
            instagram_url="https://instagram.com/" + handle,
        )
        async with tm.transaction() as db:
            profile = await db.get(BloggerProfileModel, user.user_id)
            profile.instagram_user_id = uuid4().hex

    async def view():
        async with tm.transaction() as db:
            return await admin.panel(db, oid, cfg.bot)

    form = dict(
        instagram="@" + handle,
        telegram="demo_tg",
        operation="send",
        consent="1",
        source="threads",
    )
    return SimpleNamespace(
        oid=oid,
        uid=user.user_id,
        user=user,
        tm=tm,
        config=cfg,
        bot=cfg.bot,
        token=cfg.bot.bot_token,
        service=dispatch,
        roles=roles,
        form=form,
        send=AsyncMock(),
        view=view,
        verify=verify,
        client=env["user"].user_id,
        args=(dispatch, AsyncMock(), oid, user.user_id),
    )


async def test_personal_and_public_share_one_receipt(campaign):
    c = campaign
    with patch.object(admin, "Bot") as bot:
        assert (
            await admin.handoff(
                c.tm, c.oid, {**c.form, "operation": "save"}, c.token
            )
            == admin.STATES["saved"]
        )
        bot.assert_not_called()
    data = await c.view()
    assert data["direct"] and data["sent"] == 0
    personal = data["leads"][0]["link"].split("=")[1]
    public = data["link"].split("=")[1]
    assert len(personal) <= 64 and len(public) <= 64
    assert links.decode(c.token, public) == (c.oid, False)
    assert links.decode("wrong", public) is None
    incoming = SimpleNamespace(
        chat_id=c.user.telegram_id,
        user=IncomingUser(c.user.telegram_id, MessengerType.TELEGRAM),
    )
    args = (incoming, c.roles, c.service, c.send, c.token)
    for payload in ("bad", links.link_payload(c.token, uuid4(), True)):
        assert not await links.open_link(payload, *args)
        assert c.send.send_text.await_args.kwargs["text"] == links.CLOSED
    assert await links.open_link(personal, *args)
    assert await links.open_link(personal, *args)
    [visitor] = (await c.view())["visitors"]
    assert visitor["user_id"] == c.uid
    assert visitor["stage"] == "Анкета не заполнена"
    assert visitor["url"] == "tg://user?id=" + c.user.telegram_id
    c.send.send_offer_card.assert_not_awaited()
    await c.verify()
    assert (await c.view())["visitors"][0]["stage"] == "Проверка условий"
    c.send.send_offer_card.return_value = "321"
    await asyncio.gather(
        links.resume_ready(c.service, c.send),
        links.resume_ready(c.service, c.send),
    )
    c.send.send_offer_card.assert_awaited_once()
    [after] = (await c.view())["visitors"]
    assert after["opened_at"] == visitor["opened_at"]
    assert after["stage"] == "Карточка отправлена"
    assert "Два билета" in c.send.send_offer_card.await_args.args[1].text
    assert not await links.open_link(public, *args)
    assert c.send.send_text.await_args.kwargs["text"] == links.ALREADY
    assert (await c.view())["sent"] == 1
    async with c.tm.transaction() as db:
        assert not await db.scalar(
            select(CLAIMS).where(CLAIMS.c.order_id == c.oid)
        )
        receipt = await db.scalar(
            select(OfferDispatchModel).where(
                OfferDispatchModel.order_id == c.oid
            )
        )
        assert receipt.accepted is None
        receipt.accepted = True
    assert "уже связан" in await admin.handoff(c.tm, c.oid, c.form, c.token)


@pytest.mark.parametrize("entry", ["before", "after", "reopen_personal"])
async def test_same_link_across_last_place_and_verification(campaign, entry):
    c = campaign
    await admin.handoff(c.tm, c.oid, c.form | {"operation": "save"}, c.token)
    data = await c.view()
    link = data["link"]
    personal = data["leads"][0]["link"].split("=")[1]
    incoming = SimpleNamespace(
        chat_id=c.user.telegram_id,
        user=IncomingUser(c.user.telegram_id, MessengerType.TELEGRAM),
    )
    args = (link.split("=")[1], incoming, c.roles, c.service, c.send, c.token)
    if entry != "after":
        assert await links.open_link(*args)
        assert c.send.send_text.await_args.kwargs["text"] == links.WAIT
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).bloggers_needed = 1
    main = await create_test_user(
        c.service.user_repo, external_id=str(uuid4().int % 10**12 + 1)
    )
    await c.service.record_offer_sent(c.oid, main.user_id)
    responses = OfferResponseService(
        c.service.order_repo,
        c.service.offer_dispatch_repo,
        transaction_manager=c.tm,
    )
    last = await responses.respond_and_finalize(c.oid, main.user_id)
    assert last.accepted and last.order_closed
    data = await c.view()
    assert data["link"] == link and not data["direct"]
    assert data["reserve_until"] == last.completed_at + RESERVE_WINDOW
    assert "недоступна" in await admin.handoff(c.tm, c.oid, c.form, c.token)
    if entry != "before":
        c.send.send_text.reset_mock()
        payload = personal if entry == "reopen_personal" else args[0]
        assert await links.open_link(payload, *args[1:])
        notice = reserve_notice(data["reserve_until"], "ru")
        c.send.send_text.assert_awaited_once_with(
            chat_id=incoming.chat_id, text=f"{notice}\n\n{links.WAIT}"
        )
    c.send.send_offer_card.assert_not_awaited()
    await c.verify()
    c.send.send_offer_card.return_value = "321"
    await links.resume_ready(c.service, c.send)
    assert not await links.open_link(*args)
    c.send.send_offer_card.assert_awaited_once()
    card = c.send.send_offer_card.await_args.args[1]
    assert "Основной состав набран" in card.text
    assert card.keyboard.rows[0][0].text == "Встать в резерв"
    result = await responses.respond_and_finalize(c.oid, c.uid)
    assert not result.accepted and not result.delivery_queued
    assert result.response.accepted and not result.response.in_offer
    after = await c.view()
    assert after["reserve_until"] == data["reserve_until"]
    assert after["visitors"][0]["stage"] == "В резерве"


async def test_reserve_keeps_filters_and_blocks_inflight_and_expired(campaign):
    c = campaign
    await c.verify()
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        order.offer_reserve_until = datetime.now(timezone.utc) + RESERVE_WINDOW
        order.min_followers = 999999
        await db.execute(
            update(CONTROLS)
            .where(CONTROLS.c.order_id == c.oid)
            .values(audience_ready=False)
        )
    assert await links.deliver(*c.args) == links.FILTERED
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).min_followers = None
        await db.execute(
            CLAIMS.insert().values(
                order_id=c.oid, blogger_id=c.uid, run=1, rejected=False
            )
        )
    assert await links.deliver(*c.args) == links.PENDING
    async with c.tm.transaction() as db:
        await db.execute(
            update(CLAIMS).where(CLAIMS.c.order_id == c.oid).values(run=0)
        )
    c.args[1].send_offer_card.return_value = "123"
    assert await links.deliver(*c.args) is None
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).offer_reserve_until = datetime.now(
            timezone.utc
        )
    assert await links.deliver(*c.args) == links.CLOSED
    assert (await c.view())["link"] is None
    c.args[1].send_offer_card.assert_awaited_once()


@pytest.mark.parametrize(
    "reason", ["paused", "stopped", "expired", "no_window"]
)
async def test_closed_order_cannot_resume_after_intake_stops(campaign, reason):
    c = campaign
    assert await links.deliver(*c.args) == links.WAIT
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        order.status = OrderStatus.CLOSED
        order.dispatch_stopped = reason == "stopped"
        if reason != "no_window":
            order.offer_reserve_until = datetime.now(timezone.utc) + (
                timedelta(0) if reason == "expired" else RESERVE_WINDOW
            )
        if reason == "paused":
            await db.execute(
                update(CONTROLS)
                .where(CONTROLS.c.order_id == c.oid)
                .values(paused=True)
            )
    await c.verify()
    await links.resume_ready(c.service, c.send)
    c.send.send_offer_card.assert_not_awaited()
    assert (await c.view())["link"] is None
    assert await links.deliver(*c.args) == links.CLOSED


async def test_manual_handoff_is_idempotent_and_consent_gated(campaign):
    c = campaign

    async def submit(**overrides):
        return await admin.handoff(
            c.tm, c.oid, {**c.form, **overrides}, c.token
        )

    with patch.object(admin, "Bot") as bot:
        transport = bot.return_value.__aenter__.return_value
        assert "Подтвердите" in await submit(consent="")
        assert await submit(telegram="invalid!") == admin.INVALID
        assert await submit(telegram="different") == admin.INVALID
        bot.assert_not_called()
        await asyncio.gather(submit(), submit())
        transport.send_message.assert_awaited_once()
        data = transport.send_message.await_args.kwargs
        assert "бартера" in data["text"] and "Оплачивайте" not in data["text"]
        assert len(data["reply_markup"].inline_keyboard) == 2
        assert (await c.view())["leads"][0]["state"] == "sent"
        repo = c.service.offer_dispatch_repo
        assert (
            await repo.manual_contact_state(c.oid, c.form["instagram"])
            == "sent"
        )
        assert await repo.manual_contact_state(c.oid, "bad!") is None
        transport.send_message.side_effect = TelegramForbiddenError(
            method=None, message="blocked"
        )
        other = dict(instagram="demo_other", telegram="demo_other_tg")
        assert await submit(**other) == admin.STATES["failed"]
        transport.send_message.side_effect = TimeoutError
        assert await submit(**other) == admin.STATES["unknown"]
        assert await submit(**other) == admin.STATES["unknown"]
        assert transport.send_message.await_count == 3
    async with c.tm.transaction() as db:
        (await db.get(UserModel, c.client)).status = UserStatus.BOT_BLOCKED
    assert "недоступна" in await submit(instagram="more", telegram="more_demo")
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).dispatch_stopped = True
    assert await c.view() is None
    assert "недоступна" in await submit()


async def test_visit_filters_and_delivery_states(campaign):
    c = campaign
    assert await links.deliver(*c.args, resume=True) is None
    assert await links.deliver(*c.args, uuid4()) == links.CLOSED
    assert (
        await links.deliver(c.service, c.send, c.oid, c.client) == links.CLOSED
    )
    assert (
        await links.deliver(c.service, c.send, c.oid, uuid4()) == links.CLOSED
    )
    await admin.handoff(
        c.tm,
        c.oid,
        {**c.form, "operation": "save", "instagram": "other_profile"},
        c.token,
    )
    lead = (await c.view())["leads"][0]
    assert await links.deliver(*c.args, lead["id"]) == links.WAIT
    await c.verify()
    await links.resume_ready(c.service, c.send)
    assert c.send.send_text.await_args.kwargs["text"] == links.MISMATCH
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).min_followers = 999999
    assert await links.deliver(*c.args) == links.FILTERED
    assert (await c.view())["visitors"][0]["stage"] == "Не подходит по фильтрам"
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).min_followers = None
        await db.execute(
            CLAIMS.insert().values(
                order_id=c.oid, blogger_id=c.uid, run=1, rejected=False
            )
        )
    assert await links.deliver(*c.args) == links.PENDING
    async with c.tm.transaction() as db:
        await db.execute(
            update(CLAIMS)
            .where(CLAIMS.c.order_id == c.oid)
            .values(rejected=True)
        )
    with patch(
        "ugc_bot.kafka_consumer._send_public_offer", side_effect=[False, None]
    ) as send:
        assert "ещё раз" in await links.deliver(*c.args)
        assert await links.deliver(*c.args) is None
        assert await links.deliver(*c.args) == links.PENDING
        assert send.await_count == 2


async def test_panel_and_new_signup(campaign):
    c = campaign
    app = FastAPI()
    auth = AsyncMock()
    csrf = AsyncMock()
    admin.register_offer_links(app, auth, csrf, c.config, c.tm)
    data = await app.state.offer_links(c.oid)
    route = next(r for r in app.routes if r.name == "save_offer_contact")
    request = AsyncMock()
    request.url_for = lambda *a, **k: "/admin/order"
    request.session = {}
    request.form.return_value = {**c.form, "operation": "save"}
    result = await route.endpoint(request, c.oid)
    assert (
        result.status_code == 303
        and request.session["offer_link_status"] == admin.STATES["saved"]
    )
    csrf.assert_awaited_once()
    ident = str(uuid4().int % 10**12 + 1)
    incoming = SimpleNamespace(
        chat_id=ident, user=IncomingUser(ident, MessengerType.TELEGRAM)
    )
    args = (
        data["link"].split("=")[1],
        incoming,
        c.roles,
        c.service,
        c.send,
        c.token,
    )
    assert await links.open_link(*args)
    user = await c.roles.get_user(ident, MessengerType.TELEGRAM)
    assert user.registration_source == "telegram:offer"
    await c.roles.update_status(user.user_id, UserStatus.BOT_BLOCKED)
    assert await links.open_link(*args)
    reopened = await c.roles.get_user(ident, MessengerType.TELEGRAM)
    assert reopened.registration_source == "telegram:offer"
    async with c.tm.transaction() as db:
        assert (
            await db.scalar(
                select(VISITS.c.user_id).where(VISITS.c.order_id == c.oid)
            )
            == user.user_id
        )
        (await db.get(OrderModel, c.oid)).creator_offer_card = {
            "title": "Incomplete"
        }
    history = await c.view()
    assert history["link"] is None and not history["direct"]
    assert history["visitors"][0]["stage"] == "Анкета не заполнена"


async def test_registration_worker_stops_and_recovers(campaign):
    c = campaign
    signal = asyncio.Event()

    async def fail(*args):
        signal.set()
        raise TimeoutError

    owner = SimpleNamespace(build_offer_dispatch_service=lambda: c.service)
    real_sleep = asyncio.sleep
    with (
        patch.object(links, "resume_ready", fail),
        patch.object(links.asyncio, "sleep", lambda delay: real_sleep(0)),
    ):
        async with links.resume_scope(c.config, {"container": owner}, c.send):
            await asyncio.wait_for(signal.wait(), timeout=1)
    await c.service.record_offer_sent(c.oid, c.uid)
    assert (await c.view())["visitors"] == []
    assert await links.deliver(*c.args) == links.ALREADY
    assert (await c.view())["sent"] == 0
    assert (await c.view())["visitors"][0]["stage"] == "Карточка отправлена"


async def test_visit_registration_and_outcomes(campaign):
    c = campaign

    async def stage():
        [visitor] = (await c.view())["visitors"]
        return visitor["stage"]

    assert await links.deliver(*c.args) == links.WAIT
    await c.verify()
    async with c.tm.transaction() as db:
        (await db.get(UserModel, c.uid)).telegram = "@demo_alias"
        (await db.get(BloggerProfileModel, c.uid)).confirmed = False
    [visitor] = (await c.view())["visitors"]
    assert visitor["stage"] == "Не подтвердил Instagram"
    assert visitor["url"] == "https://t.me/demo_alias"
    assert visitor["instagram"][1] == c.form["instagram"].strip("@")
    async with c.tm.transaction() as db:
        await db.execute(
            update(VISITS)
            .where(VISITS.c.order_id == c.oid)
            .values(opened_at=datetime.now(timezone.utc) - timedelta(days=31))
        )
    assert await stage() == "Срок ожидания истёк"
    await c.service.record_offer_sent(c.oid, c.uid)
    await c.service.record_response_started(c.oid, c.uid)
    assert await stage() == "Не подтвердил отклик"
    for accepted, in_offer, price, expected in [
        (False, False, None, "Пропустил"),
        (False, False, 1000, "Предложил цену"),
        (True, False, None, "В резерве"),
        (True, True, None, "Откликнулся"),
    ]:
        async with c.tm.transaction() as db:
            await db.execute(
                update(OfferDispatchModel)
                .where(OfferDispatchModel.order_id == c.oid)
                .values(
                    accepted=accepted, in_offer=in_offer, desired_price=price
                )
            )
        assert await stage() == expected
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).dispatch_stopped = True
        (await db.get(UserModel, c.uid)).status = UserStatus.BLOCKED
    history = await c.view()
    assert history["link"] is None and history["visitors"][0]["url"] is None
    async with c.tm.transaction() as db:
        (await db.get(UserModel, c.uid)).status = UserStatus.DELETED
    assert await c.view() is None


async def test_extra_city_matches_once_for_link_dispatch_and_manual(campaign):
    from geoalchemy2.elements import WKTElement

    from ugc_bot.infrastructure.db.work_cities import check_location

    c = campaign
    await c.verify()
    repo = c.service.blogger_repo
    cities = [
        dict(city="Москва", region="Москва", country="Россия", lat=1.0, lon=1.0)
    ]
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        order.geography = "Москва, Московская область"
        order.location_geometry = WKTElement(
            "MULTIPOLYGON(((0 0,0 3,3 3,3 0,0 0)))", srid=4326
        )
        profile = await db.get(BloggerProfileModel, c.uid)
        profile.city = "Тула"
        profile.location_geometry = WKTElement("MULTIPOINT((5 5))", srid=4326)
    assert await links.deliver(*c.args) == links.FILTERED
    before = await c.service.count_eligible_bloggers(c.oid)
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await db.run_sync(check_location, order, c.uid)
        await repo.replace_work_cities(c.uid, cities, session=db)
        await db.run_sync(check_location, order, c.uid)
    assert await c.service.count_eligible_bloggers(c.oid) == before + 1
    assert await repo.work_cities(c.uid, session=None) == cities
    c.args[1].send_offer_card.return_value = "123"
    assert await links.deliver(*c.args) is None
    assert await links.deliver(*c.args) == links.ALREADY
    async with c.tm.transaction() as db:
        await repo.replace_work_cities(c.uid, [], session=db)
        assert (await db.get(BloggerProfileModel, c.uid)).city == "Тула"
        assert await repo.work_cities(c.uid, session=db) == []
    c.args[1].send_offer_card.assert_awaited_once()


async def test_home_and_work_cities_survive_profile_edits(campaign):
    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.domain.enums import AudienceGender, BloggerGender, WorkFormat
    from ugc_bot.miniapp.api import _include_work_cities

    c = campaign
    registration = BloggerRegistrationService(
        c.service.user_repo, c.service.blogger_repo, transaction_manager=c.tm
    )
    cities = [
        dict(
            city="Москва",
            region="Москва",
            country="Россия",
            lat=55.75,
            lon=37.62,
        )
    ]
    await registration.save_blogger_before_agreement(
        c.uid,
        instagram_url="https://instagram.com/" + c.form["instagram"][1:],
        city="Химки",
        topics={"selected": ["fitness"]},
        audience_gender=AudienceGender.ALL,
        audience_age_min=18,
        audience_age_max=45,
        audience_geo="Россия",
        price=1000,
        barter=True,
        work_format=WorkFormat.UGC_ONLY,
        blogger_gender=BloggerGender.MALE,
        location_geometry="MULTIPOINT((37.45 55.89))",
        work_cities=cities,
    )
    result = await registration.update_blogger_profile(c.uid, price=2000)
    assert (
        result.profile.city == "Химки"
        and result.profile.audience_geo == "Россия"
    )
    data = {}
    await _include_work_cities(data, registration, c.uid)
    assert data["work_cities"] == cities
    await registration.update_blogger_profile(c.uid, work_cities=[])
    assert await registration.work_cities(c.uid) == []


async def test_manual_geo_rejection_does_not_send_or_create_lead(campaign):
    from ugc_bot.infrastructure.db.work_cities import check_location

    c = campaign
    await c.verify()
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        order.geography = "Тула"
        order.location_geometry = None
        (await db.get(BloggerProfileModel, c.uid)).city = "Москва"
    with patch.object(admin, "Bot") as bot:
        assert "География" in await admin.handoff(c.tm, c.oid, c.form, c.token)
        bot.assert_not_called()
    assert not (await c.view())["leads"]
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        order.created_at = datetime(2026, 11, 30, 20, 59, tzinfo=timezone.utc)
        # Active orders use the same filter regardless of creation date.
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await db.run_sync(check_location, order, c.uid)
        # A missing polygon is not proof of an exact-city order.
        (await db.get(BloggerProfileModel, c.uid)).city = "Тула"
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await db.run_sync(check_location, order, c.uid)


async def test_unavailable_geo_or_pending_audience_never_sends_offer(campaign):
    from ugc_bot.application.errors import OrderGeographyUnavailableError

    c = campaign
    await c.verify()
    with patch.object(
        type(c.service),
        "_get_initial_data_for_order",
        side_effect=OrderGeographyUnavailableError("missing"),
    ):
        assert await links.deliver(*c.args) == links.CLOSED
    async with c.tm.transaction() as db:
        await db.execute(
            update(CONTROLS)
            .where(CONTROLS.c.order_id == c.oid)
            .values(audience_ready=False)
        )
    assert await links.deliver(*c.args) == links.WAIT
    c.args[1].send_offer_card.assert_not_awaited()


async def test_registration_reminder_before_and_after_profile(campaign):
    from ugc_bot.infrastructure.db.repositories import (
        creator_reminders as reminders,
    )

    c = campaign
    at = datetime.now(timezone.utc)
    ready = at + timedelta(days=1)
    async with c.tm.transaction() as db:
        assert await reminders.reserve(db, c.uid, ready, False) is None
        await db.execute(
            VISITS.insert().values(
                order_id=c.oid, user_id=c.uid, opened_at=at, state="waiting"
            )
        )
        assert (
            await reminders.reserve(
                db, c.uid, ready - timedelta(seconds=1), False
            )
            is None
        )
        rows = await reminders.candidates(db, ready, False, frozenset({c.uid}))
        assert [r.user_id for r in rows] == [c.uid]
        await db.execute(
            CONTROLS.update()
            .where(CONTROLS.c.order_id == c.oid)
            .values(paused=True)
        )
        assert await reminders.reserve(db, c.uid, ready, False) is None
        await db.execute(
            CONTROLS.update()
            .where(CONTROLS.c.order_id == c.oid)
            .values(paused=False)
        )

    async def claim():
        async with c.tm.transaction() as db:
            return await reminders.reserve(db, c.uid, ready, False)

    results = await asyncio.gather(claim(), claim())
    assert results.count(None) == 1
    first = next(r for r in results if r)
    assert first.start_profile and first.title == "Зимний фестиваль"
    async with c.tm.transaction() as db:
        await reminders.finish(db, first, "accepted")
    await c.verify()
    async with c.tm.transaction() as db:
        profile = await db.get(BloggerProfileModel, c.uid)
        profile.confirmed = False
        profile.agreement_confirmed_at = ready
        await db.flush()
        assert (
            await reminders.reserve(db, c.uid, at + timedelta(days=4), False)
            is None
        )
        second = await reminders.reserve(
            db, c.uid, at + timedelta(days=5), False
        )
        assert second.instagram and not second.start_profile and second.second
        await reminders.finish(db, second, "accepted")
        assert (
            await reminders.reserve(db, c.uid, at + timedelta(days=7), False)
            is None
        )


async def test_invite_deadlines_and_manual_contact_exclusion(campaign):
    from ugc_bot.infrastructure.db.creator_reminders import REMINDERS
    from ugc_bot.infrastructure.db.repositories import (
        creator_reminders as reminders,
    )

    c = campaign
    at = datetime.now(timezone.utc)

    async def due(db, when):
        return await reminders.candidates(db, when, False, frozenset({c.uid}))

    async with c.tm.transaction() as db:
        await db.execute(
            VISITS.insert().values(
                order_id=c.oid, user_id=c.uid, opened_at=at, state="waiting"
            )
        )
        order = await db.get(OrderModel, c.oid)
        order.status = OrderStatus.CLOSED
        order.offer_reserve_until = at + RESERVE_WINDOW
        await db.flush()
        assert len(await due(db, at + timedelta(days=1))) == 1
        assert not await due(db, at + RESERVE_WINDOW)
        order.status = OrderStatus.ACTIVE
        order.offer_reserve_until = None
        await db.flush()
        await db.execute(
            REMINDERS.insert().values(
                user_id=c.uid, started_at=at, first_state="manual", first_at=at
            )
        )
        assert not await due(db, at + timedelta(days=2))
    await c.verify()
    async with c.tm.transaction() as db:
        profile = await db.get(BloggerProfileModel, c.uid)
        profile.confirmed = False
        await db.flush()
        assert not await due(db, at + timedelta(days=6))


async def test_manual_main_without_profile_reserves_one_place(campaign):
    from ugc_bot.admin.creator_transfers import transfer_activity
    from ugc_bot.admin.order_creators import load_creator_workspace

    c = campaign
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).bloggers_needed = 2
    repo = c.service.offer_dispatch_repo

    async def submit(**changes):
        return await admin.add_to_roster(
            c.tm, c.oid, c.form | changes, c.config
        )

    with patch.object(admin, "Bot") as bot:
        send = bot.return_value.__aenter__.return_value.send_message
        assert "Проверьте" in await submit(consent="")
        assert "Проверьте" in await submit(source="")
        send.assert_not_awaited()
        await asyncio.gather(submit(), submit())
        send.assert_awaited_once()
        data = await c.view()
        assert len(data["leads"]) == 1
        lead = data["leads"][0]
        assert lead["in_main"] and lead["consent"] == "threads"
        assert lead["link"].split("=")[1] == links.link_payload(
            c.token, lead["id"], True
        )
        assert await repo.count_accepted_by_order(c.oid) == 1
        async with c.tm.transaction() as db:
            transfers = await transfer_activity(db, c.oid)
            workspace = await load_creator_workspace(db, c.oid, {}, transfers)
            assert workspace["picked_count"] == workspace["remaining"] == 1
            assert workspace["extra_count"] == 0
            assert workspace["rows"][0]["in_offer"]
        await c.verify()
        assert await repo.exists_responded(c.oid, c.uid)
        assert (
            await links.deliver(c.service, c.send, c.oid, c.uid, lead["id"])
            == links.IN_ROSTER
        )
        c.send.send_offer_card.assert_not_awaited()
        assert "Проверьте" in await submit()
        send.assert_awaited_once()
    user = await create_test_user(
        c.service.user_repo, external_id=str(uuid4().int % 10**12 + 1)
    )
    await c.service.record_offer_sent(c.oid, user.user_id)
    responses = OfferResponseService(
        c.service.order_repo, repo, transaction_manager=c.tm
    )
    assert (
        await responses.respond_and_finalize(c.oid, user.user_id)
    ).order_closed
    assert (await c.view())["reserve_until"]


async def test_manual_last_slot_retry_and_reserve(campaign):
    c = campaign
    async with c.tm.transaction() as db:
        (await db.get(OrderModel, c.oid)).bloggers_needed = 1

    async def submit(**changes):
        return await admin.add_to_roster(
            c.tm, c.oid, c.form | changes, c.config
        )

    with patch.object(admin, "Bot") as bot:
        send = bot.return_value.__aenter__.return_value.send_message
        send.side_effect = TelegramForbiddenError(
            method=None, message="blocked"
        )
        assert await submit() == admin.STATES["failed"]
        assert await c.service.offer_dispatch_repo.picked_count(c.oid) == 0
        send.side_effect = None
        await asyncio.gather(
            submit(), submit(instagram="demo_other", telegram="other_creator")
        )
        assert send.await_count == 2
        assert await c.service.offer_dispatch_repo.picked_count(c.oid) == 1
        data = await c.view()
        assert not data["direct"] and data["reserve_until"]
        assert any(
            row["link"] and row["state"] == "sent" for row in data["leads"]
        )
