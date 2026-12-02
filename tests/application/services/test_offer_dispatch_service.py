"""Tests for offer dispatch service."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

import pytest

from ugc_bot.application.errors import (
    OrderGeographyUnavailableError,
    OrderNotActiveError,
    OrderNotFoundError,
)
from ugc_bot.application.ports import BloggerProfileRepository
from ugc_bot.application.services.offer_dispatch_service import (
    OfferDispatchService,
    SkipResult,
    _age_from_birth_date,
    _build_dispatch_criteria,
    _passes_profile_based_filters,
)
from ugc_bot.domain.counteroffer import COUNTEROFFER_SUBMITTED
from ugc_bot.domain.entities import (
    BloggerProfile,
    Country,
    InstagramStats,
    Interaction,
    Order,
    User,
)
from ugc_bot.domain.enums import (
    AudienceGender,
    BloggerGender,
    InteractionStatus,
    MessengerType,
    OrderStatus,
    OrderType,
    RejectionReason,
    UserStatus,
    WorkFormat,
)
from ugc_bot.infrastructure.memory_repositories import (
    InMemoryBloggerProfileRepository,
    InMemoryCountryRepository,
    InMemoryInstagramStatsRepository,
    InMemoryInteractionRepository,
    InMemoryOfferDispatchRepository,
    InMemoryOrderRepository,
    InMemoryOutboxRepository,
    InMemoryUserRepository,
)


@pytest.mark.asyncio
async def test_dispatch_selects_confirmed_bloggers() -> None:
    """Dispatch returns only confirmed active bloggers."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000600"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000601"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    blogger = User(
        user_id=UUID("00000000-0000-0000-0000-000000000602"),
        telegram_id="100",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger.user_id,
            instagram_url="https://instagram.com/blogger",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    result = await service.dispatch(order.order_id)
    assert result == [blogger]


@pytest.mark.asyncio
async def test_dispatch_with_transaction_manager(fake_tm: object) -> None:
    """Cover transaction_manager path for dispatch."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        transaction_manager=fake_tm,
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000650"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000651"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)
    blogger = User(
        user_id=UUID("00000000-0000-0000-0000-000000000652"),
        telegram_id="200",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_tm",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger.user_id,
            instagram_url="https://instagram.com/blogger_tm",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    result = await service.dispatch(order.order_id)
    assert result == [blogger]


@pytest.mark.asyncio
async def test_dispatch_raises_when_order_not_found() -> None:
    """Dispatch raises OrderNotFoundError when order does not exist."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    missing_order_id = UUID("00000000-0000-0000-0000-000000000605")

    with pytest.raises(OrderNotFoundError, match="Order not found"):
        await service.dispatch(missing_order_id)


