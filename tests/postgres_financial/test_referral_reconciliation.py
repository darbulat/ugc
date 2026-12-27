from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from ugc_bot.domain.enums import (
    InteractionStatus,
    MessengerType,
    OrderStatus,
    OrderType,
    PaymentStatus,
    UserStatus,
)
from ugc_bot.infrastructure.db.models import (
    InteractionModel,
    OrderModel,
    PaymentModel,
    ReferralIncomeEntryModel,
    UserModel,
    UserReferralBindingModel,
)
from ugc_bot.infrastructure.db.repositories.referrals import (
    SqlAlchemyReferralIncomeEntryRepository,
)


def income(order, referrer, referred):
    return ReferralIncomeEntryModel(
        entry_id=uuid4(),
        order_id=order,
        referrer_user_id=referrer,
        referred_user_id=referred,
        income_type="creator",
        currency="RUB",
        platform_revenue=Decimal("1000"),
        commission_rate=Decimal("0.10"),
        commission_amount=Decimal("100"),
    )


async def seed(factory):
    referrer, creator1, creator2, advertiser, order = [
        uuid4() for _ in range(5)
    ]
    now = datetime.now(timezone.utc)
    async with factory.begin() as session:
        for user_id in [referrer, creator1, creator2, advertiser]:
            session.add(
                UserModel(
                    user_id=user_id,
                    messenger_type=MessengerType.TELEGRAM,
                    username="synthetic",
                    status=UserStatus.ACTIVE,
                    issue_count=0,
                    created_at=now,
                )
            )
        await session.flush()
        session.add(
            OrderModel(
                order_id=order,
                advertiser_id=advertiser,
                order_type=OrderType.UGC_ONLY,
                product_link="https://example.test",
                offer_text="test",
                price=1000,
                bloggers_needed=2,
                completed_at=now,
                status=OrderStatus.CLOSED,
                created_at=now,
            )
        )
        await session.flush()
        session.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=order,
                provider="yookassa_telegram",
                status=PaymentStatus.PAID,
                amount=1000,
                currency="RUB",
                external_id=uuid4().hex,
                created_at=now,
            )
        )
        for creator in [creator1, creator2]:
            session.add(
                UserReferralBindingModel(
                    referrer_user_id=referrer,
                    referred_user_id=creator,
                    created_at=now,
                )
            )
            session.add(
                InteractionModel(
                    interaction_id=uuid4(),
                    order_id=order,
                    blogger_id=creator,
                    advertiser_id=advertiser,
                    status=InteractionStatus.OK,
                    postpone_count=0,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.add(income(order, referrer, creator1))
    return referrer, creator1, creator2, advertiser, order


@pytest.mark.asyncio
async def test_second_creator_income_is_still_missing(legacy_pg):
    from ugc_bot.infrastructure.db.audit import register_audit_listener

    register_audit_listener()
    _, factory = legacy_pg
    _, _, creator2, _, order = await seed(factory)
    missing = await SqlAlchemyReferralIncomeEntryRepository(
        factory
    ).find_missing_creator_income()
    assert [(row.order_id, row.referred_user_id) for row in missing] == [
        (order, creator2)
    ]


@pytest.mark.asyncio
async def test_reassignment_cannot_reopen_creator_or_client_income(legacy_pg):
    from sqlalchemy import update

    _, factory = legacy_pg
    first, creator, other, client, order = await seed(factory)
    repo = SqlAlchemyReferralIncomeEntryRepository(factory)
    async with factory.begin() as db:
        client_income = income(order, first, client)
        client_income.income_type = "advertiser"
        db.add(client_income)
        db.add(
            UserReferralBindingModel(
                referrer_user_id=first, referred_user_id=client
            )
        )
        await db.flush()
        await db.execute(
            update(UserReferralBindingModel)
            .where(
                UserReferralBindingModel.referred_user_id.in_([creator, client])
            )
            .values(referrer_user_id=other)
        )

    missing = await repo.find_missing_creator_income()
    assert [row.referred_user_id for row in missing] == [other]
    assert not await repo.find_missing_advertiser_income()
    assert await repo.has_accrual(order, creator, "creator")
    assert await repo.has_accrual(order, client, "advertiser")

    # A worker may have selected the same job before the correction.
    async with factory.begin() as db:
        for referred, side in [(creator, "creator"), (client, "advertiser")]:
            replay = income(order, other, referred)
            replay.income_type = side
            replay.created_at = datetime.now(timezone.utc)
            await repo.save(replay, session=db)
    assert await repo.get_totals_by_currency(first) == {"RUB": Decimal(200)}
    assert await repo.get_totals_by_currency(other) == {}


@pytest.mark.asyncio
async def test_concurrent_replays_keep_one_credit_per_user_and_side(legacy_pg):
    import asyncio

    _, factory = legacy_pg
    first, creator, other, client, order = await seed(factory)
    repo = SqlAlchemyReferralIncomeEntryRepository(factory)

    async def record(partner):
        row = income(order, partner, other)
        row.created_at = datetime.now(timezone.utc)
        async with factory.begin() as db:
            await repo.save(row, session=db)

    await asyncio.gather(record(first), record(creator))
    totals = [
        await repo.get_totals_by_currency(uid) for uid in (first, creator)
    ]
    assert sum(t.get("RUB", 0) for t in totals) == 200
    assert not await repo.find_missing_creator_income()


@pytest.mark.asyncio
async def test_pending_overlap_hidden_without_deleting_history(
    financial_pg_engine,
):
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.postgres_financial.test_creator_social import seed_user
    from ugc_bot.infrastructure.db.models import UserReferralPendingModel
    from ugc_bot.infrastructure.db.repositories.referrals import (
        SqlAlchemyUserReferralPendingRepository,
    )

    table = UserReferralPendingModel.__table__
    with financial_pg_engine.begin() as conn:
        first, creator, client = [seed_user(conn) for _ in range(3)]
        for uid in [creator, client]:
            conn.execute(
                table.insert().values(user_id=uid, referrer_user_id=first)
            )
        conn.execute(
            UserReferralBindingModel.__table__.insert().values(
                referred_user_id=creator, referrer_user_id=first
            )
        )
    engine = create_async_engine(financial_pg_engine.url)
    try:
        pending = SqlAlchemyUserReferralPendingRepository(
            async_sessionmaker(engine)
        )
        assert await pending.get_by_user(creator) is None
        assert await pending.count_by_referrer(first) == 1
        assert [
            r.user_id for r in await pending.list_by_referrer(first, limit=1)
        ] == [client]
    finally:
        await engine.dispose()
    with financial_pg_engine.connect() as conn:
        assert (
            conn.scalar(
                select(func.count())
                .select_from(table)
                .where(table.c.referrer_user_id == first)
            )
            == 2
        )


@pytest.mark.asyncio
async def test_new_postgres_writes_reject_self_referrals_and_second_pending(
    legacy_pg,
):
    from sqlalchemy.exc import IntegrityError

    from ugc_bot.infrastructure.db.models import UserReferralPendingModel

    _, factory = legacy_pg
    first, creator, _, client, order = await seed(factory)
    async with factory.begin() as db:
        db.add(UserReferralPendingModel(user_id=client, referrer_user_id=first))
        await db.flush()
        for row, constraint in [
            (
                UserReferralPendingModel(user_id=first, referrer_user_id=first),
                "ck_pending_not_self",
            ),
            (
                UserReferralPendingModel(
                    user_id=client, referrer_user_id=creator
                ),
                "uq_pending_first_invite",
            ),
            (income(order, client, client), "ck_income_not_self"),
        ]:
            with pytest.raises(IntegrityError, match=constraint):
                async with db.begin_nested():
                    db.add(row)


@pytest.mark.asyncio
async def test_rollout_keeps_old_money_and_excludes_self_from_both_sides(
    legacy_pg,
):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, select, update

    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0169_referral_integrity"
    )
    engine, factory = legacy_pg
    first, _, creator, client, _ = await seed(factory)
    repo = SqlAlchemyReferralIncomeEntryRepository(factory)

    def simulate_rollout(conn):
        table = ReferralIncomeEntryModel.__table__
        original = conn.execute(select(table)).all()
        assert len(original) == 1
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            conn.execute(
                update(UserReferralBindingModel)
                .where(UserReferralBindingModel.referred_user_id == creator)
                .values(referrer_user_id=creator)
            )
            conn.execute(
                UserReferralBindingModel.__table__.insert().values(
                    referrer_user_id=client, referred_user_id=client
                )
            )
            migration.upgrade()
            migration.downgrade()
            # The ORM fixture already had this key before 0169 ran.
            assert any(
                item["name"] == "uq_first_referral_binding"
                for item in inspect(conn).get_unique_constraints(
                    "user_referral_bindings"
                )
            )
            migration.upgrade()
        assert conn.execute(select(table)).all() == original

    async with engine.begin() as conn:
        await conn.run_sync(simulate_rollout)
    assert not await repo.find_missing_creator_income()
    assert not await repo.find_missing_advertiser_income()
    assert await repo.get_totals_by_currency(first) == {"RUB": Decimal(100)}


@pytest.mark.asyncio
async def test_conflicting_legacy_partners_abort_migration_without_picking_one(
    legacy_pg,
):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, select
    from sqlalchemy.exc import IntegrityError

    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0169_referral_integrity"
    )
    engine, factory = legacy_pg
    first, creator, second, _, _ = await seed(factory)

    def simulate_conflict(conn):
        table = UserReferralBindingModel.__table__
        with Operations.context(MigrationContext.configure(conn)) as ops:
            migration.downgrade()
            # Reproduce 0032's non-unique lookup on a migrated database.
            ops.drop_constraint(
                "uq_first_referral_binding", table.name, type_="unique"
            )
            migration.upgrade()
            migration.downgrade()
            assert not inspect(conn).get_unique_constraints(table.name)
            conn.execute(
                table.insert().values(
                    referrer_user_id=second, referred_user_id=creator
                )
            )
            with (
                pytest.raises(
                    IntegrityError, match="uq_first_referral_binding"
                ),
                conn.begin_nested(),
            ):
                migration.upgrade()
        assert set(
            conn.scalars(
                select(table.c.referrer_user_id).where(
                    table.c.referred_user_id == creator
                )
            )
        ) == {first, second}

    async with engine.begin() as conn:
        await conn.run_sync(simulate_conflict)


