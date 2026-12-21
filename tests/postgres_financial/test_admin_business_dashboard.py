"""Verify dashboard periods and business metrics against the real schema."""

import re
from datetime import timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session

from ugc_bot.admin.business_metrics import admin_launches, count_managers
from ugc_bot.admin.dashboard_service import (
    AdminDashboardService,
    DelayThresholds,
    dashboard_period_window,
)
from ugc_bot.domain.enums import (
    AudienceGender,
    AuditAction,
    InteractionStatus,
    MessengerType,
    OrderStatus,
    PaymentStatus,
    UserStatus,
)
from ugc_bot.infrastructure.db.admin_markers import set_service_account
from ugc_bot.infrastructure.db.manager_application_models import APPLICATIONS
from ugc_bot.infrastructure.db.models import (
    AuditLogModel,
    BloggerProfileModel,
    InteractionModel,
    ManagerOrderModel,
    OfferDispatchModel,
    OrderModel,
    PaymentModel,
    PayoutRequestModel,
    UserModel,
)


def test_service_account_card_for_max_user(financial_pg_engine, monkeypatch):
    from tests.integration.test_admin_order_worklist import _login
    from ugc_bot.admin.app import create_admin_app

    monkeypatch.setenv(
        "DATABASE_URL",
        financial_pg_engine.url.render_as_string(hide_password=False),
    )
    monkeypatch.setenv("USE_REDIS_STORAGE", "false")
    user_id = uuid4()
    with financial_pg_engine.begin() as db:
        db.execute(
            insert(UserModel).values(
                user_id=user_id,
                username="Synthetic MAX",
                max_id=str(user_id.int)[-12:],
                messenger_type=MessengerType.MAX,
                status=UserStatus.ACTIVE,
            )
        )
    card = f"/admin/users/{user_id}"
    with TestClient(create_admin_app()) as client:
        _login(client)
        profile = client.get(card)
        assert "Отметить аккаунт как служебный" in profile.text
        token = re.search(r'name="csrf_token" value="([^"]+)"', profile.text)[1]
        data = {"csrf_token": token, "operation": "mark"}
        response = client.post(f"{card}/service-account", data=data)
        assert "Снять служебную отметку" in response.text
        data["operation"] = "unmark"
        response = client.post(f"{card}/service-account", data=data)
        assert "Отметить аккаунт как служебный" in response.text
        with Session(financial_pg_engine) as db, db.begin():
            user = db.get(UserModel, user_id)
            assert user.status == UserStatus.ACTIVE and not user.admin
            user.status = UserStatus.DELETED
        assert (
            client.post(f"{card}/service-account", data=data).status_code == 404
        )


