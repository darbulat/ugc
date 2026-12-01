from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ugc_bot.admin.order_dispatch_terms import (
    DispatchTermsError,
    save_dispatch_terms,
)
from ugc_bot.domain.entities import Order
from ugc_bot.domain.enums import OrderStatus, OrderType


@pytest.fixture
def correction():
    order = Order(
        order_id=uuid4(),
        advertiser_id=uuid4(),
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        product_link="https://example.test/product",
        offer_text="Видео с публикацией",
        barter_description="Шампунь",
        price=100,
        bloggers_needed=10,
        status=OrderStatus.PENDING_MODERATION,
        created_at=datetime.now(UTC),
        geography="Казань",
        financial_version="test",
        min_followers=1000,
        max_followers=10000,
        brief_link="https://example.test/brief",
        filter_by_placement=True,
    )
    orders = SimpleNamespace(
        get_by_id_for_update=AsyncMock(return_value=order), save=AsyncMock()
    )
    intake = SimpleNamespace(use_order_geography=AsyncMock(return_value=True))
    session = SimpleNamespace(add=Mock())
    geo = AsyncMock(return_value="MULTIPOLYGON(((0 0, 0 2, 2 0, 0 0)))")

    @asynccontextmanager
    async def transaction():
        yield session

    container = SimpleNamespace(
        transaction_manager=SimpleNamespace(transaction=transaction),
        build_repos=lambda: {"order_repo": orders, "order_intake_repo": intake},
    )
    return SimpleNamespace(
        order=order,
        orders=orders,
        intake=intake,
        session=session,
        geo=geo,
        container=container,
    )


@pytest.mark.asyncio
async def test_correct_country_and_barter_without_changing_other_terms(
    correction,
):
    env = correction
    await save_dispatch_terms(
        env.container,
        env.order.order_id,
        geography=" Россия ",
        previous_geography="Казань",
        barter_only=True,
        resolve_geometry=env.geo,
    )
    env.geo.assert_awaited_once_with("Россия")
    env.intake.use_order_geography.assert_awaited_once_with(
        env.order.order_id, session=env.session
    )
    env.orders.save.assert_awaited_once_with(
        replace(
            env.order,
            geography="Россия",
            location_geometry=env.geo.return_value,
            price=0,
        ),
        session=env.session,
    )
    audit = env.session.add.call_args.args[0]
    assert audit.old_values == {"geography": "Казань", "honorarium": "100"}
    assert audit.new_values == {"geography": "Россия", "honorarium": "0.0"}


@pytest.mark.asyncio
async def test_active_order_allows_country_change_without_changing_price(
    correction,
):
    env = correction
    active = replace(env.order, status=OrderStatus.ACTIVE)
    env.orders.get_by_id_for_update.return_value = active
    await save_dispatch_terms(
        env.container,
        active.order_id,
        geography="Россия",
        previous_geography="Казань",
        barter_only=False,
        resolve_geometry=env.geo,
    )
    env.orders.save.assert_awaited_once_with(
        replace(
            active, geography="Россия", location_geometry=env.geo.return_value
        ),
        session=env.session,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "previous", "error"),
    [
        ({"status": OrderStatus.ACTIVE}, "Казань", "already_started"),
        ({"barter_description": "  "}, "Казань", "barter_description"),
        ({}, "Москва", "stale"),
    ],
)
async def test_dispatch_terms_reject_unsafe_edits_without_writes(
    correction, fields, previous, error
):
    env = correction
    env.orders.get_by_id_for_update.return_value = replace(env.order, **fields)
    with pytest.raises(DispatchTermsError, match=error):
        await save_dispatch_terms(
            env.container,
            env.order.order_id,
            geography="Россия",
            previous_geography=previous,
            barter_only=True,
            resolve_geometry=env.geo,
        )
    env.orders.save.assert_not_awaited()
    env.intake.use_order_geography.assert_not_awaited()
    env.session.add.assert_not_called()


@pytest.mark.asyncio
async def test_retry_after_success_does_not_replace_other_fields(correction):
    env = correction
    env.orders.get_by_id_for_update.return_value = replace(
        env.order, geography="Россия", price=0
    )
    await save_dispatch_terms(
        env.container,
        env.order.order_id,
        geography="Россия",
        previous_geography="Казань",
        barter_only=True,
        resolve_geometry=env.geo,
    )
    env.orders.save.assert_not_awaited()
    env.intake.use_order_geography.assert_not_awaited()
    env.session.add.assert_not_called()
