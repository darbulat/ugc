"""Supplemental handoffs without new paid positions or movements."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.postgres_financial.test_creator_social import seed_profile
from tests.postgres_financial.test_order_intake import intake_env
from tests.postgres_financial.test_telegram_order_summary import paid_order
from ugc_bot.admin.creator_transfers import transfer_activity
from ugc_bot.admin.dashboard_service import (
    AdminDashboardService,
    DelayThresholds,
    PeriodWindow,
)
from ugc_bot.admin.order_progress import OrderProgress, load_order_progress
from ugc_bot.admin.order_worklist import worklist_row_details
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.notice_delivery_ports import (
    DeliveryFailure,
    DeliveryReceipt,
)
from ugc_bot.application.ports import InstagramProfileInfo
from ugc_bot.application.services.creator_transfer_service import (
    CreatorTransferService,
)
from ugc_bot.application.services.instagram_profile_maintenance import (
    InstagramProfileMaintenance,
)
from ugc_bot.domain.enums import OrderStatus, RaterRole
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    FinancialMovementModel,
    InteractionModel,
    OfferDispatchModel,
    OrderItemModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.repositories.client_order_views import (
    SqlAlchemyClientOrderViewRepository,
)
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    SqlCreatorTransfers,
    delivered_count,
    delivery_history,
)
from ugc_bot.infrastructure.db.repositories.instagram_maintenance import (
    SqlAlchemyInstagramMaintenanceRepository,
)
from ugc_bot.infrastructure.db.selection_delivery_models import ACCEPTED

__all__ = ["intake_env"]


def contact_profile(db, **kwargs):
    cid = seed_profile(db, **kwargs)
    db.execute(
        update(BloggerProfileModel)
        .where(BloggerProfileModel.user_id == cid)
        .values(instagram_url=f"https://instagram.com/u{cid.hex[:28]}/")
    )
    return cid


async def setup(env, *, size=10, reserve=1, closed=False):
    summary, oid, interests, principal, _ = await paid_order(
        env,
        size=size,
        interested_creators=size + reserve,
        creator_factory=contact_profile,
    )
    candidates = [row.creator_id for row in interests if not row.accepted]
    with Session(env["pg"]) as db, db.begin():
        if closed:
            db.execute(
                update(OrderModel)
                .where(OrderModel.order_id == oid)
                .values(status=OrderStatus.CLOSED)
            )
        baseline = db.scalar(
            select(func.count()).select_from(FinancialMovementModel)
        )
    service, transport = transfer_service(env)
    return service, transport, oid, candidates, summary, principal, baseline


def transfer_service(env):
    receipts = iter(range(1, 100))
    transport = SimpleNamespace(
        send=AsyncMock(
            side_effect=lambda m: DeliveryReceipt(
                "telegram", f"{m.address}:extra-{next(receipts)}"
            )
        )
    )
    service = CreatorTransferService(
        SqlCreatorTransfers(),
        env["container"].transaction_manager,
        transport,
        env["clock"],
    )
    return service, transport


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "versioned"),
    [(OrderStatus.ACTIVE, False), (OrderStatus.CLOSED, True)],
)
async def test_complimentary_reserve_only_with_full_roster(
    intake_env, status, versioned
):
    from ugc_bot.application.creator_order_view import accessible_creator_orders
    from ugc_bot.infrastructure.db.repositories.interactions import (
        SqlAlchemyOfferDispatchRepository,
    )

    env = intake_env
    service, transport = transfer_service(env)
    oid, client = uuid4(), env["user"].user_id
    with Session(env["pg"]) as db, db.begin():
        db.add(
            OrderModel(
                order_id=oid,
                advertiser_id=client,
                status=status,
                complimentary=True,
                financial_version=env["policy"] if versioned else None,
                product_link="https://example.test/",
                offer_text="Ресторан",
                price=0,
                bloggers_needed=1,
                offer_reserve_until=env["clock"].now() - timedelta(days=1),
            )
        )
        db.flush()
        main, first, second, refused, returned = [
            contact_profile(db, stable_id=uuid4().hex) for _ in range(5)
        ]
        for cid in (main, first, second, refused, returned):
            db.add(
                OfferDispatchModel(
                    order_id=oid,
                    blogger_id=cid,
                    accepted=cid != refused,
                    in_offer=cid == main,
                    desired_price=500 if cid == refused else None,
                )
            )
        db.add(
            InteractionModel(
                order_id=oid,
                blogger_id=main,
                advertiser_id=client,
                status="pending",
            )
        )
        db.add(
            InteractionModel(
                order_id=oid,
                blogger_id=returned,
                advertiser_id=client,
                status="no_deal",
            )
        )
        baseline = db.scalar(
            select(func.count()).select_from(FinancialMovementModel)
        )

    dashboard = AdminDashboardService(
        env["container"].session_factory,
        "Europe/Moscow",
        DelayThresholds(7, 24, 48, 30),
    )
    before = await dashboard.get_order_workspace_activity(oid, can_send=True)
    rows = before["workspace"]["rows"]
    assert {r["creator_id"] for r in rows if r["can_send"]} == {
        str(first),
        str(second),
    }
    assert before["workspace"]["transfer_count"] == 1
    assert before["workspace"]["picked_count"] == 1
    dispatches = SqlAlchemyOfferDispatchRepository(
        env["container"].session_factory
    )

    async def visible(cid):
        rows = await dispatches.list_responses_by_blogger(cid)
        return oid in await accessible_creator_orders(
            dispatches, cid, list(rows)
        )

    assert await visible(main)
    assert not await visible(first)
    assert not await visible(second)
    for cid in (main, refused, returned):
        with pytest.raises(ValueError, match="transfer_candidate_required"):
            await service.send(oid, cid, operator="admin:test")
    transport.send.assert_not_awaited()

    await asyncio.gather(
        *(service.send(oid, first, operator="admin:test") for _ in range(2))
    )
    assert await service.send(oid, second, operator="admin:test") == "sent"
    after = await dashboard.get_order_workspace_activity(oid, can_send=True)
    assert transport.send.await_count == 2
    for call in transport.send.await_args_list:
        message = call.args[0]
        assert message.address == str(env["user"].telegram_id)
        assert "Ресторан" in message.text and message.card.links
        assert "бартера" in message.text
        assert "Предложенная цена" not in message.text
        assert "Оплачивайте" not in message.text
    assert {
        r["creator_id"] for r in after["workspace"]["rows"] if r["delivered"]
    } == {str(main), str(first), str(second)}
    assert after["workspace"]["transfer_count"] == 3
    assert after["workspace"]["picked_count"] == 1
    assert await visible(main)
    assert await visible(first)
    assert await visible(second)
    assert not await visible(returned)
    assert not await visible(refused)
    assert transport.send.await_count == 2
    assert after["workspace"]["reserve_count"] == 1
    assert after["transfers"]["count"] == 3
    async with service.transactions.transaction() as db:
        assert await delivered_count(db, oid) == 3
        page = await SqlAlchemyClientOrderViewRepository().page(
            client, 0, 10, None, session=db
        )
        assert page["orders"][0]["progress"]["delivered"] == 3
    card = await dashboard.get_order_card(oid, include_responses=False)
    assert (card["picked_count"], card["transferred_count"]) == (1, 3)
    assert not any(r["can_send"] for r in after["workspace"]["rows"])
    with Session(env["pg"]) as db:
        assert db.get(OrderModel, oid).status == status
        assert load_order_progress(db, [oid])[oid] == OrderProgress(1, 3)
        details = worklist_row_details(
            db, [oid], DelayThresholds(7, 24, 48, 30)
        )[oid]
        assert (details["picked"], details["transferred_count"]) == (1, 3)
        assert db.get(OfferDispatchModel, (oid, main)).in_offer
        assert not db.get(OfferDispatchModel, (oid, first)).in_offer
        assert not db.get(OfferDispatchModel, (oid, second)).in_offer
        assert not db.scalar(
            select(OrderItemModel).where(OrderItemModel.order_id == oid)
        )
        assert (
            db.scalar(select(func.count()).select_from(FinancialMovementModel))
            == baseline
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "complimentary"),
    [
        (OrderStatus.NEW, True),
        (OrderStatus.PENDING_MODERATION, True),
        (OrderStatus.DELETED, True),
        (OrderStatus.CLOSED, False),
    ],
)
async def test_reserve_cannot_bypass_status_or_missing_payment(
    intake_env, status, complimentary
):
    env = intake_env
    service, transport = transfer_service(env)
    oid = uuid4()
    with Session(env["pg"]) as db, db.begin():
        db.add(
            OrderModel(
                order_id=oid,
                advertiser_id=env["user"].user_id,
                status=status,
                complimentary=complimentary,
                financial_version=env["policy"],
                product_link="https://example.test/",
                offer_text="Test",
                price=0,
                bloggers_needed=1,
            )
        )
        db.flush()
        cid = contact_profile(db, stable_id=uuid4().hex)
        db.add(
            OfferDispatchModel(
                order_id=oid, blogger_id=cid, accepted=True, in_offer=False
            )
        )
    async with service.transactions.transaction() as db:
        activity = await transfer_activity(db, oid)
        assert not activity["can_send"]
    with pytest.raises(ValueError, match="transfer_order_unavailable"):
        await service.send(oid, cid, operator="admin:test")
    transport.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_reserve_waits_then_sends_a_verified_rename(intake_env):
    env = intake_env
    service, transport, order_id, candidates, *_ = await setup(env)
    creator = candidates[0]
    profiles = env["container"].build_repos()["blogger_repo"]
    maintenance = InstagramProfileMaintenance(
        SqlAlchemyInstagramMaintenanceRepository(profiles, "reserve:test"),
        service.transactions,
    )
    async with service.transactions.transaction() as db:
        profile = await profiles.get_by_user_id(creator, session=db)
    now = service.clock.now()
    for at in (now - timedelta(hours=6), now):
        await maintenance.observe(profile, None, at, error="not_found")

    with pytest.raises(ValueError, match="transfer_instagram_review_required"):
        await service.send(order_id, creator, operator="admin:test")
    transport.send.assert_not_awaited()

    assert await maintenance.observe(
        profile, InstagramProfileInfo(username="current_reserve"), now
    )
    assert (
        await service.send(order_id, creator, operator="admin:test") == "sent"
    )
    urls = [link.url for link in transport.send.call_args.args[0].card.links]
    assert "https://instagram.com/current_reserve/" in urls


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_manual_delivery_keeps_history_and_can_reach_twenty_of_ten(
    intake_env, closed
):
    env = intake_env
    (
        service,
        transport,
        oid,
        candidates,
        summary,
        principal,
        baseline,
    ) = await setup(env, reserve=10, closed=closed)
    for cid in candidates:
        assert (
            await service.send(oid, cid, operator="admin:synthetic") == "sent"
        )
    for cid in candidates:
        assert (
            await service.send(oid, cid, operator="admin:synthetic") == "sent"
        )
    assert transport.send.await_count == 10
    async with service.transactions.transaction() as db:
        assert await delivered_count(db, oid) == 20
        history = await delivery_history(db, oid)
        assert len(history) == 20
        assert len({row["creator_id"] for row in history}) == 20
        assert all(row["contact"]["instagram"] for row in history)
        assert all(
            "attempt_token" not in row and "operator" not in row
            for row in history
        )
        activity = await transfer_activity(db, oid)
        assert activity["count"] == 20 and activity["needed"] == 10
        assert len(activity["candidates"]) == 10
        assert all(row["state"] == "sent" for row in activity["candidates"])
        assert activity["can_send"] is True
    workspace = await AdminDashboardService(
        env["container"].session_factory,
        "Europe/Moscow",
        DelayThresholds(7, 24, 48, 30),
    ).get_order_workspace_activity(oid, can_send=True)
    rows = workspace["workspace"]["rows"]
    assert len(rows) == len({row["creator_id"] for row in rows}) == 20
    assert all(row["delivered"] and not row["can_send"] for row in rows)
    assert all(row["contact"]["instagram"] for row in rows)
    assert workspace["workspace"]["transfer_count"] == 20
    assert transport.send.await_count == 10  # Rendering never resends contacts.
    with Session(env["pg"]) as db:
        assert load_order_progress(db, [oid]) == {oid: OrderProgress(10, 20)}
        details = worklist_row_details(
            db, [oid], DelayThresholds(7, 24, 48, 30)
        )[oid]
        assert details["picked"] == 10 and details["transferred_count"] == 20
        created = db.get(OrderModel, oid).created_at
        assert (
            db.scalar(
                select(func.count())
                .select_from(OrderItemModel)
                .where(OrderItemModel.order_id == oid)
            )
            == 10
        )
        assert (
            db.scalar(select(func.count()).select_from(FinancialMovementModel))
            == baseline
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(OrderItemModel)
                .where(OrderItemModel.order_id == oid)
            )
            == 10
        )
        assert db.get(OrderModel, oid).status == (
            OrderStatus.CLOSED if closed else OrderStatus.ACTIVE
        )
    async with env["container"].transaction_manager.transaction() as db:
        window = PeriodWindow(
            created - timedelta(days=1),
            created + timedelta(days=1),
            created - timedelta(days=2),
            created - timedelta(days=1),
        )
        items = await AdminDashboardService(
            env["container"].session_factory,
            "Europe/Moscow",
            DelayThresholds(7, 24, 48, 30),
        )._list_orders(db, window, None)
        item = next(row for row in items if row["order_id"] == str(oid))
        assert item["picked_count"] == 10 and item["transferred_count"] == 20
    assert transport.send.await_count == 10
    data = await summary.view(principal, oid)
    assert data["transferred"] == 20 and data["requested"] == 10
    view = (
        await env["container"]
        .build_bot_services()["selection_view_service"]
        .view(oid, principal.user_id, principal=principal)
    )
    assert len(view["delivered_authors"]) == 20
    ratings = env["container"].build_bot_services()["blogger_rating_service"]
    assert (
        len(
            await ratings.list_for_order(
                principal.user_id, oid, principal=principal
            )
        )
        == 20
    )


@pytest.mark.asyncio
async def test_counteroffer_is_sent_only_manually_and_counts_once(intake_env):
    env = intake_env
    service, transport, oid, _, _, _, baseline = await setup(env)
    with env["pg"].begin() as db:
        cid = contact_profile(db, stable_id=uuid4().hex)
        db.execute(
            OfferDispatchModel.__table__.insert().values(
                order_id=oid,
                blogger_id=cid,
                accepted=False,
                in_offer=False,
                desired_price=Decimal("3500"),
                rejection_reason="low_price",
            )
        )
    assert transport.send.await_count == 0
    await asyncio.gather(
        *(service.send(oid, cid, operator="admin:synthetic") for _ in range(4))
    )
    assert transport.send.await_count == 1
    assert "3 500 ₽" in transport.send.call_args.args[0].text
    assert "Цена требует согласования" in transport.send.call_args.args[0].text
    async with service.transactions.transaction() as db:
        assert await delivered_count(db, oid) == 11
        activity = await transfer_activity(db, oid)
        forwarded = next(
            row for row in activity["candidates"] if row["creator_id"] == cid
        )
        assert forwarded["source"] == "Новая цена"
        assert forwarded["price"] == Decimal("3500")
        assert forwarded["state"] == "sent"
    with Session(env["pg"]) as db:
        assert (
            db.scalar(select(func.count()).select_from(FinancialMovementModel))
            == baseline
        )
        offer = db.get(OfferDispatchModel, (oid, cid))
        assert offer.accepted is False and offer.in_offer is False


@pytest.mark.asyncio
async def test_failure_unknown_and_expired_attempt_do_not_duplicate(intake_env):
    env = intake_env
    service, transport, oid, candidates, _, _, _ = await setup(env)
    cid = candidates[0]
    transport.send.side_effect = DeliveryFailure("blocked", uncertain=False)
    assert await service.send(oid, cid, operator="admin:synthetic") == "failed"
    async with service.transactions.transaction() as db:
        assert await delivered_count(db, oid) == 10
        activity = await transfer_activity(db, oid)
        assert activity["count"] == 10
        assert activity["candidates"][0]["state"] == "failed"
    transport.send.side_effect = TimeoutError()
    assert await service.send(oid, cid, operator="admin:synthetic") == "unknown"
    assert await service.send(oid, cid, operator="admin:synthetic") == "unknown"
    assert transport.send.await_count == 2
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(TRANSFERS)
            .where(TRANSFERS.c.order_id == oid)
            .values(
                state="sending",
                started_at=env["clock"].at - timedelta(minutes=3),
            )
        )
    assert await service.send(oid, cid, operator="admin:synthetic") == "unknown"
    assert transport.send.await_count == 2


@pytest.mark.asyncio
async def test_feedback_for_extra_author_is_owner_scoped_and_not_billing(
    intake_env,
):
    env = intake_env
    service, _, oid, candidates, _, principal, baseline = await setup(
        env, closed=True
    )
    cid = candidates[0]
    await service.send(oid, cid, operator="admin:synthetic")
    ratings = env["container"].build_bot_services()["blogger_rating_service"]
    with pytest.raises(ValueError, match="rating_work_incomplete"):
        await ratings.rate_blogger(
            cid,
            oid,
            principal.user_id,
            RaterRole.ADVERTISER,
            5,
            principal=principal,
        )
    outsider = env["admin"]
    foreign = AuthenticatedMessengerPrincipal(
        outsider.user_id, "telegram", outsider.telegram_id
    )
    with pytest.raises(ValueError, match="rating_access_denied"):
        await ratings.record_supplemental_feedback(
            outsider.user_id, oid, cid, "worked", principal=foreign
        )
    await ratings.record_supplemental_feedback(
        principal.user_id, oid, cid, "not_agreed", principal=principal
    )
    assert not next(
        row
        for row in await ratings.list_for_order(
            principal.user_id, oid, principal=principal
        )
        if row["blogger_id"] == str(cid)
    )["rating_eligible"]
    await ratings.record_supplemental_feedback(
        principal.user_id, oid, cid, "worked", principal=principal
    )
    await ratings.rate_blogger(
        cid,
        oid,
        principal.user_id,
        RaterRole.ADVERTISER,
        5,
        principal=principal,
    )
    with Session(env["pg"]) as db:
        assert (
            db.scalar(select(func.count()).select_from(FinancialMovementModel))
            == baseline
        )
    with pytest.raises(IntegrityError), env["pg"].begin() as db:
        db.execute(
            update(TRANSFERS)
            .where(TRANSFERS.c.order_id == oid)
            .values(contact={})
        )
    with pytest.raises(IntegrityError), env["pg"].begin() as db:
        db.execute(TRANSFERS.delete().where(TRANSFERS.c.order_id == oid))


@pytest.mark.asyncio
async def test_rejected_sources_never_start_a_transfer(intake_env):
    env = intake_env
    service, transport, oid, candidates, _, _, _ = await setup(env)
    cid = candidates[0]
    with pytest.raises(ValueError, match="transfer_order_unavailable"):
        await service.send(uuid4(), cid, operator="admin:synthetic")
    with env["pg"].begin() as db:
        unrelated = contact_profile(db, stable_id=uuid4().hex)
        original = db.scalar(
            select(ACCEPTED.c.creator_id)
            .where(ACCEPTED.c.order_id == oid)
            .limit(1)
        )
    assert (
        await service.send(oid, original, operator="admin:synthetic") == "sent"
    )
    with pytest.raises(ValueError, match="transfer_candidate_required"):
        await service.send(oid, unrelated, operator="admin:synthetic")
    with env["pg"].begin() as db:
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == cid)
            .values(status="pause")
        )
    with pytest.raises(ValueError, match="transfer_creator_unavailable"):
        await service.send(oid, cid, operator="admin:synthetic")
    with env["pg"].begin() as db:
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == cid)
            .values(status="active")
        )
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == env["user"].user_id)
            .values(telegram_id=None)
        )
    with pytest.raises(ValueError, match="transfer_customer_unavailable"):
        await service.send(oid, cid, operator="admin:synthetic")
    transport.send.assert_not_awaited()
    with Session(env["pg"]) as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(TRANSFERS)
                .where(TRANSFERS.c.order_id == oid)
            )
            == 0
        )