@pytest.mark.asyncio
async def test_archive_snapshot_and_late_binding_guard(legacy_pg):
    from datetime import timedelta
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import select, text, update

    from ugc_bot.application.errors import InteractionError
    from ugc_bot.application.services.interaction_service import (
        InteractionService,
    )
    from ugc_bot.container.repository_factory import build_repos
    from ugc_bot.infrastructure.db.session import SessionTransactionManager

    engine, factory = legacy_pg
    first, _, creator, client, archived = await seed(factory)
    other, _, current_creator, current_client, active = await seed(factory)
    *_, unified = await seed(factory)
    repos = build_repos(factory)
    repo = repos["referral_income_entry_repo"]
    orders = repos["order_repo"]

    def rollout(conn):
        migration = import_module(
            "ugc_bot.infrastructure.db.migrations.versions.0173_referral_archive"
        )
        conn.execute(
            text("ALTER TABLE orders DROP COLUMN legacy_referrals_archived")
        )
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    async with factory.begin() as db:
        await db.execute(
            update(OrderModel)
            .where(OrderModel.order_id != unified)
            .values(work_results_enabled=False)
        )
        await db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == active)
            .values(status=OrderStatus.ACTIVE, completed_at=None)
        )
        await db.execute(
            update(InteractionModel)
            .where(InteractionModel.order_id == archived)
            .values(status=InteractionStatus.PENDING, from_blogger="✅")
        )
        interaction = await db.scalar(
            select(InteractionModel.interaction_id).where(
                InteractionModel.order_id == archived
            )
        )
        db.add(
            UserReferralBindingModel(
                referrer_user_id=first,
                referred_user_id=client,
                created_at=(await db.get(OrderModel, archived)).completed_at,
            )
        )
    async with engine.begin() as conn:
        await conn.run_sync(rollout)

    assert (await orders.get_by_id(archived)).legacy_referrals_archived
    assert not (await orders.get_by_id(active)).legacy_referrals_archived
    assert not (await orders.get_by_id(unified)).legacy_referrals_archived
    service = InteractionService(
        repos["interaction_repo"],
        order_repo=orders,
        transaction_manager=SessionTransactionManager(factory),
    )
    with pytest.raises(InteractionError, match="архив"):
        await service.record_advertiser_feedback(interaction, "✅")
    saved = await service.get_interaction(interaction)
    assert saved.status == InteractionStatus.PENDING
    assert saved.from_blogger == "✅" and saved.from_advertiser is None
    assert [r.order_id for r in await repo.find_missing_creator_income()] == [
        unified
    ]
    assert not await repo.find_missing_advertiser_income()

    async def replay(oid, partner, user, side):
        row = income(oid, partner, user)
        row.created_at = datetime.now(timezone.utc)
        row.income_type = side
        await repo.save(row)

    await replay(archived, first, creator, "creator")
    await replay(archived, first, client, "advertiser")
    assert await repo.get_totals_by_currency(first) == {"RUB": Decimal(100)}

    close = datetime.now(timezone.utc)
    async with factory.begin() as db:
        await db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == active)
            .values(status=OrderStatus.CLOSED, completed_at=close)
        )
        db.add(
            UserReferralBindingModel(
                referrer_user_id=other,
                referred_user_id=current_client,
                created_at=close + timedelta(seconds=1),
            )
        )
    assert not await repo.find_missing_advertiser_income()
    assert active in [
        r.order_id for r in await repo.find_missing_creator_income()
    ]
    await replay(active, other, current_client, "advertiser")
    await replay(active, other, current_creator, "creator")
    await replay(active, other, current_creator, "creator")
    assert await repo.has_accrual(active, current_creator, "creator")
    assert not await repo.has_accrual(active, current_client, "advertiser")
    assert await repo.get_totals_by_currency(other) == {"RUB": Decimal(200)}


@pytest.mark.asyncio
async def test_late_partner_correction_cannot_redirect_a_missing_credit(
    legacy_pg,
):
    from sqlalchemy import update

    from ugc_bot.infrastructure.db.partner_admin_models import (
        BINDING_CORRECTIONS,
    )

    _, factory = legacy_pg
    first, replacement, creator, client, order = await seed(factory)
    async with factory.begin() as db:
        await db.execute(
            update(UserReferralBindingModel)
            .where(UserReferralBindingModel.referred_user_id == creator)
            .values(referrer_user_id=replacement)
        )
        await db.execute(
            BINDING_CORRECTIONS.insert().values(
                correction_id=uuid4(),
                referred_id=creator,
                previous_referrer_id=first,
                referrer_id=replacement,
                actor_id=client,
                reason="synthetic",
                corrected_at=datetime.now(timezone.utc),
                operation_key="test",
                payload_hash="0" * 64,
                result={},
            )
        )
    repo = SqlAlchemyReferralIncomeEntryRepository(factory)
    assert not await repo.find_missing_creator_income()
    assert not await repo.has_accrual(order, creator, "creator")
