"""Paid intake retains the full brief and applies city/platform selection."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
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
from ugc_bot.application.errors import OrderGeographyUnavailableError
from ugc_bot.domain.enums import OrderType, WorkFormat
from ugc_bot.domain.order_targeting import OrderTargeting
from ugc_bot.infrastructure.db.order_intake_models import (
    ORDER_DISPATCH_CITY_OVERRIDES,
)
from ugc_bot.infrastructure.db.social_models import SocialAccountModel

intake_env = _intake_env


@pytest.mark.asyncio
async def test_paid_city_activation_keeps_creator_without_coordinates(
    intake_env,
):
    from ugc_bot.admin.app import (
        _finish_order_geography_and_activation,
        _preview_order_audience,
    )
    from ugc_bot.admin.order_editor import OrderAudiencePreview
    from ugc_bot.domain.entities import Payment
    from ugc_bot.domain.enums import OrderStatus, PaymentStatus

    env = intake_env
    requested = replace(command(env), targeting=OrderTargeting(city="Москва"))
    receipt = await service(env).create(requested)
    creator = await create_test_user(
        env["repos"]["user_repo"],
        external_id=str(uuid4().int % 10**12 + 1),
        country="ru",
    )
    profile = await create_test_blogger_profile(
        env["repos"]["blogger_repo"], creator.user_id, city="Москва"
    )
    assert profile.location_geometry is None
    tm = env["container"].transaction_manager
    async with tm.transaction() as session:
        order = await env["repos"]["order_repo"].get_by_id(
            receipt.order_id, session=session
        )
        await env["repos"]["order_repo"].save(
            replace(
                order,
                status=OrderStatus.PENDING_MODERATION,
                creator_offer_card={
                    "contact": "@test_work_contact",
                    "title": "Ролик для приложения",
                    "task": "Покажи, как пользуешься приложением",
                    "deadline": "В течение недели после согласования",
                    "usage": "Соцсети заказчика",
                },
            ),
            session=session,
        )
        await env["repos"]["payment_repo"].save(
            Payment(
                payment_id=uuid4(),
                order_id=order.order_id,
                provider="test",
                status=PaymentStatus.PAID,
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                created_at=env["clock"].at,
            ),
            session=session,
        )
    geocoder = AsyncMock(
        side_effect=AssertionError("exact city needs no geocoder")
    )
    with (
        patch(
            "ugc_bot.admin.app._get_admin_container",
            return_value=env["container"],
        ),
        patch("ugc_bot.admin.app._resolve_order_location_geometry", geocoder),
    ):
        await _finish_order_geography_and_activation(
            receipt.order_id,
            {},
            activating=True,
            saved_geography="Москва",
            financial_version=env["policy"],
        )
        assert (
            await _preview_order_audience(
                receipt.order_id, OrderAudiencePreview()
            )
            == 1
        )
        assert (
            await _preview_order_audience(
                receipt.order_id, OrderAudiencePreview(min_age=20)
            )
            == 0
        )
    saved = await env["repos"]["order_repo"].get_by_id(receipt.order_id)
    assert saved.status == OrderStatus.ACTIVE
    assert saved.location_geometry is None
    assert saved.min_age is None
    geocoder.assert_not_awaited()
    dispatcher = env["container"].build_bot_services()["offer_dispatch_service"]
    assert await dispatcher.count_eligible_bloggers(receipt.order_id) == 1


@pytest.mark.asyncio
async def test_archived_city_cannot_authorize_unresolved_geography(intake_env):
    from ugc_bot.infrastructure.db.models import OrderModel
    from ugc_bot.infrastructure.db.work_cities import check_location

    env = intake_env
    city = "Зеленодольск"
    requested = command(env, targeting=OrderTargeting(geography=city))
    intake = service(env)
    intake.orders.geocoder = SimpleNamespace(
        get_multipolygon_wkt_for_queries=AsyncMock(
            return_value="MULTIPOLYGON(((0 0, 3 0, 3 3, 0 3, 0 0)))"
        )
    )
    result = await intake.create(requested)
    tm = env["container"].transaction_manager
    dispatcher = env["container"].build_offer_dispatch_service()
    creator = await create_test_user(
        env["repos"]["user_repo"],
        external_id=str(uuid4().int % 10**12 + 1),
        country="ru",
    )
    await create_test_blogger_profile(
        env["repos"]["blogger_repo"],
        creator.user_id,
        city=city,
        instagram_url="https://instagram.com/" + creator.user_id.hex,
    )
    async with tm.transaction() as db:
        order = await db.get(OrderModel, result.order_id)
        order.location_geometry = None
    with pytest.raises(OrderGeographyUnavailableError):
        await dispatcher.count_eligible_bloggers(result.order_id)
    async with tm.transaction() as db:
        await db.execute(
            ORDER_DISPATCH_CITY_OVERRIDES.insert().values(
                order_id=result.order_id,
                city=city,
                reason="Historical correction",
            )
        )
    assert await intake.create(requested) == result
    assert result.targeting["city"] is None
    with pytest.raises(OrderGeographyUnavailableError):
        await dispatcher.count_eligible_bloggers(result.order_id)
    async with tm.transaction() as db:
        order = await db.get(OrderModel, result.order_id)
        assert (
            await env["repos"]["order_intake_repo"].exact_city_for_order(
                result.order_id, session=db, for_update=True
            )
            is None
        )
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await db.run_sync(check_location, order, creator.user_id)


@pytest.mark.asyncio
async def test_paid_brief_replay_and_actual_city_platform_matching(intake_env):
    env = intake_env
    city = "Новый Орёл"
    target = OrderTargeting(
        city=city,
        platforms=("youtube",),
        content_usage="Вертикальное видео 30 секунд",
        brief_link="https://example.com/detailed-brief",
    )
    requested = replace(
        command(env),
        targeting=target,
        result_days=7,
        order_type=OrderType.UGC_PLUS_PLACEMENT,
    )
    intake = service(env)
    result = await intake.create(requested)
    assert await intake.create(requested) == result
    assert result.targeting["platforms"] == ["youtube"]
    saved = await env["repos"]["order_repo"].get_by_id(result.order_id)
    assert saved.order_type == OrderType.UGC_PLUS_PLACEMENT
    assert (
        saved.geography == city and saved.content_usage == target.content_usage
    )
    assert saved.brief_link == target.brief_link and saved.filter_by_placement
    ids = []
    for profile_city, platform in [
        ("  НОВЫЙ   орел  ", "youtube"),
        ("Казань", "youtube"),
        (city, "tiktok"),
    ]:
        user = await create_test_user(
            env["repos"]["user_repo"],
            external_id=str(uuid4().int % 10**12 + 1),
            country="ru",
        )
        await create_test_blogger_profile(
            env["repos"]["blogger_repo"],
            user.user_id,
            city=profile_city,
            instagram_url="https://instagram.com/" + user.user_id.hex,
            work_format=WorkFormat.ADS_IN_ACCOUNT,
        )
        with Session(env["pg"]) as db, db.begin():
            db.add(
                SocialAccountModel(
                    account_id=uuid4(),
                    user_id=user.user_id,
                    platform=platform,
                    url="https://example.com/" + user.user_id.hex,
                    handle=user.user_id.hex,
                    verified=False,
                    work_format="ads_in_account",
                    created_at=env["clock"].at,
                    updated_at=env["clock"].at,
                )
            )
        ids.append(user.user_id)
    tm = env["container"].transaction_manager
    dispatcher = env["container"].build_offer_dispatch_service()
    async with tm.transaction() as db:
        assert (
            await env["repos"]["order_intake_repo"].filter_candidates(
                result.order_id, ids, session=db
            )
            == ids[:1]
        )
        assert (
            await env["repos"]["order_intake_repo"].filter_candidates(
                uuid4(), ids, session=db
            )
            == ids
        )
    from ugc_bot.infrastructure.db.models import OrderModel
    from ugc_bot.infrastructure.db.work_cities import check_location

    assert await dispatcher.count_eligible_bloggers(result.order_id) == 1
    async with tm.transaction() as db:
        order = await db.get(OrderModel, result.order_id)
        await db.run_sync(check_location, order, ids[0])
        with pytest.raises(ValueError, match="creator_outside_geography"):
            await db.run_sync(check_location, order, ids[1])
        await env["repos"]["blogger_repo"].replace_work_cities(
            ids[1],
            [
                dict(
                    city=city.upper().replace("Ё", "Е"),
                    region="Область",
                    country="Россия",
                    lat=1.0,
                    lon=1.0,
                )
            ],
            session=db,
        )
        await db.run_sync(check_location, order, ids[1])
        assert await env["repos"][
            "order_intake_repo"
        ].target_platforms_for_order(result.order_id, session=db) == (
            "youtube",
        )
    assert await dispatcher.count_eligible_bloggers(result.order_id) == 2
    with pytest.raises(ValueError, match="idempotency"):
        await service(env).create(
            replace(requested, targeting=replace(target, platforms=("tiktok",)))
        )


@pytest.mark.asyncio
async def test_legacy_editor_cannot_rewrite_financial_intake(intake_env):
    from ugc_bot.application.errors import OrderCreationError

    env = intake_env
    intake = service(env)
    requested = replace(
        command(env),
        targeting=OrderTargeting(city="Москва", platforms=("youtube",)),
    )
    result = await intake.create(requested)
    saved = await env["repos"]["order_repo"].get_by_id(result.order_id)
    with pytest.raises(
        OrderCreationError, match="financial_order_intake_immutable"
    ):
        await intake.orders.update_order(
            order_id=result.order_id,
            advertiser_id=requested.client_id,
            product_link=saved.product_link,
            offer_text=saved.offer_text,
            barter_description=saved.barter_description,
            price=saved.price,
            bloggers_needed=saved.bloggers_needed,
            order_type=OrderType.UGC_PLUS_PLACEMENT,
            geography="Казань",
        )
    assert await env["repos"]["order_repo"].get_by_id(result.order_id) == saved
    assert (await intake.create(requested)).targeting["city"] == "Москва"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["telegram", "max"])
@pytest.mark.parametrize(
    "geography,queries,matched",
    [
        ("Россия", [("россия", None, "")], (0, 1)),
        ("Татарстан", [("татарстан", None, "")], (0, 1)),
        (
            "Москва, Казань",
            [("москва", None, ""), ("казань", None, "")],
            (0, 1),
        ),
        ("весь мир", [], (0, 1, 2)),
    ],
)
async def test_bot_free_text_geography_is_geocoded_and_matches_places(
    intake_env, channel, geography, queries, matched
):
    from ugc_bot.bot.customer_intake import command_from_state
    from ugc_bot.domain.enums import MessengerType

    env = intake_env
    ids = []
    for city, x in [("Москва", 1), ("Казань", 2), ("Берлин", 10)]:
        user = await create_test_user(
            env["repos"]["user_repo"],
            external_id=str(uuid4().int % 10**12 + 1),
            country="ru",
        )
        await create_test_blogger_profile(
            env["repos"]["blogger_repo"],
            user.user_id,
            city=city,
            instagram_url="https://instagram.com/" + user.user_id.hex,
        )
        with Session(env["pg"]) as db, db.begin():
            db.execute(
                text(
                    "UPDATE blogger_profiles SET location_geometry = "
                    "ST_GeomFromText(:point, 4326) WHERE user_id = :id"
                ),
                {"point": f"MULTIPOINT(({x} 1))", "id": user.user_id},
            )
        ids.append(user.user_id)

    initial = command(env)
    bot_command = command_from_state(
        {
            "user_id": str(initial.client_id),
            "intake_operation_key": initial.operation_key,
            "intake_policy": initial.policy_version,
            "product_link": initial.product_link,
            "offer_text": initial.offer_text,
            "price": 999,
            "intake_due_at": initial.selection_due_at.isoformat(),
            "bloggers_needed": 10,
            "order_type": "ugc_only",
            "accompaniment_count": 0,
            "geography": geography,
        },
        SimpleNamespace(
            user=SimpleNamespace(
                messenger_type=MessengerType(channel), external_id="123"
            )
        ),
    )
    intake = service(env)
    geocoder = SimpleNamespace(
        get_multipolygon_wkt_for_queries=AsyncMock(
            return_value="MULTIPOLYGON(((0 0, 3 0, 3 3, 0 3, 0 0)))"
        )
    )
    intake.orders.geocoder = geocoder
    result = await intake.create(bot_command)
    order = await env["repos"]["order_repo"].get_by_id(result.order_id)
    assert order.geography == geography
    if queries:
        geocoder.get_multipolygon_wkt_for_queries.assert_awaited_once_with(
            queries
        )
        assert order.location_geometry is not None
    else:
        geocoder.get_multipolygon_wkt_for_queries.assert_not_awaited()
        assert order.location_geometry is None
    async with env["container"].transaction_manager.transaction() as db:
        located = await env["repos"]["blogger_repo"].list_confirmed_user_ids(
            session=db, location_geometry_wkt=order.location_geometry
        )
        eligible = await env["repos"]["order_intake_repo"].filter_candidates(
            result.order_id, [uid for uid in ids if uid in located], session=db
        )
    assert eligible == [ids[index] for index in matched]


@pytest.mark.asyncio
async def test_bot_retry_replays_receipt_written_before_geography_fix(
    intake_env,
):
    env = intake_env
    intake = service(env)
    old_command = command(env, targeting=OrderTargeting(city="Россия"))
    old_result = await intake.create(old_command)
    fixed_command = replace(
        old_command, targeting=OrderTargeting(geography="Россия")
    )
    assert await intake.create(fixed_command) == old_result
    with pytest.raises(ValueError, match="idempotency_payload_conflict"):
        await intake.create(
            replace(fixed_command, targeting=OrderTargeting(geography="Казань"))
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["geography", "city"])
async def test_unspecified_place_cannot_create_paid_order(intake_env, field):
    from ugc_bot.application.errors import OrderCreationError

    env = intake_env
    requested = command(env, targeting=OrderTargeting(**{field: "любом"}))
    with pytest.raises(
        (ValueError, OrderCreationError), match="geography_unspecified"
    ):
        await service(env).create(requested)
    assert (
        await env["repos"]["order_repo"].get_by_id(requested.order_id) is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "geocoder_error", [None, RuntimeError("geocoder offline")]
)
async def test_unresolved_geography_leaves_no_financial_order(
    intake_env, geocoder_error
):
    env = intake_env
    intake = service(env)
    requested = command(env, targeting=OrderTargeting(geography="Россия"))
    intake.orders.geocoder = SimpleNamespace(
        get_multipolygon_wkt_for_queries=AsyncMock(
            return_value=None, side_effect=geocoder_error
        )
    )
    with pytest.raises(ValueError, match="geography_unavailable"):
        await intake.create(requested)
    assert (
        await env["repos"]["order_repo"].get_by_id(requested.order_id) is None
    )


@pytest.mark.asyncio
async def test_admin_starts_unpaid_financial_order_with_working_responses(
    intake_env,
):
    from ugc_bot.admin.app import _activate_order
    from ugc_bot.domain.enums import OrderStatus
    from ugc_bot.infrastructure.db.models import AuditLogModel, OutboxEventModel
    from ugc_bot.infrastructure.db.repositories.client_order_views import (
        SqlAlchemyClientOrderViewRepository,
    )

    env = intake_env
    container = env["container"]
    result = await service(env).create(command(env))
    order_id = result.order_id
    creator = await create_test_user(
        env["repos"]["user_repo"],
        external_id=str(uuid4().int % 10**12 + 1),
        country="ru",
    )
    await create_test_blogger_profile(
        env["repos"]["blogger_repo"],
        creator.user_id,
        instagram_url="https://instagram.com/" + creator.user_id.hex,
    )

    with patch(
        "ugc_bot.admin.app._get_admin_container", return_value=container
    ):
        with pytest.raises(ValueError, match="Заполните заголовок"):
            await _activate_order(order_id, geography_update=(None, None))
        repo = env["repos"]["order_repo"]
        order = await repo.get_by_id(order_id)
        await repo.save(
            replace(
                order,
                creator_offer_card={
                    "contact": "@test_work_contact",
                    "title": "Ролик для приложения",
                    "task": "Покажи, как пользуешься приложением",
                    "deadline": "После согласования в течение недели",
                    "usage": "Соцсети заказчика",
                },
            )
        )
        await _activate_order(order_id, geography_update=(None, None))
        await _activate_order(order_id, geography_update=(None, None))

    async with container.transaction_manager.transaction() as db:
        order = await env["repos"]["order_repo"].get_by_id(order_id, session=db)
        assert order.status == OrderStatus.ACTIVE
        assert order.complimentary and order.financial_version
        assert (
            await env["repos"]["payment_repo"].get_by_order(
                order_id, session=db
            )
            is None
        )
        audit = await db.scalar(
            select(AuditLogModel).where(AuditLogModel.entity_id == order_id)
        )
        assert audit.new_values == {"status": "active", "complimentary": True}
        events = (
            await db.scalars(
                select(OutboxEventModel).where(
                    OutboxEventModel.aggregate_id == str(order_id),
                    OutboxEventModel.event_type == "order.activated",
                )
            )
        ).all()
        assert len(events) == 1
        view = await SqlAlchemyClientOrderViewRepository()._summary(order, db)
        assert view["payment_state"] == "complimentary"
        assert view["financial_version"] is None
        assert view["total_minor"] == 0

    services = container.build_bot_services()
    await services["offer_dispatch_service"].record_offer_sent(
        order_id, creator.user_id
    )
    accepted = await services["offer_response_service"].respond_and_finalize(
        order_id, creator.user_id
    )
    assert accepted.accepted and accepted.response_count == 1
    assert accepted.selection_assignment_id is None
