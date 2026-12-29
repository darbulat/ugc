"""Real PostgreSQL coverage for concurrent native user registration."""

import asyncio
from importlib import import_module
from typing import Any, cast
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.helpers.financial_environment import isolated_financial_database
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.db.models import UserModel
from ugc_bot.infrastructure.db.repositories.user import SqlAlchemyUserRepository
from ugc_bot.infrastructure.db.session import (
    SessionTransactionManager,
    create_async_db_engine,
)


def test_registration_source_keeps_old_accounts_and_refuses_loss(
    financial_pg_engine,
):
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0174_registration_source"
    )
    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    with (
        isolated_financial_database(
            url, target_revision=migration.down_revision
        ) as engine,
        engine.begin() as db,
        Operations.context(MigrationContext.configure(db)),
    ):
        old = db.scalar(
            text(
                "INSERT INTO users (username, messenger_type, status) "
                "VALUES ('prior', 'telegram', 'active') RETURNING user_id"
            )
        )
        migration.upgrade()
        assert db.execute(
            select(UserModel.user_id, UserModel.registration_source)
        ).one() == (old, None)
        migration.downgrade()
        migration.upgrade()
        db.execute(
            text(
                "INSERT INTO users (username, messenger_type, status, "
                "registration_source) "
                "VALUES ('new', 'max', 'active', 'max:src_site')"
            )
        )
        with pytest.raises(RuntimeError, match="Keep registration sources"):
            migration.downgrade()
        assert db.scalar(select(func.count()).select_from(UserModel)) == 2


@pytest.mark.asyncio
async def test_concurrent_registration_recovers_commit_unique_violation(
    financial_pg_engine,
):
    """Two real sessions racing for one Telegram ID return the same user."""
    external_id = f"race-{uuid4()}"
    async_engine = create_async_db_engine(
        financial_pg_engine.url.render_as_string(hide_password=False),
        pool_size=2,
        max_overflow=0,
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    repository = SqlAlchemyUserRepository(sessions)
    both_absent = asyncio.Event()
    first_reads = 0
    read_lock = asyncio.Lock()

    class BarrierRepository:
        def __getattr__(self, name):
            return getattr(repository, name)

        async def get_by_external(self, candidate, messenger, session=None):
            nonlocal first_reads
            user = await repository.get_by_external(
                candidate, messenger, session=session
            )
            if candidate == external_id and user is None:
                async with read_lock:
                    first_reads += 1
                    if first_reads == 2:
                        both_absent.set()
                await asyncio.wait_for(both_absent.wait(), timeout=10)
            return user

    service = UserRoleService(
        user_repo=cast(Any, BarrierRepository()),
        transaction_manager=SessionTransactionManager(sessions),
    )
    try:
        first, second = await asyncio.gather(
            service.set_user(
                external_id,
                MessengerType.TELEGRAM,
                "first",
                registration_source="src_site",
            ),
            service.set_user(
                external_id,
                MessengerType.TELEGRAM,
                "second",
                registration_source="src_vk",
            ),
        )
        assert first.user_id == second.user_id
        assert first.registration_source in {
            "telegram:src_site",
            "telegram:src_vk",
        }
        assert second.registration_source == first.registration_source
        repeat = await service.set_user(
            external_id,
            MessengerType.TELEGRAM,
            "again",
            registration_source="referral",
        )
        assert repeat.registration_source == first.registration_source
        async with sessions() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(UserModel)
                .where(UserModel.telegram_id == external_id)
            )
        assert count == 1
    finally:
        await async_engine.dispose()
