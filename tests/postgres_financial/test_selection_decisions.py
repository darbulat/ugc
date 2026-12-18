"""Operator, owner and creator races on the real selection schema."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from tests.postgres_financial.test_manual_creator_transfers import (
    contact_profile,
    transfer_service,
)
from tests.postgres_financial.test_offer_links import campaign as _campaign
from tests.postgres_financial.test_offer_links import intake_env as _intake
from tests.postgres_financial.test_telegram_order_summary import paid_order
from ugc_bot.admin.creator_transfers import transfer_activity
from ugc_bot.admin.order_creators import load_creator_workspace
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.bot.selection_decisions import ask
from ugc_bot.infrastructure.db.models import OfferDispatchModel as Offer
from ugc_bot.infrastructure.db.models import OrderModel as Order
from ugc_bot.infrastructure.db.models import UserModel
from ugc_bot.infrastructure.db.order_selection import filled_count
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    SqlCreatorTransfers,
    delivered_count,
)
from ugc_bot.infrastructure.db.selection_decisions import (
    decide,
    histories,
    owner_choice,
)

campaign = _campaign
intake_env = _intake
pytestmark = pytest.mark.asyncio


async def proposal(c):
    await c.verify()
    await c.service.record_offer_sent(c.oid, c.uid)
    async with c.tm.transaction() as db:
        offer = await db.get(Offer, (c.oid, c.uid))
        offer.accepted = False
        offer.desired_price = Decimal("1250")
        order = await db.get(Order, c.oid)
        order.bloggers_needed = 1
        owner = await db.get(UserModel, order.advertiser_id)
        return AuthenticatedMessengerPrincipal(
            owner.user_id, "telegram", str(owner.telegram_id)
        )


async def workspace(c):
    async with c.tm.transaction() as db:
        transfers = await transfer_activity(db, c.oid)
        activity = {"refused": [dict(creator_id=c.uid, price=1250)]}
        if (await db.get(Offer, (c.oid, c.uid))).accepted:
            activity["refused"] = []
        return await load_creator_workspace(db, c.oid, activity, transfers)


async def test_owner_approval_is_private_once_and_price_survives_transfer(
    campaign, intake_env
):
    c = campaign
    owner = await proposal(c)
    async with c.tm.transaction() as db:
        (await db.get(Order, c.oid)).created_at = datetime(
            2026, 8, 1, tzinfo=timezone.utc
        )
    page = await workspace(c)
    assert page["remaining"] == 1 and page["pending_count"] == 1
    assert page["rows"][0]["ask_price"]
    bot = AsyncMock()
    assert await ask(c.tm, bot, c.oid, c.uid, "operator") == "asked"
    question = bot.send_message.await_args.kwargs
    assert "1 250 ₽" in question["text"] and "t.me/" not in question["text"]
    callback = question["reply_markup"].inline_keyboard[-1][0].callback_data
    assert len(callback) < 64
    key = UUID(callback.split(":")[-1])
    with pytest.raises(ValueError):
        await ask(c.tm, bot, c.oid, c.uid, "operator")
    bot.send_message.assert_awaited_once()
    outsider = AuthenticatedMessengerPrincipal(
        c.uid, "telegram", str(c.user.telegram_id)
    )

    async def approval(user):
        async with c.tm.transaction() as db:
            return await owner_choice(db, key, user, "approve")

    with pytest.raises(ValueError):
        await approval(outsider)
    states = await asyncio.gather(
        approval(owner), approval(owner), return_exceptions=True
    )
    assert states.count(("handoff", c.oid, c.uid)) == 1
    assert sum(isinstance(s, ValueError) for s in states) == 1
    page = await workspace(c)
    assert page["remaining"] == 0 and page["pending_count"] == 0
    assert page["rows"][0]["can_send"]
    service, transport = transfer_service(intake_env)
    assert await service.send(c.oid, c.uid, operator="client") == "sent"
    assert await service.send(c.oid, c.uid, operator="client") == "sent"
    transport.send.assert_awaited_once()
    assert (
        "Согласованная цена: 1 250 ₽" in transport.send.await_args.args[0].text
    )
    async with c.tm.transaction() as db:
        order = await db.get(Order, c.oid)
        until = order.offer_reserve_until
        assert until
        assert await delivered_count(db, c.oid) == 1
        assert (
            await decide(db, c.oid, c.uid, "reserve", "operator") == "reserve"
        )
        await db.flush()
        assert await filled_count(db, c.oid) == 0
        assert await decide(db, c.oid, c.uid, "main", "operator") == "sent"
        await db.flush()
        assert await filled_count(db, c.oid) == 1
        assert order.offer_reserve_until == until
        assert len((await histories(db, c.oid))[str(c.uid)]) == 4


async def test_unconfirmed_delivery_keeps_main_place_without_resend(
    campaign, intake_env
):
    c = campaign
    await proposal(c)
    async with c.tm.transaction() as db:
        assert (
            await decide(db, c.oid, c.uid, "approve", "operator") == "handoff"
        )
    service, transport = transfer_service(intake_env)
    transport.send.side_effect = TimeoutError()
    for _ in range(2):
        assert await service.send(c.oid, c.uid, operator="client") == "unknown"
    transport.send.assert_awaited_once()
    page = await workspace(c)
    row = page["rows"][0]
    assert row["state"] == "unknown"
    assert not row["can_reserve"] and not row["can_send"]
    with pytest.raises(ValueError):
        async with c.tm.transaction() as db:
            await decide(db, c.oid, c.uid, "reserve", "operator")
    assert (await workspace(c))["remaining"] == 0


async def test_manual_rejection_is_final_and_leaves_place_free(campaign):
    c = campaign
    await proposal(c)
    async with c.tm.transaction() as db:
        assert (
            await decide(db, c.oid, c.uid, "reject", "operator") == "rejected"
        )
    with pytest.raises(ValueError):
        async with c.tm.transaction() as db:
            await decide(db, c.oid, c.uid, "approve", "operator")
    page = await workspace(c)
    assert page["pending_count"] == 0 and page["remaining"] == 1
    assert page["rows"][0]["group"] == "declined"


async def test_full_selection_keeps_price_in_reserve_until_explicit_handoff(
    campaign, intake_env
):
    c = campaign
    await proposal(c)
    async with c.tm.transaction() as db:
        other = await db.run_sync(
            lambda s: contact_profile(s, stable_id=uuid4().hex)
        )
        db.add(
            Offer(
                order_id=c.oid, blogger_id=other, in_offer=True, accepted=True
            )
        )
        await db.flush()
        assert (
            await decide(db, c.oid, c.uid, "approve", "operator") == "reserve"
        )
        assert await delivered_count(db, c.oid) == 0
    service, transport = transfer_service(intake_env)
    assert await service.send(c.oid, c.uid, operator="operator") == "sent"
    assert (await workspace(c))["extra_count"] == 1
    assert await c.service.offer_dispatch_repo.picked_count(c.oid) == 1


async def test_paid_approval_uses_captured_position_and_normal_delivery(
    intake_env,
):
    env = intake_env
    _, oid, _, _, _ = await paid_order(
        env,
        size=10,
        interested_creators=1,
        creator_factory=contact_profile,
        deliver_contacts=False,
    )
    tm = env["container"].transaction_manager
    async with tm.transaction() as db:
        uid = await db.run_sync(
            lambda s: contact_profile(s, stable_id=uuid4().hex)
        )
        db.add(
            Offer(
                order_id=oid,
                blogger_id=uid,
                accepted=False,
                in_offer=False,
                desired_price=1500,
            )
        )
        await db.flush()
        order = await db.get(Order, oid)
        with pytest.raises(ValueError, match="transfer_candidate_required"):
            await SqlCreatorTransfers(require_approval=True)._source(
                db, order, uid, order.advertiser_id
            )
        assert await filled_count(db, oid) == 1
        assert await decide(db, oid, uid, "approve", "operator") == "queued"
        assert await filled_count(db, oid) == 2


async def test_failed_approval_question_can_retry_and_callback_only_works_once(
    campaign,
):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.types import Message

    from ugc_bot.admin.creator_transfers import _operator_choice
    from ugc_bot.bot.telegram.contact_checks import choose_price

    c = campaign
    owner = await proposal(c)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(
        method=None, message="blocked"
    )
    assert "не доставлено" in await _operator_choice(
        c.tm, bot, c.oid, c.uid, "ask", "admin"
    )
    bot.send_message.side_effect = None
    assert "согласование" in await _operator_choice(
        c.tm, bot, c.oid, c.uid, "ask", "admin"
    )
    data = (
        bot.send_message.await_args.kwargs["reply_markup"]
        .inline_keyboard[-1][-1]
        .callback_data
    )
    message = Mock(spec=Message)
    message.chat = SimpleNamespace(id=int(owner.external_id))
    message.edit_reply_markup = AsyncMock()
    cb = SimpleNamespace(
        from_user=message.chat,
        message=message,
        data=data,
        answer=AsyncMock(),
        bot=bot,
    )
    service = SimpleNamespace(transactions=c.tm, verify=AsyncMock())
    await choose_price(cb, None, None)
    with patch(
        "ugc_bot.bot.telegram.contact_checks._principal",
        AsyncMock(return_value=owner),
    ):
        await choose_price(cb, None, service)
        assert "отклонено" in cb.answer.await_args.args[0]
        await choose_price(cb, None, service)
        assert "недоступно" in cb.answer.await_args.args[0]
        message.edit_reply_markup.assert_awaited_once()
    assert (await workspace(c))["remaining"] == 1


async def test_direct_consent_and_verified_identity_required(
    campaign, intake_env
):
    from unittest.mock import patch

    from ugc_bot.admin import offer_links
    from ugc_bot.application.notice_delivery_ports import DeliveryReceipt
    from ugc_bot.bot import selection_decisions

    c = campaign
    await c.verify()
    async with c.tm.transaction() as db:
        (await db.get(Order, c.oid)).created_at = datetime(
            2026, 8, 1, tzinfo=timezone.utc
        )
        u = await db.get(UserModel, c.uid)
        u.telegram = "@" + c.form["telegram"]
    with (
        patch.object(offer_links, "Bot"),
        patch.object(
            selection_decisions.TelegramNoticeReceipts,
            "send",
            AsyncMock(return_value=DeliveryReceipt("telegram", "123:456")),
        ) as send,
    ):
        for bad in (dict(consent=""), dict(telegram="wrong_tg")):
            assert "Проверьте" in await offer_links.add_to_roster(
                c.tm, c.oid, c.form | bad, c.config
            )
        send.assert_not_awaited()
        assert "передан" in await offer_links.add_to_roster(
            c.tm, c.oid, c.form, c.config
        )
        assert "Проверьте" in await offer_links.add_to_roster(
            c.tm, c.oid, c.form, c.config
        )
        send.assert_awaited_once()
    assert await c.service.offer_dispatch_repo.picked_count(c.oid) == 1


async def test_known_creator_cannot_bypass_paused_link(campaign):
    from sqlalchemy import update

    from ugc_bot.admin.offer_links import add_to_roster
    from ugc_bot.infrastructure.db.dispatch_control import CONTROLS

    c = campaign
    await c.verify()
    async with c.tm.transaction() as db:
        (await db.get(UserModel, c.uid)).telegram = "@" + c.form["telegram"]
        await db.execute(
            update(CONTROLS)
            .where(CONTROLS.c.order_id == c.oid)
            .values(paused=True)
        )
    assert "Проверьте" in await add_to_roster(c.tm, c.oid, c.form, c.config)
    assert await c.service.offer_dispatch_repo.picked_count(c.oid) == 0


async def test_direct_handoff_is_extra_and_does_not_duplicate_a_later_pick(
    campaign,
):
    from unittest.mock import patch

    from ugc_bot.admin import offer_links
    from ugc_bot.admin.order_progress import load_order_progress
    from ugc_bot.domain.enums import InteractionStatus
    from ugc_bot.infrastructure.db.models import InteractionModel

    c = campaign
    c.form["telegram"] = "external" + uuid4().hex[:12]
    with patch.object(offer_links, "Bot"):
        assert (
            await offer_links.handoff(c.tm, c.oid, c.form, c.token)
            == offer_links.STATES["sent"]
        )
    async with c.tm.transaction() as db:
        progress = (await db.run_sync(load_order_progress, [c.oid]))[c.oid]
        assert (
            progress.picked_count == 0
            and progress.transferred_count == 1
            and progress.manual_count == 1
        )
        transfers = await transfer_activity(db, c.oid)
        assert transfers["count"] == 1
        view = await load_creator_workspace(db, c.oid, {}, transfers)
        assert view["extra_count"] == 1 and view["transfer_count"] == 1
    await c.verify()
    async with c.tm.transaction() as db:
        db.add(
            Offer(
                order_id=c.oid, blogger_id=c.uid, in_offer=True, accepted=True
            )
        )
        db.add(
            InteractionModel(
                interaction_id=uuid4(),
                order_id=c.oid,
                advertiser_id=c.client,
                blogger_id=c.uid,
                status=InteractionStatus.OK,
            )
        )
        await db.flush()
        progress = (await db.run_sync(load_order_progress, [c.oid]))[c.oid]
        assert progress.picked_count == 1 and progress.transferred_count == 1
        assert (await transfer_activity(db, c.oid))["count"] == 1


async def test_manual_approval_after_uncertain_delivery_keeps_auditable_retry(
    campaign,
):
    from unittest.mock import patch

    from ugc_bot.admin.creator_transfers import _operator_choice
    from ugc_bot.bot.selection_decisions import CreatorTransferService

    c = campaign
    await proposal(c)
    bot = AsyncMock()
    bot.send_message.side_effect = TimeoutError
    assert "Проверьте" in await _operator_choice(
        c.tm, bot, c.oid, c.uid, "ask", "admin"
    )
    pending = await workspace(c)
    assert not pending["rows"][0]["ask_price"]
    with patch.object(
        CreatorTransferService, "send", side_effect=ValueError("unavailable")
    ):
        assert "Состав сохранён" in await _operator_choice(
            c.tm, bot, c.oid, c.uid, "approve", "admin"
        )
    approved = await workspace(c)
    assert approved["picked_count"] == 1 and approved["rows"][0]["can_send"]
    assert approved["transfer_count"] == 0
