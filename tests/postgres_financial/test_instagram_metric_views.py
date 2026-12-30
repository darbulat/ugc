"""One set of recorded observations across matching and user-facing reads."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from tests.postgres_financial.test_instagram_discovery_pg import (
    NOW,
    D,
    H,
    P,
    S,
    async_sessions,
    seed,
)
from ugc_bot.admin.dashboard_service import AdminDashboardService
from ugc_bot.admin.invite_directory import search_people, selected_person
from ugc_bot.admin.order_summary import DelayThresholds
from ugc_bot.application.services.social_account_service import (
    SocialAccountService,
)
from ugc_bot.container.repository_factory import build_repos
from ugc_bot.container.service_factory import build_offer_dispatch_service
from ugc_bot.domain.entities import Order
from ugc_bot.domain.enums import OrderStatus, OrderType
from ugc_bot.domain.social import SocialPlatform
from ugc_bot.infrastructure.db.repositories.partner_view import _members


@pytest.fixture
def snapshot(financial_pg_engine):
    context = uuid4().hex
    owner = seed(financial_pg_engine, context)
    handle = "c" + owner.hex[:20]
    with financial_pg_engine.begin() as conn:
        conn.execute(
            S.__table__.insert().values(
                user_id=owner,
                instagram_username=handle,
                full_name="Original Creator",
                followers_count=999,
                media_count=70,
                raw_response={},
                fetched_at=NOW + timedelta(days=5),
                provider="scrapecreators",
            )
        )
        conn.execute(
            D.insert().values(
                user_id=owner,
                identity_context=context,
                observed_meta_id=owner.hex,
                username=handle.upper(),
                observed_at=NOW,
                followers_count=200,
                followers_observed_at=NOW,
                media_count=0,
                media_observed_at=NOW,
                details={
                    "name": {
                        "value": "Meta Creator",
                        "observed_at": NOW.isoformat(),
                    }
                },
                attempt_id=uuid4(),
                attempt_meta_id=owner.hex,
                attempt_profile_url=handle,
                attempted_at=NOW + timedelta(days=1),
                next_attempt_at=NOW + timedelta(days=2),
                last_outcome="unavailable",
            )
        )
    return owner, context


@pytest.mark.asyncio
async def test_graph_followers_keep_archived_media_without_discovery(
    financial_pg_engine, snapshot
):
    owner, context = snapshot
    table = S.__table__
    history = table.select().where(S.user_id == owner)
    with financial_pg_engine.begin() as conn:
        conn.execute(D.delete().where(D.c.user_id == owner))
        conn.execute(
            table.update()
            .where(S.user_id == owner)
            .values(raw_response={"data": {"media_count": 70}}, avg_likes=42)
        )
        before = conn.execute(history).mappings().one()

    engine, sessions = async_sessions(financial_pg_engine)
    reader = build_repos(sessions, instagram_identity_context=context)[
        "instagram_stats_repo"
    ]
    try:
        counts = (await reader.get_audience_counts([owner]))[owner]
        assert counts.followers_source == "instagram_graph_api"
        assert (counts.followers_count, counts.media_count) == (110, 70)
        with financial_pg_engine.connect() as conn:
            assert conn.execute(history).mappings().one() == before
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_same_meta_observation_across_matching_and_cabinets(
    financial_pg_engine, snapshot
):
    owner, context = snapshot
    engine, sessions = async_sessions(financial_pg_engine)
    repos = build_repos(sessions, instagram_identity_context=context)
    reader = repos["instagram_stats_repo"]
    try:
        counts = (await reader.get_audience_counts([owner]))[owner]
        assert (counts.followers_count, counts.media_count) == (200, 0)
        assert counts.followers_observed_at == NOW
        service = SocialAccountService(
            repos["social_account_repo"],
            repos["blogger_repo"],
            instagram_stats_repo=reader,
        )
        account = (await service.list_accounts(owner))[0]
        assert (account.followers_count, account.metrics_fetched_at) == (
            200,
            NOW,
        )
        assert account.metrics_source == "meta_business_discovery"
        async with sessions() as db:
            row = dict(
                user_id=owner,
                creator_id=owner,
                client_id=None,
                is_manager=False,
                instagram_user_id=owner.hex,
                instagram_url=account.url,
                confirmed=True,
                created_at=NOW,
                status="active",
                username="test",
                telegram=None,
            )
            partner = (await _members(db, [row], context))[0]["socials"][0]
            assert partner["followers_count"] == 200
            assert partner["metrics_fetched_at"] == NOW
        admin = AdminDashboardService(
            sessions,
            "UTC",
            DelayThresholds(1, 2, 3, 4),
            metrics_context=context,
        )
        page = await admin.list_creators(
            "all",
            False,
            False,
            q=owner.hex,
            platform=SocialPlatform.INSTAGRAM,
            platform_followers_min=200,
            sort="followers",
        )
        assert page["total"] == 1
        assert page["items"][0]["instagram_followers_count"] == 200
        assert page["items"][0]["audience"]["observed_at"] == NOW
        assert (await admin.get_user_card(owner))["blogger_profile"][
            "followers"
        ] == 200
        with Session(financial_pg_engine) as db:
            order = SimpleNamespace(advertiser_id=uuid4())
            for query in ("Meta Creator", "Original Creator"):
                result = search_people(db, order, "creator", query, context)
                assert any(
                    x["id"] == str(owner) and x["name"] == "Meta Creator"
                    for x in result["results"]
                )
            assert selected_person(db, owner, context)["name"] == "Meta Creator"
            assert db.get(P, owner).instagram_followers_count == 110
            assert db.get(S, owner).media_count == 70
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_metrics_use_independent_dates_and_reject_previous_identity(
    financial_pg_engine, snapshot
):
    owner, context = snapshot
    engine, sessions = async_sessions(financial_pg_engine)
    reader = build_repos(sessions, instagram_identity_context=context)[
        "instagram_stats_repo"
    ]
    try:
        with financial_pg_engine.begin() as conn:
            conn.execute(
                D.update()
                .where(D.c.user_id == owner)
                .values(
                    followers_observed_at=NOW - timedelta(days=2),
                    media_count=None,
                    media_observed_at=None,
                    details={},
                )
            )
        counts = (await reader.get_audience_counts([owner]))[owner]
        assert (counts.followers_count, counts.media_count) == (110, 70)
        assert counts.followers_observed_at == NOW - timedelta(hours=1)
        with Session(financial_pg_engine) as db:
            assert (
                selected_person(db, owner, context)["name"]
                == "Original Creator"
            )
        with financial_pg_engine.begin() as conn:
            conn.execute(
                H.update()
                .where(H.c.user_id == owner)
                .values(identity_since=NOW + timedelta(minutes=1))
            )
            conn.execute(
                D.update()
                .where(D.c.user_id == owner)
                .values(
                    details={
                        "name": {
                            "value": "Previous",
                            "observed_at": NOW.isoformat(),
                        }
                    },
                    observed_at=NOW + timedelta(hours=1),
                )
            )
        assert await reader.get_audience_counts([owner]) == {}
        with Session(financial_pg_engine) as db:
            assert selected_person(db, owner, context)["name"] == "creator"
            assert db.get(S, owner).full_name == "Original Creator"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_dispatch_filters_on_same_snapshot_and_relink(
    financial_pg_engine, snapshot
):
    owner, context = snapshot
    engine, sessions = async_sessions(financial_pg_engine)
    order = Order(
        order_id=uuid4(),
        advertiser_id=uuid4(),
        order_type=OrderType.UGC_ONLY,
        product_link="https://example.com",
        offer_text="Offer",
        barter_description=None,
        price=1000,
        bloggers_needed=1,
        status=OrderStatus.ACTIVE,
        created_at=NOW,
        min_followers=150,
        max_publications=0,
    )

    async def candidates(enabled):
        repos = build_repos(
            sessions,
            instagram_identity_context=context,
            discovery_metrics_enabled=enabled,
        )
        service = build_offer_dispatch_service(repos, None)
        async with sessions() as db:
            users = await service._collect_eligible_users(
                order, [owner], frozenset(), frozenset(), db
            )
            return [u.user_id for u in users]

    try:
        # The old bot only sees 110 followers and 70 publications.
        assert await candidates(False) == []
        assert await candidates(True) == [owner]
        with financial_pg_engine.begin() as conn:
            conn.execute(
                H.update()
                .where(H.c.user_id == owner)
                .values(identity_since=NOW + timedelta(minutes=1))
            )
        order = replace(order, min_followers=1, max_publications=None)
        assert await candidates(True) == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("days,expected", [(1, 105), (20, 95), (21, 95)])
async def test_matching_uses_latest_valid_measurement_per_metric(
    financial_pg_engine, snapshot, days, expected
):
    owner, context = snapshot
    observed = NOW - timedelta(days=days)
    with financial_pg_engine.begin() as conn:
        conn.execute(
            H.update()
            .where(H.c.user_id == owner)
            .values(
                identity_since=NOW - timedelta(days=30),
                metrics_observed_at=observed,
            )
        )
        conn.execute(
            D.update()
            .where(D.c.user_id == owner)
            .values(
                media_count=95,
                media_observed_at=NOW - timedelta(days=20),
                followers_count=95,
                followers_observed_at=NOW - timedelta(days=20),
            )
        )
        conn.execute(
            P.__table__.update()
            .where(P.user_id == owner)
            .values(instagram_stats_fetched_at=NOW - timedelta(days=25))
        )
        conn.execute(
            S.__table__.update()
            .where(S.user_id == owner)
            .values(media_count=105, followers_count=105, fetched_at=NOW)
        )
    engine, sessions = async_sessions(financial_pg_engine)
    reader = build_repos(sessions, instagram_identity_context=context)[
        "instagram_stats_repo"
    ]
    try:
        counts = (await reader.get_audience_counts([owner]))[owner]
        assert counts.media_count == counts.followers_count == expected
        if expected == 105:
            assert counts.followers_source == "scrapecreators"
            assert counts.followers_observed_at == observed
        else:
            assert counts.followers_source == "meta_business_discovery"
            assert counts.followers_observed_at == NOW - timedelta(days=20)
        # A newer Graph reading must only replace the follower count.
        with financial_pg_engine.begin() as conn:
            conn.execute(
                P.__table__.update()
                .where(P.user_id == owner)
                .values(
                    instagram_stats_fetched_at=NOW, instagram_followers_count=0
                )
            )
        counts = (await reader.get_audience_counts([owner]))[owner]
        assert (counts.followers_count, counts.media_count) == (0, expected)
        assert counts.followers_observed_at == NOW
    finally:
        await engine.dispose()
