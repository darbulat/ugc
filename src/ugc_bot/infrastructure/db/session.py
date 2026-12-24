"""Database session factory and transaction helpers."""

import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Checked once per physical connection, including connections through a pool.
_RUNTIME_ROLE_CHECK = """
SELECT current_user = 'ugc_runtime' AND session_user = current_user
    AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
             OR rolreplication OR rolbypassrls)
    AND NOT EXISTS (
        SELECT FROM pg_catalog.pg_auth_members WHERE member = r.oid
    )
    AND NOT has_schema_privilege('public', 'CREATE')
    AND NOT has_parameter_privilege(
        'session_replication_role', 'SET')
    AND NOT has_database_privilege(current_database(), 'CREATE')
    AND NOT EXISTS (
        SELECT FROM pg_catalog.pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p')
          AND (c.relname IN (
              'financial_obligations', 'financial_movements', 'rate_snapshots',
              'financial_audit_events', 'financial_physical_proof_claims',
              'referral_income_entries', 'user_referral_bindings',
              'financial_wallets', 'legacy_balance_transfers'
          ) OR starts_with(c.relname, 'financial_payout_'))
          AND (
              has_table_privilege(c.oid, 'DELETE,TRUNCATE,TRIGGER')
              OR (c.relname = 'legacy_balance_transfers'
                  AND has_any_column_privilege(c.oid, 'INSERT'))
              OR (c.relname NOT IN (
                      'financial_wallets', 'financial_payout_states'
                  )
                  AND has_any_column_privilege(c.oid, 'UPDATE'))
          )
    )
    AND has_function_privilege(
        'public.lock_payout_obligation(uuid)', 'EXECUTE')
FROM pg_catalog.pg_roles r WHERE rolname = current_user
"""


def _check_runtime_role(connection: Any, record: Any) -> None:
    """Reject a pool routed to an owner before lending out the connection."""
    cursor = connection.cursor()
    try:
        cursor.execute(_RUNTIME_ROLE_CHECK)
        if cursor.fetchone() != (True,):
            raise RuntimeError("Unexpected application database privileges")
    finally:
        cursor.close()
        connection.rollback()


def _guard_runtime_engine(engine: Engine) -> None:
    if (
        engine.url.username == "ugc_runtime"
        or os.environ.get("UMC_REQUIRE_RUNTIME_ROLE") == "1"
    ):
        event.listen(engine, "connect", _check_runtime_role)


def create_db_engine(
    database_url: str,
    *,
    pool_size: int = 1,
    max_overflow: int = 0,
    pool_timeout: int = 30,
    pool_recycle: int = 3600,
) -> Engine:
    """Create a SQLAlchemy engine."""

    url = make_url(database_url)
    if url.drivername.startswith("sqlite"):
        return create_engine(database_url, pool_pre_ping=True)
    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
    )
    _guard_runtime_engine(engine)
    return engine


def _ensure_async_url(url: URL) -> URL:
    if url.drivername.startswith("sqlite"):
        if "+aiosqlite" in url.drivername:
            return url
        return url.set(drivername="sqlite+aiosqlite")
    if "+psycopg" in url.drivername or "+asyncpg" in url.drivername:
        return url
    if url.drivername.startswith("postgresql"):
        return url.set(drivername="postgresql+psycopg")
    return url  # pragma: no cover


def create_async_db_engine(
    database_url: str,
    *,
    pool_size: int = 1,
    max_overflow: int = 0,
    pool_timeout: int = 30,
    pool_recycle: int = 3600,
) -> AsyncEngine:
    """Create a configured session factory."""

    url = _ensure_async_url(make_url(database_url))
    if url.drivername.startswith("sqlite"):
        return create_async_engine(url, pool_pre_ping=True)
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
    )
    _guard_runtime_engine(engine.sync_engine)
    return engine


def create_session_factory(
    database_url: str,
    *,
    pool_size: int = 1,
    max_overflow: int = 0,
    pool_timeout: int = 30,
    pool_recycle: int = 3600,
) -> async_sessionmaker[AsyncSession]:
    """Create a configured async session factory.

    The underlying :class:`AsyncEngine` is accessible via the standard
    SQLAlchemy attribute ``session_factory.kw["bind"]`` so callers can
    dispose of it at shutdown.
    """

    engine = create_async_db_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
    )
    return async_sessionmaker(bind=engine, expire_on_commit=False)


def get_engine(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncEngine | None:
    """Extract the AsyncEngine bound to a session factory (if any)."""
    return session_factory.kw.get("bind")


T = TypeVar("T")


class TransactionManagerProtocol(Protocol):
    """Protocol for transaction manager with .transaction() context manager."""

    def transaction(self) -> Any:
        """Return async context manager yielding session."""


async def with_optional_tx(
    transaction_manager: TransactionManagerProtocol | None,
    fn: Callable[[object | None], Awaitable[T]],
) -> T:
    """Run an async function with optional transaction/session.

    If tm is not None, opens transaction and calls fn(session).
    Otherwise calls fn(None). Avoids duplicating tm.transaction() branches.

    Args:
        transaction_manager: SessionTransactionManager or None.
        fn: Async callable(session|None) -> result.

    Returns:
        The result of fn(session) or fn(None).
    """
    if transaction_manager is None:
        return await fn(None)
    async with transaction_manager.transaction() as session:
        return await fn(session)


class SessionTransactionManager:
    """Transaction manager for Async SQLAlchemy sessions."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def transaction(self):
        """Provide a transactional session scope."""
        session = self._session_factory()
        try:
            await session.begin()
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
