"""A paid exact-city order can be broadened without changing its receipts."""

from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from tests.helpers.factories import (
    create_test_blogger_profile,
    create_test_user,
)
from tests.postgres_financial.test_order_intake import command, service
from tests.postgres_financial.test_order_intake import intake_env as _intake_env
from ugc_bot.admin.order_dispatch_terms import (
    DispatchTermsError,
    save_dispatch_terms,
)
from ugc_bot.domain.entities import Payment
from ugc_bot.domain.enums import (
    OrderStatus,
    OrderType,
    PaymentStatus,
    WorkFormat,
)
from ugc_bot.domain.order_targeting import OrderTargeting
from ugc_bot.infrastructure.db.models import OrderModel
from ugc_bot.infrastructure.db.order_intake_models import (
    ORDER_DISPATCH_CITY_OVERRIDES,
)
from ugc_bot.infrastructure.db.social_models import SocialAccountModel
from ugc_bot.infrastructure.db.work_cities import check_location

intake_env = _intake_env


@pytest.mark.asyncio
async def test_country_and_barter_correction_keeps_payment_and_original_intake(
    intake_env,
):
    env = intake_env
    requested = replace(
        command(env),
        barter_description="Шампунь",
        result_days=7,
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        targeting=OrderTargeting(city="Казань", platforms=("youtube",)),
    )
    intake = service(env)
    original = await intake.create(requested)
    order_id = original.order_id
    container = env["container"]
    repos = env["repos"]
    transactions = container.transaction_manager
    dispatcher = container.build_offer_dispatch_service()
    async with transactions.transaction() as session:
        order = await repos["order_repo"].get_by_id(order_id, session=session)
        await repos["order_repo"].save(
            replace(order, status=OrderStatus.PENDING_MODERATION),
            session=session,
        )
        await repos["payment_repo"].save(
            Payment(
                payment_id=uuid4(),
                order_id=order_id,
                provider="test",
                status=PaymentStatus.PAID,
                amount=5000,
                currency="RUB",
                external_id=str(uuid4()),
                created_at=env["clock"].at,
            ),
            session=session,
        )
    payment_before = await repos["payment_repo"].get_by_order(order_id)

    creator_ids = []
    for city, x, platform in (
        ("Казань", 1, "youtube"),
        ("Москва", 2, "youtube"),
        ("Вне выбранной области", 10, "youtube"),
        ("Москва", 2, "tiktok"),
    ):
        user = await create_test_user(
            repos["user_repo"],
            external_id=str(uuid4().int % 10**12 + 1),
            country="ru",
        )
        creator_ids.append(user.user_id)
        await create_test_blogger_profile(
            repos["blogger_repo"],
            user.user_id,
            city=city,
            instagram_url="https://instagram.com/" + user.user_id.hex,
            work_format=WorkFormat.ADS_IN_ACCOUNT,
        )
        with Session(env["pg"]) as db, db.begin():
            db.execute(
                text(
                    "UPDATE blogger_profiles SET location_geometry = "
                    "ST_GeomFromText(:geometry, 4326) WHERE user_id = :user_id"
                ),
                {"geometry": f"MULTIPOINT(({x} 1))", "user_id": user.user_id},
            )
            db.add(
                SocialAccountModel(
                    account_id=uuid4(),
                    user_id=user.user_id,
                    platform=platform,
                    url="https://example.test/" + user.user_id.hex,
                    handle=user.user_id.hex,
                    verified=False,
                    work_format=WorkFormat.ADS_IN_ACCOUNT.value,
                    created_at=env["clock"].at,
                    updated_at=env["clock"].at,
                )
            )

    async with transactions.transaction() as session:
        await session.execute(
            ORDER_DISPATCH_CITY_OVERRIDES.insert().values(
                order_id=order_id, city="Москва", reason="Historical correction"
            )
        )
        row = await session.get(OrderModel, order_id)
        # A retired override must not replace the exact city in the brief.
        await session.run_sync(check_location, row, creator_ids[0])
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await session.run_sync(check_location, row, creator_ids[1])
    assert await dispatcher.count_eligible_bloggers(order_id) == 1
    with pytest.raises(DispatchTermsError, match="geography"):
        await save_dispatch_terms(
            container,
            order_id,
            geography="Область",
            previous_geography="Казань",
            barter_only=True,
            resolve_geometry=AsyncMock(return_value=None),
        )
    assert await dispatcher.count_eligible_bloggers(order_id) == 1
    await save_dispatch_terms(
        container,
        order_id,
        geography="Россия",
        previous_geography="Казань",
        barter_only=True,
        resolve_geometry=AsyncMock(
            return_value="MULTIPOLYGON(((0 0, 3 0, 3 3, 0 3, 0 0)))"
        ),
    )
    saved = await repos["order_repo"].get_by_id(order_id)
    assert saved.status == OrderStatus.PENDING_MODERATION
    assert saved.geography == "Россия" and saved.price == 0
    assert await dispatcher.count_eligible_bloggers(order_id) == 2
    async with transactions.transaction() as session:
        row = await session.get(OrderModel, order_id)
        await session.run_sync(check_location, row, creator_ids[1])
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await session.run_sync(check_location, row, creator_ids[2])
        assert (
            await session.scalar(
                select(ORDER_DISPATCH_CITY_OVERRIDES.c.city).where(
                    ORDER_DISPATCH_CITY_OVERRIDES.c.order_id == order_id
                )
            )
            == "Москва"
        )
    assert await intake.create(requested) == original
    assert await repos["payment_repo"].get_by_order(order_id) == payment_before