@pytest.mark.asyncio
async def test_dashboard_calendar_conversion_creator_activity_and_payouts(
    financial_pg_engine,
) -> None:
    """Count only placed legacy offers and eligible conversion candidates."""
    zone = ZoneInfo("Europe/Moscow")
    start = dashboard_period_window("30d", zone).current_start
    boundary = (start + timedelta(days=2, minutes=20)).astimezone(timezone.utc)
    (
        advertiser,
        booked,
        waitlisted,
        complimentary_creator,
        tester,
        draft,
        test_assignment,
    ) = [uuid4() for _ in range(7)]
    normal, free, test, old, historic = [uuid4() for _ in range(5)]
    with financial_pg_engine.begin() as db:
        db.execute(
            insert(UserModel),
            [
                {
                    "user_id": user_id,
                    "messenger_type": MessengerType.TELEGRAM,
                    "telegram_id": str(user_id.int)[-12:],
                    "username": str(user_id),
                    "telegram": " @Example_Admin "
                    if user_id == advertiser
                    else None,
                    "admin": user_id == advertiser,
                    "status": status,
                    "created_at": boundary,
                }
                for user_id, status in (
                    (advertiser, UserStatus.ACTIVE),
                    (booked, UserStatus.ACTIVE),
                    (waitlisted, UserStatus.BOT_BLOCKED),
                    (complimentary_creator, UserStatus.ACTIVE),
                    (tester, UserStatus.ACTIVE),
                    (draft, UserStatus.ACTIVE),
                    (test_assignment, UserStatus.ACTIVE),
                )
            ],
        )
        db.execute(
            insert(BloggerProfileModel),
            [
                {
                    "user_id": user_id,
                    "instagram_url": f"https://instagram.com/test_{user_id.hex}",
                    "topics": {},
                    "audience_gender": AudienceGender.ALL,
                    "audience_age_min": 18,
                    "audience_age_max": 40,
                    "audience_geo": "Москва",
                    "price": 100,
                }
                for user_id in (booked, waitlisted, complimentary_creator)
            ],
        )
        db.execute(
            insert(OrderModel),
            [
                {
                    "order_id": order_id,
                    "advertiser_id": advertiser,
                    "product_link": "https://example.test/product",
                    "offer_text": "Синтетический заказ",
                    "price": 150,
                    "bloggers_needed": 1,
                    "status": OrderStatus.ACTIVE,
                    "complimentary": order_id == free,
                    "created_at": start - timedelta(days=2)
                    if order_id in (old, historic, free)
                    else boundary,
                }
                for order_id in (normal, free, test, old, historic)
            ],
        )
        db.execute(
            insert(AuditLogModel),
            [
                dict(
                    entity_type="order_test_marker",
                    entity_id=test,
                    action=AuditAction.UPDATE,
                    new_values={"test": True},
                    changed_at=boundary,
                ),
                dict(
                    entity_type="order",
                    entity_id=free,
                    action=AuditAction.UPDATE,
                    new_values={"complimentary": True},
                    changed_at=boundary,
                ),
            ],
        )
        db.execute(
            insert(PaymentModel),
            [
                {
                    "order_id": order_id,
                    "provider": "manual" if order_id == normal else "synthetic",
                    "external_id": str(order_id),
                    "status": PaymentStatus.PAID,
                    "amount": 150,
                    "currency": "RUB",
                    "paid_at": boundary - timedelta(minutes=5)
                    if order_id == normal
                    else boundary,
                }
                for order_id in (normal, old, test)
            ],
        )
        db.execute(
            insert(OfferDispatchModel),
            [
                {
                    "order_id": order,
                    "blogger_id": creator,
                    "created_at": date,
                    "accepted": creator != waitlisted,
                    "in_offer": in_offer,
                }
                for order, creator, date, in_offer in (
                    (normal, booked, boundary, True),
                    (normal, waitlisted, boundary, False),
                    (test, waitlisted, boundary, True),
                    (old, booked, start - timedelta(days=1), True),
                    (free, complimentary_creator, boundary, True),
                    (historic, booked, boundary, True),
                )
            ],
        )
        db.execute(
            insert(APPLICATIONS),
            [
                dict(
                    user_id=user_id,
                    state=state,
                    answers={},
                    updated_at=boundary,
                )
                for user_id, state in (
                    (booked, "approved"),
                    (waitlisted, "submitted"),
                    (advertiser, "approved"),
                    (tester, "approved"),
                    (draft, "draft"),
                )
            ],
        )
        db.execute(
            insert(ManagerOrderModel),
            [
                dict(user_id=user_id, order_id=order_id, created_at=boundary)
                for user_id, order_id in (
                    (booked, normal),
                    (complimentary_creator, free),
                    (complimentary_creator, old),
                    (draft, normal),
                    (test_assignment, test),
                )
            ],
        )
        db.execute(
            insert(InteractionModel),
            [
                dict(
                    order_id=order,
                    blogger_id=creator,
                    advertiser_id=advertiser,
                    status=status,
                    created_at=boundary,
                    updated_at=boundary,
                )
                for order, creator, status in (
                    (normal, booked, InteractionStatus.OK),
                    (old, booked, InteractionStatus.OK),
                    (normal, waitlisted, InteractionStatus.PENDING),
                    (test, waitlisted, InteractionStatus.OK),
                    (free, complimentary_creator, InteractionStatus.PENDING),
                )
            ],
        )
        db.execute(
            insert(PayoutRequestModel).values(
                user_id=booked,
                amount=123.45,
                currency="RUB",
            )
        )

    engine = create_async_engine(financial_pg_engine.url)
    try:
        service = AdminDashboardService(
            async_sessionmaker(engine),
            zone.key,
            DelayThresholds(3, 24, 48, 7),
        )
        async with AsyncSession(engine) as session:
            assert await count_managers(session) == 3
        with Session(financial_pg_engine) as db, db.begin():
            assert set_service_account(db, tester, True)
        assert (await service.get_user_card(tester))["is_service"] is True
        charts = await service.get_dashboard_charts("30d")
        dashboard = await service.get_dashboard("30d")
        with financial_pg_engine.begin() as db:
            db.execute(
                update(InteractionModel)
                .where(InteractionModel.order_id == free)
                .values(status=InteractionStatus.OK)
            )
        all_time = await service.get_dashboard("all")
        with Session(financial_pg_engine) as db, db.begin():
            assert set_service_account(db, tester, False)
            db.get(UserModel, advertiser).telegram = None
        async with AsyncSession(engine) as session:
            assert await count_managers(session) == 3
            assert await admin_launches(
                session, start, boundary + timedelta(days=30)
            ) == [(None, 2)]
        with Session(financial_pg_engine) as db, db.begin():
            db.get(UserModel, advertiser).admin = False
        async with AsyncSession(engine) as session:
            assert await admin_launches(
                session, start, boundary + timedelta(days=30)
            ) == [(None, 1)]
    finally:
        await engine.dispose()

    event_day = boundary.astimezone(zone).date().isoformat()
    assert len(charts["dates"]) == 30
    assert charts["dates"][0] == start.date().isoformat()
    assert event_day != boundary.date().isoformat()
    assert charts["registrations_creators"] == [{"date": event_day, "count": 3}]
    assert charts["orders"] == [{"date": event_day, "count": 1}]
    assert charts["turnover"] == [
        {"date": event_day, "currency": "RUB", "amount": 300, "orders_paid": 2}
    ]
    assert dashboard["order_conversion"] == {
        "created": 1,
        "paid": 1,
        "percent": 100,
    }
    assert dashboard["previous_conversion"]["paid"] == 0
    assert dashboard["picked_creators_count"] == 2
    assert dashboard["completed_creators_count"] == 1
    assert dashboard["completed_creators_target"] == 1000
    assert dashboard["responded_creators_count"] == 3
    assert dashboard["managers_count"] == 2
    assert dashboard["managers_target"] == 100
    assert all_time["completed_creators_count"] == 2
    assert (
        all_time["responded_creators_count"]
        == dashboard["responded_creators_count"]
    )
    assert dashboard["admin_launches"] == [("example_admin", 2)]
    assert dashboard["creator_metrics"] == {
        "profiles": 3,
        "telegram": 3,
        "bot_blocked": 1,
        "ever_worked": 2,
        "worked_period": 2,
        "first_period": 1,
        "returning_period": 1,
        "legacy_period": 2,
        "paid_started_period": 0,
    }
    assert dashboard["pending_payouts"] == 1
    assert dashboard["payout_requests"][0]["amount"] == 123.45