@pytest.mark.asyncio
async def test_dispatch_requires_active_order() -> None:
    """Dispatch fails for inactive orders."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000610"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000611"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.NEW,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    with pytest.raises(OrderNotActiveError):
        await service.dispatch(order.order_id)


@pytest.mark.asyncio
async def test_get_order_and_advertiser_with_transaction_manager(
    fake_tm: object,
) -> None:
    """get_order_and_advertiser uses transaction when tm is set."""

    user_repo = InMemoryUserRepository()
    order_repo = InMemoryOrderRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        transaction_manager=fake_tm,
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000612"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000613"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=1,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)
    advertiser = User(
        user_id=UUID("00000000-0000-0000-0000-000000000613"),
        telegram_id="adv",
        messenger_type=MessengerType.TELEGRAM,
        username="adv",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(advertiser)

    got_order, got_advertiser = await service.get_order_and_advertiser(
        order.order_id
    )
    assert got_order is not None and got_order.order_id == order.order_id
    assert (
        got_advertiser is not None
        and got_advertiser.user_id == advertiser.user_id
    )


@pytest.mark.asyncio
async def test_get_order_and_advertiser_returns_none_when_order_missing() -> (
    None
):
    """get_order_and_advertiser returns (None, None) when order missing."""
    user_repo = InMemoryUserRepository()
    order_repo = InMemoryOrderRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    missing_order_id = UUID("00000000-0000-0000-0000-000000000617")
    got_order, got_advertiser = await service.get_order_and_advertiser(
        missing_order_id
    )
    assert got_order is None
    assert got_advertiser is None


@pytest.mark.asyncio
async def test_get_order_and_advertiser_returns_none_when_order_missing_with_tm(
    fake_tm: object,
) -> None:
    """get_order_and_advertiser with tm returns (None, None) when missing."""

    user_repo = InMemoryUserRepository()
    order_repo = InMemoryOrderRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        transaction_manager=fake_tm,
    )
    missing_order_id = UUID("00000000-0000-0000-0000-000000000616")
    got_order, got_advertiser = await service.get_order_and_advertiser(
        missing_order_id
    )
    assert got_order is None
    assert got_advertiser is None


@pytest.mark.asyncio
async def test_format_offer_ugc_only() -> None:
    """format_offer uses UGC-видео for ugc_only order."""
    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000614"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000615"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Task",
        barter_description=None,
        price=500.0,
        bloggers_needed=3,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    text = await service.format_offer(order, "Advertiser")
    assert "UGC-видео для бренда" in text
    assert "Task" in text
    assert "500" in text


@pytest.mark.asyncio
async def test_format_offer_with_barter_and_optional_fields() -> None:
    """format_offer includes barter, content_usage, deadlines, geography."""
    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000618"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000619"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Task",
        barter_description="Product sample",
        price=0.0,
        bloggers_needed=3,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        content_usage="Stories and reels",
        deadlines="2 weeks",
        geography="Russia",
    )
    text = await service.format_offer(order, "Advertiser")
    assert "Бартер: Product sample" in text
    assert "Использование: Stories and reels" in text
    assert "Сроки: 2 weeks" in text
    assert "География: Russia" in text


@pytest.mark.asyncio
async def test_format_offer_ugc_plus_placement() -> None:
    """format_offer uses UGC+размещение for ugc_plus_placement order."""

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000614"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000615"),
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        product_link="https://example.com",
        offer_text="Task",
        barter_description=None,
        price=500.0,
        bloggers_needed=3,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    text = await service.format_offer(order, "Advertiser")
    assert "UGC + размещение" in text
    assert "Task" in text
    assert "500" in text


@pytest.mark.asyncio
async def test_format_offer_currency_symbol_from_country() -> None:
    """format_offer uses currency_symbol from country when country_repo set."""
    country_repo = InMemoryCountryRepository(
        countries={
            "kz": Country(
                code="kz",
                name_native="Қазақстан",
                currency_code="KZT",
                currency_symbol="₸",
            ),
        }
    )
    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
        country_repo=country_repo,
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000614"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000615"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Task",
        barter_description=None,
        price=1000.0,
        bloggers_needed=3,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        currency="KZT",
    )
    text = await service.format_offer(order, "Advertiser")
    assert "1000" in text
    assert "₸" in text


@pytest.mark.asyncio
async def test_format_offer_accepts_locale_and_bot_texts_service() -> None:
    """format_offer accepts locale and bot_texts_service parameters."""

    class FakeBotTexts:
        async def get_many(
            self, keys: list[str], locale: str
        ) -> dict[str, str]:
            return {}  # Falls back to defaults — that's fine

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000620"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000621"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Task for locale test",
        barter_description=None,
        price=500.0,
        bloggers_needed=3,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    result = await service.format_offer(
        order=order,
        advertiser_status="ACTIVE",
        locale="en",
        bot_texts_service=FakeBotTexts(),
    )
    assert isinstance(result, str)
    assert len(result) > 0


@pytest.mark.asyncio
async def test_dispatch_skips_ineligible_bloggers() -> None:
    """Skip bloggers with missing user or invalid status."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000620"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000621"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    await blogger_repo.save(
        BloggerProfile(
            user_id=UUID("00000000-0000-0000-0000-000000000622"),
            instagram_url="https://instagram.com/ghost",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    await user_repo.save(
        User(
            user_id=UUID("00000000-0000-0000-0000-000000000623"),
            telegram_id="101",
            messenger_type=MessengerType.TELEGRAM,
            username="advertiser",
            status=UserStatus.BLOCKED,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    await blogger_repo.save(
        BloggerProfile(
            user_id=UUID("00000000-0000-0000-0000-000000000623"),
            instagram_url="https://instagram.com/advertiser",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    assert await service.dispatch(order.order_id) == []


@pytest.mark.asyncio
async def test_dispatch_no_profiles_returns_empty() -> None:
    """Return empty list when no confirmed profiles."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000640"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000641"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=1,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_geography_country_without_geometry_is_blocked() -> None:
    """A named country without boundaries requires a geography filter."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000680"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000681"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        geography="РФ",
    )
    await order_repo.save(order)

    blogger1 = User(
        user_id=UUID("00000000-0000-0000-0000-000000000682"),
        telegram_id="b1",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger1",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    blogger2 = User(
        user_id=UUID("00000000-0000-0000-0000-000000000683"),
        telegram_id="b2",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger2",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger1)
    await user_repo.save(blogger2)
    for user, city in [(blogger1, "Казань"), (blogger2, "Москва")]:
        await blogger_repo.save(
            BloggerProfile(
                user_id=user.user_id,
                instagram_url=f"https://instagram.com/{user.username}",
                confirmed=True,
                city=city,
                topics={"selected": ["tech"]},
                audience_gender=AudienceGender.ALL,
                audience_age_min=18,
                audience_age_max=35,
                audience_geo=city,
                price=1000.0,
                barter=False,
                work_format=WorkFormat.UGC_ONLY,
                updated_at=datetime.now(timezone.utc),
            )
        )

    with pytest.raises(OrderGeographyUnavailableError):
        await service.dispatch(order.order_id)


@pytest.mark.asyncio
async def test_dispatch_geography_empty_no_filter() -> None:
    """No order geography: all confirmed bloggers returned."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000690"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000691"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    blogger = User(
        user_id=UUID("00000000-0000-0000-0000-000000000692"),
        telegram_id="b",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger.user_id,
            instagram_url="https://instagram.com/blogger",
            confirmed=True,
            city="Владивосток",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Владивосток",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger.user_id


@pytest.mark.asyncio
async def test_dispatch_excludes_order_author() -> None:
    """Do not send order to its author even if they are a confirmed blogger."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    advertiser_id = UUID("00000000-0000-0000-0000-000000000650")
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000651"),
        advertiser_id=advertiser_id,
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    # Advertiser who is also a blogger
    advertiser_blogger = User(
        user_id=advertiser_id,
        telegram_id="200",
        messenger_type=MessengerType.TELEGRAM,
        username="advertiser_blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(advertiser_blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=advertiser_id,
            instagram_url="https://instagram.com/advertiser",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    # Another blogger
    other_blogger = User(
        user_id=UUID("00000000-0000-0000-0000-000000000652"),
        telegram_id="201",
        messenger_type=MessengerType.TELEGRAM,
        username="other_blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(other_blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=other_blogger.user_id,
            instagram_url="https://instagram.com/other",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    # Should only return other_blogger, not advertiser_blogger
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == other_blogger.user_id
    assert result[0].user_id != advertiser_id


@pytest.mark.asyncio
async def test_dispatch_excludes_bloggers_who_already_received_offer() -> None:
    """Do not return bloggers who already received an offer for this order."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000660"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000661"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    blogger_sent = User(
        user_id=UUID("00000000-0000-0000-0000-000000000662"),
        telegram_id="100",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_sent",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    blogger_new = User(
        user_id=UUID("00000000-0000-0000-0000-000000000663"),
        telegram_id="101",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_new",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_sent)
    await user_repo.save(blogger_new)
    for b, url in [
        (blogger_sent, "instagram.com/sent"),
        (blogger_new, "instagram.com/new"),
    ]:
        await blogger_repo.save(
            BloggerProfile(
                user_id=b.user_id,
                instagram_url=f"https://{url}",
                confirmed=True,
                city="Moscow",
                topics={"selected": ["tech"]},
                audience_gender=AudienceGender.ALL,
                audience_age_min=18,
                audience_age_max=35,
                audience_geo="Moscow",
                price=1000.0,
                barter=False,
                work_format=WorkFormat.UGC_ONLY,
                updated_at=datetime.now(timezone.utc),
            )
        )

    await offer_dispatch_repo.record_sent(order.order_id, blogger_sent.user_id)

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_new.user_id


@pytest.mark.asyncio
async def test_record_offer_sent() -> None:
    """record_offer_sent persists to repo."""

    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    order_id = UUID("00000000-0000-0000-0000-000000000670")
    blogger_id = UUID("00000000-0000-0000-0000-000000000671")

    await service.record_offer_sent(order_id, blogger_id)

    sent = await offer_dispatch_repo.list_blogger_ids_sent_for_order(order_id)
    assert sent == [blogger_id]


@pytest.mark.asyncio
async def test_record_skip() -> None:
    """record_skip persists accepted=False, in_offer=False to repo."""
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    order_id = UUID("00000000-0000-0000-0000-000000000001")
    blogger_id = UUID("00000000-0000-0000-0000-000000000002")
    await service.order_repo.save(
        Order(
            order_id,
            blogger_id,
            OrderType.UGC_ONLY,
            "test",
            "Offer",
            None,
            500,
            1,
            OrderStatus.ACTIVE,
            datetime.now(timezone.utc),
        )
    )
    await offer_dispatch_repo.record_sent(order_id, blogger_id)
    await service.record_skip(order_id, blogger_id)
    responses = await offer_dispatch_repo.list_responses_by_order(order_id)
    assert len(responses) == 1
    assert responses[0].accepted is False
    assert responses[0].in_offer is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "previous_status", [OrderStatus.ACTIVE, OrderStatus.CLOSED]
)
@pytest.mark.parametrize(
    "interaction_status", [InteractionStatus.PENDING, InteractionStatus.ISSUE]
)
async def test_dispatch_eligibility_with_existing_interaction(
    previous_status: OrderStatus, interaction_status: InteractionStatus
) -> None:
    """Pending collaboration leaves the creator eligible for new offers."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    interaction_repo = InMemoryInteractionRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000700"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000701"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    blogger_with_pending = User(
        user_id=UUID("00000000-0000-0000-0000-000000000702"),
        telegram_id="102",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_pending",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_with_pending)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_with_pending.user_id,
            instagram_url="https://instagram.com/pending",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    previous_order = replace(
        order,
        order_id=UUID("00000000-0000-0000-0000-000000000711"),
        status=previous_status,
    )
    await order_repo.save(previous_order)
    interaction = Interaction(
        interaction_id=UUID("00000000-0000-0000-0000-000000000710"),
        order_id=previous_order.order_id,
        blogger_id=blogger_with_pending.user_id,
        advertiser_id=order.advertiser_id,
        status=interaction_status,
        from_advertiser=None,
        from_blogger=None,
        postpone_count=0,
        next_check_at=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    await interaction_repo.save(interaction)

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=interaction_repo,
    )

    expected = (
        [blogger_with_pending.user_id]
        if interaction_status == InteractionStatus.PENDING
        else []
    )
    assert [
        user.user_id for user in await service.dispatch(order.order_id)
    ] == expected
    assert await service.count_eligible_bloggers(order.order_id) == len(
        expected
    )


@pytest.mark.asyncio
async def test_dispatch_includes_bloggers_with_only_ok_or_no_deal() -> None:
    """Bloggers with only OK or NO_DEAL interactions are included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    interaction_repo = InMemoryInteractionRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000720"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000721"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)

    blogger_ok = User(
        user_id=UUID("00000000-0000-0000-0000-000000000722"),
        telegram_id="122",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ok)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ok.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )

    interaction_ok = Interaction(
        interaction_id=UUID("00000000-0000-0000-0000-000000000730"),
        order_id=UUID("00000000-0000-0000-0000-000000000731"),
        blogger_id=blogger_ok.user_id,
        advertiser_id=order.advertiser_id,
        status=InteractionStatus.OK,
        from_advertiser=None,
        from_blogger=None,
        postpone_count=0,
        next_check_at=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    await interaction_repo.save(interaction_ok)

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=interaction_repo,
    )

    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ok.user_id


@pytest.mark.asyncio
async def test_dispatch_min_followers_excludes_below_threshold() -> None:
    """Min followers on: bloggers with followers < threshold excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000740"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000741"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=1000,
        max_followers=None,
    )
    await order_repo.save(order)

    blogger_low = User(
        user_id=UUID("00000000-0000-0000-0000-000000000742"),
        telegram_id="142",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_low",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_low)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_low.user_id,
            instagram_url="https://instagram.com/low",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=999,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_min_followers_includes_at_or_above_threshold() -> None:
    """Min followers on: bloggers with followers >= threshold included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000750"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000751"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=1000,
        max_followers=None,
    )
    await order_repo.save(order)

    blogger_ok = User(
        user_id=UUID("00000000-0000-0000-0000-000000000752"),
        telegram_id="152",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ok)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ok.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=1000,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ok.user_id


@pytest.mark.asyncio
async def test_dispatch_min_followers_excludes_none_when_enabled() -> None:
    """Min followers on: bloggers with followers_count None excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000760"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000761"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=1000,
        max_followers=None,
    )
    await order_repo.save(order)

    blogger_no_stats = User(
        user_id=UUID("00000000-0000-0000-0000-000000000762"),
        telegram_id="162",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_nostats",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_no_stats)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_no_stats.user_id,
            instagram_url="https://instagram.com/nostats",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=None,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_max_followers_excludes_above_threshold() -> None:
    """Max followers on: bloggers with followers > threshold excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000770"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000771"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=None,
        max_followers=5000,
    )
    await order_repo.save(order)

    blogger_high = User(
        user_id=UUID("00000000-0000-0000-0000-000000000772"),
        telegram_id="172",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_high",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_high)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_high.user_id,
            instagram_url="https://instagram.com/high",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=10_000,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_max_followers_excludes_none_when_enabled() -> None:
    """Max followers on: bloggers with followers_count None excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000775"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000776"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=None,
        max_followers=5000,
    )
    await order_repo.save(order)

    blogger_nostats = User(
        user_id=UUID("00000000-0000-0000-0000-000000000777"),
        telegram_id="177",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_nostats",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_nostats)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_nostats.user_id,
            instagram_url="https://instagram.com/nostats",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=None,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_uses_order_min_max_followers(fake_tm: object) -> None:
    """Order min_followers/max_followers are used for filtering."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000780"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000781"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=500,
        max_followers=3000,
    )
    await order_repo.save(order)

    blogger_in_range = User(
        user_id=UUID("00000000-0000-0000-0000-000000000782"),
        telegram_id="182",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_in_range)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_in_range.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=2000,
        )
    )

    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        transaction_manager=fake_tm,
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_in_range.user_id


class _BloggerRepoNoneProfile(BloggerProfileRepository):
    """One confirmed user_id but get_by_user_id returns None (edge case)."""

    def __init__(self, user_id: UUID) -> None:
        self._user_id = user_id

    async def list_confirmed_user_ids(
        self,
        session: object | None = None,
        location_geometry_wkt: Optional[str] = None,
    ) -> list[UUID]:
        return [self._user_id]

    async def get_by_user_id(
        self, user_id: UUID, session: object | None = None
    ):
        return None

    async def list_confirmed_with_instagram_id(
        self,
        limit: int,
        offset: int = 0,
        stats_older_than=None,
        session: object | None = None,
    ):
        return []

    async def save(self, profile, session: object | None = None) -> None:
        pass

    async def get_by_instagram_url(
        self, instagram_url: str, session: object | None = None
    ):
        return None

    async def get_by_instagram_username(
        self, username: str, session: object | None = None
    ):
        return None


@pytest.mark.asyncio
async def test_dispatch_skips_when_profile_fetch_returns_none() -> None:
    """Skip when need_profile and get_by_user_id returns None."""
    user_id = UUID("00000000-0000-0000-0000-000000000790")
    user_repo = InMemoryUserRepository()
    await user_repo.save(
        User(
            user_id=user_id,
            telegram_id="790",
            messenger_type=MessengerType.TELEGRAM,
            username="u",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    blogger_repo = _BloggerRepoNoneProfile(user_id)
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000791"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000792"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=1000,
        max_followers=None,
    )
    await order_repo.save(order)
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


def test_age_from_birth_date() -> None:
    """_age_from_birth_date returns full years or None."""
    assert _age_from_birth_date(None, date(2025, 6, 15)) is None
    assert _age_from_birth_date(date(2000, 6, 15), date(2025, 6, 15)) == 25
    assert _age_from_birth_date(date(2000, 6, 16), date(2025, 6, 15)) == 24
    assert _age_from_birth_date(date(2000, 1, 1), date(2025, 12, 31)) == 25


@pytest.mark.asyncio
async def test_dispatch_age_filter_includes_in_range() -> None:
    """Order min_age/max_age: blogger with birth_date in range included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000800"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000801"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_age=20,
        max_age=30,
    )
    await order_repo.save(order)
    blogger_ok = User(
        user_id=UUID("00000000-0000-0000-0000-000000000802"),
        telegram_id="802",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ok)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ok.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            birth_date=date(2000, 6, 15),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ok.user_id


@pytest.mark.asyncio
async def test_dispatch_age_filter_excludes_out_of_range() -> None:
    """Order max_age: blogger older than max excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000810"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000811"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        max_age=25,
    )
    await order_repo.save(order)
    blogger_old = User(
        user_id=UUID("00000000-0000-0000-0000-000000000812"),
        telegram_id="812",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_old",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_old)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_old.user_id,
            instagram_url="https://instagram.com/old",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            birth_date=date(1990, 1, 1),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_gender_filter_includes_match() -> None:
    """Order required_blogger_gender: matching blogger included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000820"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000821"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        required_blogger_gender=BloggerGender.MALE,
    )
    await order_repo.save(order)
    blogger_male = User(
        user_id=UUID("00000000-0000-0000-0000-000000000822"),
        telegram_id="822",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_male",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_male)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_male.user_id,
            instagram_url="https://instagram.com/male",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            blogger_gender=BloggerGender.MALE,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_male.user_id


@pytest.mark.asyncio
async def test_dispatch_gender_filter_excludes_mismatch() -> None:
    """Order required_blogger_gender: non-matching blogger excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000830"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000831"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        required_blogger_gender=BloggerGender.MALE,
    )
    await order_repo.save(order)
    blogger_female = User(
        user_id=UUID("00000000-0000-0000-0000-000000000832"),
        telegram_id="832",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_female",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_female)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_female.user_id,
            instagram_url="https://instagram.com/female",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            blogger_gender=BloggerGender.FEMALE,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_min_publications_includes_above() -> None:
    """min_publications: blogger with enough media_count from stats included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    stats_repo = InMemoryInstagramStatsRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000840"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000841"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_publications=10,
        max_publications=100,
    )
    await order_repo.save(order)
    blogger_ok = User(
        user_id=UUID("00000000-0000-0000-0000-000000000842"),
        telegram_id="842",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ok)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ok.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    await stats_repo.save(
        InstagramStats(
            user_id=blogger_ok.user_id,
            raw_response={},
            fetched_at=datetime.now(timezone.utc),
            followers_count=5000,
            media_count=50,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        instagram_stats_repo=stats_repo,
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ok.user_id


@pytest.mark.asyncio
async def test_dispatch_age_filter_excludes_no_birth_date() -> None:
    """Order min_age: blogger with no birth_date excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000813"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000814"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_age=20,
    )
    await order_repo.save(order)
    blogger_no_birth = User(
        user_id=UUID("00000000-0000-0000-0000-000000000815"),
        telegram_id="815",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_nobirth",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_no_birth)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_no_birth.user_id,
            instagram_url="https://instagram.com/nobirth",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            birth_date=None,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_age_filter_excludes_below_min() -> None:
    """Order min_age: blogger younger than min excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000816"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000817"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_age=30,
    )
    await order_repo.save(order)
    blogger_young = User(
        user_id=UUID("00000000-0000-0000-0000-000000000818"),
        telegram_id="818",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_young",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_young)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_young.user_id,
            instagram_url="https://instagram.com/young",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            birth_date=date(2005, 1, 1),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_min_publications_excludes_below() -> None:
    """Order min_publications: blogger with fewer publications excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000843"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000844"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_publications=50,
    )
    await order_repo.save(order)
    blogger_low = User(
        user_id=UUID("00000000-0000-0000-0000-000000000845"),
        telegram_id="845",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_low",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_low)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_low.user_id,
            instagram_url="https://instagram.com/low",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_max_publications_excludes_above() -> None:
    """Order max_publications: blogger with more publications excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000846"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000847"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        max_publications=20,
    )
    await order_repo.save(order)
    blogger_high = User(
        user_id=UUID("00000000-0000-0000-0000-000000000848"),
        telegram_id="848",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_high",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_high)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_high.user_id,
            instagram_url="https://instagram.com/high",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_min_publications_excludes_none_media_count() -> None:
    """Order min_publications: blogger with no media_count excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000853"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000854"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_publications=5,
    )
    await order_repo.save(order)
    blogger_no_media = User(
        user_id=UUID("00000000-0000-0000-0000-000000000855"),
        telegram_id="855",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_nomedia",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_no_media)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_no_media.user_id,
            instagram_url="https://instagram.com/nomedia",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_gender_filter_excludes_no_gender() -> None:
    """Order required_blogger_gender: blogger with no gender excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000833"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000834"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        required_blogger_gender=BloggerGender.MALE,
    )
    await order_repo.save(order)
    blogger_no_gender = User(
        user_id=UUID("00000000-0000-0000-0000-000000000835"),
        telegram_id="835",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_nogender",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_no_gender)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_no_gender.user_id,
            instagram_url="https://instagram.com/nogender",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            blogger_gender=None,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_uses_instagram_stats_when_repo_provided() -> None:
    """With instagram_stats_repo, followers/media come from instagram_stats."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    stats_repo = InMemoryInstagramStatsRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000850"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000851"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_followers=500,
        max_followers=5000,
    )
    await order_repo.save(order)
    blogger_ok = User(
        user_id=UUID("00000000-0000-0000-0000-000000000852"),
        telegram_id="852",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ok",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ok)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ok.user_id,
            instagram_url="https://instagram.com/ok",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
            instagram_followers_count=100,
        )
    )
    await stats_repo.save(
        InstagramStats(
            user_id=blogger_ok.user_id,
            raw_response={},
            fetched_at=datetime.now(timezone.utc),
            followers_count=2000,
            media_count=10,
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        instagram_stats_repo=stats_repo,
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ok.user_id


@pytest.mark.asyncio
async def test_dispatch_filter_by_price_excludes_out_of_range() -> None:
    """filter_by_price + delta: creators outside range excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000901"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000902"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_price=True,
        price_filter_delta=200.0,
    )
    await order_repo.save(order)
    blogger_expensive = User(
        user_id=UUID("00000000-0000-0000-0000-000000000903"),
        telegram_id="903",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_expensive",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_expensive)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_expensive.user_id,
            instagram_url="https://instagram.com/expensive",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=2000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_filter_by_price_includes_in_range() -> None:
    """filter_by_price + delta: creators inside range included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000911"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000912"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_price=True,
        price_filter_delta=200.0,
    )
    await order_repo.save(order)
    blogger_in_range = User(
        user_id=UUID("00000000-0000-0000-0000-000000000913"),
        telegram_id="913",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_in_range",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_in_range)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_in_range.user_id,
            instagram_url="https://instagram.com/in_range",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_in_range.user_id


@pytest.mark.asyncio
async def test_dispatch_filter_by_price_no_delta_skips_filter() -> None:
    """filter_by_price with delta=None: price filter not applied."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000915"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000916"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_price=True,
        price_filter_delta=None,
    )
    await order_repo.save(order)
    blogger_any_price = User(
        user_id=UUID("00000000-0000-0000-0000-000000000917"),
        telegram_id="917",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_any",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_any_price)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_any_price.user_id,
            instagram_url="https://instagram.com/any",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=5000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_any_price.user_id


@pytest.mark.asyncio
async def test_dispatch_filter_by_placement_excludes_mismatch() -> None:
    """filter_by_placement + UGC_PLUS_PLACEMENT: UGC_ONLY creators excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000921"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000922"),
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_placement=True,
    )
    await order_repo.save(order)
    blogger_ugc_only = User(
        user_id=UUID("00000000-0000-0000-0000-000000000923"),
        telegram_id="923",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ugc_only",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ugc_only)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ugc_only.user_id,
            instagram_url="https://instagram.com/ugc_only",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_filter_by_placement_includes_match() -> None:
    """filter_by_placement + UGC_PLUS_PLACEMENT: ADS_IN_ACCOUNT included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000931"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000932"),
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_placement=True,
    )
    await order_repo.save(order)
    blogger_placement = User(
        user_id=UUID("00000000-0000-0000-0000-000000000933"),
        telegram_id="933",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_placement",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_placement)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_placement.user_id,
            instagram_url="https://instagram.com/placement",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.ADS_IN_ACCOUNT,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_placement.user_id


@pytest.mark.asyncio
async def test_dispatch_filter_by_barter_excludes_no_barter() -> None:
    """filter_by_barter=True: creators with barter=False excluded."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000941"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000942"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_barter=True,
    )
    await order_repo.save(order)
    blogger_no_barter = User(
        user_id=UUID("00000000-0000-0000-0000-000000000943"),
        telegram_id="943",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_no_barter",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_no_barter)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_no_barter.user_id,
            instagram_url="https://instagram.com/no_barter",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert result == []


@pytest.mark.asyncio
async def test_dispatch_filter_by_barter_includes_barter() -> None:
    """When filter_by_barter is True, creators with barter=True are included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000951"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000952"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_barter=True,
    )
    await order_repo.save(order)
    blogger_barter = User(
        user_id=UUID("00000000-0000-0000-0000-000000000953"),
        telegram_id="953",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_barter",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_barter)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_barter.user_id,
            instagram_url="https://instagram.com/barter",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=True,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_barter.user_id


@pytest.mark.asyncio
async def test_count_eligible_bloggers_returns_count_for_new_order() -> None:
    """count_eligible_bloggers returns matching count for NEW order."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000991"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000992"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.NEW,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    await order_repo.save(order)
    blogger = User(
        user_id=UUID("00000000-0000-0000-0000-000000000993"),
        telegram_id="993",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger.user_id,
            instagram_url="https://instagram.com/b",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=500.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    count = await service.count_eligible_bloggers(order.order_id)
    assert count == 1

    # With explicit session (branch session is not None)
    count_with_session = await service.count_eligible_bloggers(
        order.order_id, session=object()
    )
    assert count_with_session == 1

    await order_repo.save(replace(order, geography="Весь мир"))
    assert await service.count_eligible_bloggers(order.order_id) == 1

    await order_repo.save(replace(order, geography="Казань"))
    with pytest.raises(OrderGeographyUnavailableError):
        await service.count_eligible_bloggers(order.order_id)

    await order_repo.save(
        replace(order, geography="Казань", status=OrderStatus.ACTIVE)
    )
    with pytest.raises(OrderGeographyUnavailableError):
        await service.dispatch(order.order_id)


@pytest.mark.asyncio
async def test_count_eligible_bloggers_returns_zero_when_order_not_found() -> (
    None
):
    """count_eligible_bloggers returns 0 for missing order."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    count = await service.count_eligible_bloggers(
        UUID("00000000-0000-0000-0000-000000000999")
    )
    assert count == 0


def test_profile_based_filters_none_with_filter_by_price_fails() -> None:
    """profile=None and filter_by_price=True with delta -> False."""
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000961"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000962"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_price=True,
        price_filter_delta=100.0,
    )
    criteria = _build_dispatch_criteria(order, has_instagram_stats_repo=False)
    assert _passes_profile_based_filters(None, order, criteria) is False


def test_profile_based_filters_none_with_filter_by_placement_fails() -> None:
    """profile=None and filter_by_placement=True -> False."""
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000960"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000962"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_placement=True,
    )
    criteria = _build_dispatch_criteria(order, has_instagram_stats_repo=False)
    assert _passes_profile_based_filters(None, order, criteria) is False


def test_profile_based_filters_none_with_filter_by_barter_fails() -> None:
    """profile=None and filter_by_barter=True -> False."""
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000965"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000962"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_barter=True,
    )
    criteria = _build_dispatch_criteria(order, has_instagram_stats_repo=False)
    assert _passes_profile_based_filters(None, order, criteria) is False


def test_profile_based_filters_none_with_min_age_fails() -> None:
    """profile=None and min_age set -> _passes_profile_based_filters False."""
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000971"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000972"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        min_age=18,
    )
    criteria = _build_dispatch_criteria(order, has_instagram_stats_repo=False)
    assert _passes_profile_based_filters(None, order, criteria) is False


@pytest.mark.asyncio
async def test_dispatch_filter_by_placement_ugc_only_includes_ugc_creator() -> (
    None
):
    """filter_by_placement + UGC_ONLY order: UGC_ONLY creators included."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    order = Order(
        order_id=UUID("00000000-0000-0000-0000-000000000981"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000000982"),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000.0,
        bloggers_needed=2,
        status=OrderStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        filter_by_placement=True,
    )
    await order_repo.save(order)
    blogger_ugc = User(
        user_id=UUID("00000000-0000-0000-0000-000000000983"),
        telegram_id="983",
        messenger_type=MessengerType.TELEGRAM,
        username="blogger_ugc",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(blogger_ugc)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_ugc.user_id,
            instagram_url="https://instagram.com/ugc",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=datetime.now(timezone.utc),
        )
    )
    service = OfferDispatchService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )
    result = await service.dispatch(order.order_id)
    assert len(result) == 1
    assert result[0].user_id == blogger_ugc.user_id


@pytest.mark.asyncio
async def test_record_skip_with_rejection_reason() -> None:
    """record_skip stores non-price reason and returns SkipResult."""

    order_id = UUID("00000000-0000-0000-0000-000000003001")
    blogger_id = UUID("00000000-0000-0000-0000-000000003002")

    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    await order_repo.save(
        Order(
            order_id=order_id,
            advertiser_id=UUID("00000000-0000-0000-0000-000000003003"),
            order_type=OrderType.UGC_ONLY,
            product_link="https://example.com",
            offer_text="Offer",
            barter_description=None,
            price=1500.0,
            bloggers_needed=1,
            status=OrderStatus.ACTIVE,
            created_at=datetime.now(timezone.utc),
            completed_at=None,
        )
    )

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.record_skip(
        order_id,
        blogger_id,
        rejection_reason=RejectionReason.WRONG_FORMAT,
    )

    assert isinstance(result, SkipResult)
    assert result.rejection_reason == RejectionReason.WRONG_FORMAT
    assert result.desired_price is None


@pytest.mark.asyncio
async def test_closed_order_counteroffer_queues_once() -> None:

    order_id = UUID("00000000-0000-0000-0000-000000003010")
    blogger_id = UUID("00000000-0000-0000-0000-000000003011")

    order_repo = InMemoryOrderRepository()
    offer_dispatch_repo = InMemoryOfferDispatchRepository()
    outbox = InMemoryOutboxRepository()

    await order_repo.save(
        Order(
            order_id=order_id,
            advertiser_id=UUID("00000000-0000-0000-0000-000000003013"),
            order_type=OrderType.UGC_ONLY,
            product_link="https://example.com",
            offer_text="Offer",
            barter_description=None,
            price=2000.0,
            bloggers_needed=1,
            status=OrderStatus.CLOSED,
            offer_reserve_until=datetime.now(timezone.utc)
            + timedelta(hours=72),
            created_at=datetime.now(timezone.utc),
            completed_at=None,
        )
    )
    await offer_dispatch_repo.record_sent(order_id, blogger_id)

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=order_repo,
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
        outbox_repo=outbox,
    )

    result = await service.record_skip(
        order_id,
        blogger_id,
        rejection_reason=RejectionReason.LOW_PRICE,
        desired_price=Decimal("3000.00"),
    )

    assert isinstance(result, SkipResult)
    assert result.rejection_reason == RejectionReason.LOW_PRICE
    assert result.desired_price == Decimal("3000.00")
    duplicate = await service.record_skip(
        order_id,
        blogger_id,
        RejectionReason.LOW_PRICE,
        Decimal("4000"),
        channel=MessengerType.MAX,
    )
    assert duplicate == SkipResult()
    [event] = await outbox.get_pending_events()
    assert event.event_type == COUNTEROFFER_SUBMITTED
    assert event.aggregate_id == str(order_id)
    assert event.payload == {
        "amount": "3000.00",
        "offer_price": "2000.0",
        "creator_id": str(blogger_id),
        "currency": "RUB",
    }


@pytest.mark.asyncio
async def test_record_skip_without_reason() -> None:
    """record_skip with no reason returns empty SkipResult (backward compat)."""

    order_id = UUID("00000000-0000-0000-0000-000000003020")
    blogger_id = UUID("00000000-0000-0000-0000-000000003021")

    offer_dispatch_repo = InMemoryOfferDispatchRepository()

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=offer_dispatch_repo,
        interaction_repo=InMemoryInteractionRepository(),
    )

    result = await service.record_skip(order_id, blogger_id)

    assert isinstance(result, SkipResult)
    assert result.rejection_reason is None
    assert result.desired_price is None


@pytest.mark.asyncio
async def test_get_order_price_bounds() -> None:
    """get_order_price_bounds returns (price, price*10) tuple."""

    order_id = UUID("00000000-0000-0000-0000-000000003030")
    order_repo = InMemoryOrderRepository()
    await order_repo.save(
        Order(
            order_id=order_id,
            advertiser_id=UUID("00000000-0000-0000-0000-000000003031"),
            order_type=OrderType.UGC_ONLY,
            product_link="https://example.com",
            offer_text="Offer",
            barter_description=None,
            price=500.0,
            bloggers_needed=1,
            status=OrderStatus.ACTIVE,
            created_at=datetime.now(timezone.utc),
            completed_at=None,
        )
    )

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=order_repo,
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )

    bounds = await service.get_order_price_bounds(order_id)
    assert bounds is not None
    assert bounds == (Decimal("500.0"), Decimal("5000.0"))


@pytest.mark.asyncio
async def test_get_order_price_bounds_not_found() -> None:
    """get_order_price_bounds returns None for missing order."""

    service = OfferDispatchService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        order_repo=InMemoryOrderRepository(),
        offer_dispatch_repo=InMemoryOfferDispatchRepository(),
        interaction_repo=InMemoryInteractionRepository(),
    )

    bounds = await service.get_order_price_bounds(
        UUID("00000000-0000-0000-0000-000000003040")
    )
    assert bounds is None
