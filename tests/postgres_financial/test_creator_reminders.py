"""Check real PostgreSQL locking, virtual archive and history cutover."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.helpers.financial_environment import isolated_financial_database
from ugc_bot import creator_reminder_scheduler as scheduler
from ugc_bot.admin.creator_base import creator_base_counts, creator_base_filter
from ugc_bot.application.notice_delivery_ports import DeliveryReceipt
from ugc_bot.domain.enums import (
    AudienceGender,
    AuditAction,
    MessengerType,
    UserStatus,
)
from ugc_bot.infrastructure.db.creator_reminders import REMINDERS
from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE
from ugc_bot.infrastructure.db.models import (
    AuditLogModel,
    BloggerProfileModel,
    InstagramVerificationCodeModel,
    UserModel,
)
from ugc_bot.infrastructure.db.repositories import creator_reminders as repo
from ugc_bot.infrastructure.db.session import (
    SessionTransactionManager,
    create_session_factory,
)


def creator(
    db,
    number,
    created,
    *,
    status=UserStatus.ACTIVE,
    agreed=None,
    confirmed=False,
    dual=False,
):
    uid = uuid4()
    db.execute(
        sa.insert(UserModel).values(
            user_id=uid,
            username="Example",
            status=status,
            messenger_type=MessengerType.MAX
            if dual
            else MessengerType.TELEGRAM,
            telegram_id=str(number),
            max_id=str(number) if dual else None,
            max_chat_id=str(number + 1000) if dual else None,
            created_at=created,
        )
    )
    db.execute(
        sa.insert(BloggerProfileModel).values(
            user_id=uid,
            instagram_url=f"https://instagram.com/demo_{uid.hex}",
            topics={},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=45,
            audience_geo="Москва",
            price=100,
            created_at=created,
            updated_at=created,
            agreement_confirmed_at=agreed,
            confirmed=confirmed,
        )
    )
    return uid


def sessions(engine):
    return create_session_factory(
        engine.url.render_as_string(hide_password=False), pool_size=3
    )


@pytest.mark.asyncio
async def test_migration_protects_old_drafts_and_saved_history_limits_sends(
    financial_pg_engine,
):
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0160_creator_reminders"
    )
    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    now = datetime.now(UTC)
    old = now - timedelta(days=100)
    with isolated_financial_database(
        url, target_revision=migration.down_revision
    ) as engine:
        with engine.begin() as db:
            two = creator(db, 101, old)
            one = creator(db, 102, old)
            fresh = creator(db, 103, old)
            completed = creator(db, 104, old, agreed=now, confirmed=True)
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
                # Eligibility now reads visits added in 0162.
                links = import_module(
                    "ugc_bot.infrastructure.db.migrations.versions.0162_offer_links"
                )
                links.upgrade()
                # Current funnel also groups accounts by their first entry.
                import_module(
                    "ugc_bot.infrastructure.db.migrations.versions.0174_registration_source"
                ).upgrade()
            assert set(db.scalars(sa.select(REMINDERS.c.user_id))) == {
                one,
                two,
                fresh,
            }
        factory = sessions(engine)
        try:
            async with factory.begin() as db:
                assert not await repo.candidates(
                    db, now + timedelta(days=2), True
                )
                # Simulate the persisted history of a restored database.
                h = REMINDERS.c
                first = now - timedelta(days=6)
                await db.execute(
                    REMINDERS.update()
                    .where(h.user_id.in_([fresh, one, two]))
                    .values(history_pending=False, started_at=now)
                )
                await db.execute(
                    REMINDERS.update()
                    .where(h.user_id.in_([one, two]))
                    .values(first_at=first, first_state="accepted")
                )
                await db.execute(
                    REMINDERS.update()
                    .where(h.user_id == two)
                    .values(second_at=now, second_state="accepted")
                )
                await db.execute(
                    REMINDERS.insert().values(
                        user_id=completed,
                        started_at=now,
                        first_at=first,
                        first_state="accepted",
                    )
                )
                counts = await creator_base_counts(
                    db, "all", ZoneInfo("Europe/Moscow")
                )
                assert counts["reminded"] == 3
                assert counts["registered_after_reminder"] == 1
                assert not await repo.candidates(db, now, True)
                assert [
                    r.user_id
                    for r in await repo.candidates(
                        db, now + timedelta(days=1), True
                    )
                ] == [fresh]
                assert {
                    r.user_id
                    for r in await repo.candidates(
                        db, now + timedelta(days=5), True
                    )
                } == {fresh, one}
                assert (
                    await repo.reserve(db, two, now + timedelta(days=6), True)
                    is None
                )
                assert (
                    await db.execute(
                        sa.select(h.first_at, h.second_at).where(
                            h.user_id == two
                        )
                    )
                ).one() == (first, now)
        finally:
            await factory.kw["bind"].dispose()
        with engine.begin() as db:
            with Operations.context(MigrationContext.configure(db)):
                links.downgrade()
                migration.downgrade()
            assert (
                db.scalar(
                    sa.select(sa.func.count()).select_from(BloggerProfileModel)
                )
                == 4
            )


@pytest.mark.asyncio
async def test_cadence_recheck_concurrency_and_channels(financial_pg_engine):
    at = datetime.now(UTC)
    first = at + timedelta(days=1)
    fifth = at + timedelta(days=5)
    with financial_pg_engine.begin() as db:
        uid = creator(db, 201, at, dual=True)
        changed = creator(db, 202, at)
        blocked = creator(db, 203, at)
        unknown = creator(db, 204, at)
        withdrawn = creator(db, 205, at)
        creator(db, 206, at, status=UserStatus.BOT_BLOCKED)
        creator(db, 207, at, agreed=at, confirmed=True)
        db.execute(
            LEGAL_EVIDENCE.insert().values(
                id=uuid4(),
                subject_id=withdrawn,
                kind="registration",
                version="v1",
                channel="telegram",
                recorded_at=at,
                withdrawn_at=at,
            )
        )
        db.execute(
            sa.insert(AuditLogModel).values(
                entity_type="bot_unavailable",
                entity_id=blocked,
                action=AuditAction.CREATE,
                changed_at=at,
                new_values={"platform": "telegram", "telegram_id": "203"},
            )
        )
    factory = sessions(financial_pg_engine)

    async def claim():
        async with factory.begin() as db:
            return await repo.reserve(db, uid, first, True)

    try:
        async with factory.begin() as db:
            assert not await repo.candidates(
                db, first - timedelta(seconds=1), True
            )
            rows = await repo.candidates(db, first, True)
            assert {r.user_id for r in rows} == {uid, changed, unknown}
            assert not await repo.candidates(db, first, True, frozenset())
            fallback = await repo.candidates(db, first, False)
            assert all(row.channel == "telegram" for row in fallback)
            await db.execute(
                sa.update(BloggerProfileModel)
                .where(BloggerProfileModel.user_id == changed)
                .values(confirmed=True, agreement_confirmed_at=first)
            )
            assert await repo.reserve(db, changed, first, True) is None
            lost = await repo.reserve(db, unknown, first, True)
            await repo.finish(db, lost, "unknown")
        reservations = await asyncio.gather(claim(), claim())
        assert reservations.count(None) == 1
        item = next(r for r in reservations if r)
        assert (
            item.channel == "max"
            and item.address == "1201"
            and not item.instagram
        )
        async with factory.begin() as db:
            assert await repo.reserve(db, uid, fifth, True) is None
            await repo.finish(db, item, "accepted")
            await db.execute(
                sa.update(BloggerProfileModel)
                .where(BloggerProfileModel.user_id == uid)
                .values(agreement_confirmed_at=first)
            )
            assert not await repo.candidates(
                db, fifth - timedelta(seconds=1), True
            )
            assert [
                r.user_id for r in await repo.candidates(db, fifth, True)
            ] == [uid]
            second = await repo.reserve(db, uid, fifth, False)
            assert (
                second.second
                and second.instagram
                and second.channel == "telegram"
            )
            await repo.finish(db, second, "accepted")
            assert not await repo.candidates(
                db, fifth + timedelta(days=7), True
            )
    finally:
        await factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_archive_reentry_and_dashboard_conversion(financial_pg_engine):
    now = datetime.now(UTC)
    old = now - timedelta(days=31)
    zone = ZoneInfo("Europe/Moscow")
    with financial_pg_engine.begin() as db:
        uid = creator(db, 301, old, agreed=old)
        db.execute(
            REMINDERS.insert().values(
                user_id=uid,
                started_at=old,
                first_state="accepted",
                first_at=old + timedelta(days=1),
                second_state="accepted",
                second_at=old + timedelta(days=5),
            )
        )
    factory = sessions(financial_pg_engine)
    async with factory.begin() as db:

        async def included(segment):
            return bool(
                await db.scalar(
                    sa.select(UserModel.user_id)
                    .join(
                        BloggerProfileModel,
                        BloggerProfileModel.user_id == UserModel.user_id,
                    )
                    .where(
                        UserModel.user_id == uid,
                        creator_base_filter(segment, "all", zone),
                    )
                )
            )

        assert await included("archived_registration")
        assert await included("funnel_archived")
        assert not await included("no_instagram")
        assert not await included("funnel_no_instagram")
        before = await creator_base_counts(db, "all", zone)
        await db.execute(
            sa.insert(InstagramVerificationCodeModel).values(
                user_id=uid,
                code="example",
                created_at=now,
                expires_at=now + timedelta(minutes=10),
            )
        )
        assert await included("no_instagram")
        assert not await included("archived_registration")
        assert (
            await repo.reserve(db, uid, now + timedelta(days=2), True) is None
        )
        await db.execute(
            sa.update(BloggerProfileModel)
            .where(BloggerProfileModel.user_id == uid)
            .values(confirmed=True)
        )
        from ugc_bot.infrastructure.db.messenger_attribution import (
            REGISTRATION_CHANNELS,
        )

        await db.execute(
            REGISTRATION_CHANNELS.insert().values(
                user_id=uid, channel="telegram", completed_at=now
            )
        )
        after = await creator_base_counts(db, "all", zone)
        assert (
            after["archived_registration"]
            == before["archived_registration"] - 1
        )
        assert (
            after["registered_after_reminder"]
            == before["registered_after_reminder"] + 1
        )
        assert after["reminded"] == before["reminded"]
        assert await included("registered_after_reminder")
    await factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_scheduler_stops_after_completion(
    financial_pg_engine, monkeypatch
):
    now = datetime.now(UTC).replace(hour=9)
    with financial_pg_engine.begin() as db:
        uid = creator(db, 401, now - timedelta(days=2))
    factory = sessions(financial_pg_engine)
    tm = SessionTransactionManager(factory)
    config = SimpleNamespace(
        max_bot=None,
        role_reminder=SimpleNamespace(
            creator_registration_reminders_enabled=True,
            creator_registration_reminders_pilot=frozenset({uid}),
        ),
        market=SimpleNamespace(support_contact=""),
    )
    transport = SimpleNamespace(
        send=AsyncMock(return_value=DeliveryReceipt("telegram", "ok"))
    )
    monkeypatch.setattr(
        scheduler, "datetime", SimpleNamespace(now=lambda zone: now)
    )
    monkeypatch.setattr(scheduler.asyncio, "sleep", AsyncMock())
    await scheduler.run_once(config, tm, transport)
    await scheduler.run_once(config, tm, transport)
    transport.send.assert_awaited_once()
    assert [c.args[0].address for c in transport.send.await_args_list].count(
        "401"
    ) == 1
    async with factory.begin() as db:
        await db.execute(
            sa.update(BloggerProfileModel)
            .where(BloggerProfileModel.user_id == uid)
            .values(confirmed=True, agreement_confirmed_at=now)
        )
    now += timedelta(days=6)
    await scheduler.run_once(config, tm, transport)
    assert [c.args[0].address for c in transport.send.await_args_list].count(
        "401"
    ) == 1
    await factory.kw["bind"].dispose()


def test_visit_migration_preserves_history_and_guards_downgrade(
    financial_pg_engine,
):
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0165_invite_reminders"
    )
    now = datetime.now(UTC)
    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    with (
        isolated_financial_database(url) as engine,
        engine.begin() as db,
        Operations.context(MigrationContext.configure(db)),
    ):
        uid = creator(db, 801, now)
        db.execute(
            REMINDERS.insert().values(
                user_id=uid,
                started_at=now,
                first_at=now,
                first_state="accepted",
            )
        )
        migration.downgrade()
        migration.upgrade()
        migration.upgrade()
        db.execute(
            sa.delete(BloggerProfileModel).where(
                BloggerProfileModel.user_id == uid
            )
        )
        assert (
            db.scalar(
                sa.select(REMINDERS.c.first_state).where(
                    REMINDERS.c.user_id == uid
                )
            )
            == "accepted"
        )
        with pytest.raises(RuntimeError, match="Preserve reminder"):
            migration.downgrade()
        db.execute(sa.delete(UserModel).where(UserModel.user_id == uid))
        assert not db.scalar(sa.select(REMINDERS.c.user_id))
