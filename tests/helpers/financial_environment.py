"""Fail-closed helpers for isolated financial and synthetic E2E tests."""

import os
import re
import subprocess
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


def require_test_database(value: str | None) -> str:
    """Validate before engine creation; reject routing query overrides."""
    message = "An explicit isolated PostgreSQL test database URL is required"
    try:
        url = make_url(value or "")
        safe = (
            url.drivername in {"postgresql", "postgresql+psycopg"}
            and url.host in {"localhost", "127.0.0.1", "::1", "db_test"}
            and bool(re.fullmatch(r"[a-z][a-z0-9_]*_test", url.database or ""))
            and not url.query
        )
    except (ArgumentError, ValueError, TypeError):
        raise ValueError(message) from None
    if not safe:
        raise ValueError(message)
    assert value is not None
    return value


@contextmanager
def isolated_financial_database(
    value: str,
    *,
    target_revision: str = "head",
    current_order_model: bool = False,
    current_user_model: bool = False,
):
    """Migrate a fresh UUID schema; teardown only that schema, never public.

    PostGIS types/functions live in public; application tables and Alembic's
    version table use the private first search_path entry. A worker/CI migration
    invocation always gets its own schema, including on migration failure.
    Historical scenarios using current user or order models can supply the
    newer columns separately when testing migrations that predate them.
    """
    value = require_test_database(value)
    schema = "financial_test_" + uuid4().hex
    url = make_url(value).set(drivername="postgresql+psycopg")
    admin = create_engine(url, connect_args={"connect_timeout": 5})
    engine = None
    created = False
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
            conn.execute(
                text(
                    'CREATE EXTENSION IF NOT EXISTS "uuid-ossp" '
                    "WITH SCHEMA public"
                )
            )
            conn.execute(
                text(
                    "CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public"
                )
            )
        scoped_url = url.update_query_dict(
            {"options": f"-csearch_path={schema},public"}
        )
        env = os.environ.copy()
        env.pop("MIGRATION_SCHEMA", None)
        env["DATABASE_URL"] = scoped_url.render_as_string(hide_password=False)
        root = Path(__file__).resolve().parents[2]
        # Alembic's transaction_per_migration commits enum changes before
        # subsequent revisions use the new values.
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", target_revision],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode:
            raise RuntimeError(
                "Isolated test migrations failed:\n" + result.stderr
            )
        engine = create_engine(
            scoped_url,
            pool_size=2,
            max_overflow=0,
            connect_args={"connect_timeout": 5},
        )
        # Some historical ledger tests seed accounts with today's ORM.
        if current_user_model or current_order_model:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                        "registration_source varchar(48)"
                    )
                )
        if current_order_model:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE orders "
                        "ADD COLUMN IF NOT EXISTS complimentary "
                        "boolean NOT NULL DEFAULT false, "
                        "ADD COLUMN IF NOT EXISTS dispatch_stopped "
                        "boolean NOT NULL DEFAULT false, "
                        "ADD COLUMN IF NOT EXISTS creator_offer_card jsonb, "
                        "ADD COLUMN IF NOT EXISTS offer_reserve_until "
                        "timestamptz, "
                        "ADD COLUMN IF NOT EXISTS legacy_referrals_archived "
                        "boolean NOT NULL DEFAULT false, "
                        "ADD COLUMN IF NOT EXISTS work_results_enabled "
                        "boolean NOT NULL DEFAULT false"
                    )
                )
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        try:
            if created:
                with admin.begin() as conn:
                    conn.execute(
                        text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                    )
        finally:
            admin.dispose()


def require_synthetic_e2e(env: Mapping[str, str]) -> None:
    """URLs alone never authorize cleanup or use of an external app."""
    keys = ("E2E_DATABASE_URL", "E2E_BASE_URL", "E2E_MINIAPP_URL")
    if not any(env.get(key) for key in keys):
        return
    message = "E2E requires explicit test-only marker and synthetic local app"
    if env.get("E2E_TEST_ONLY") != "1":
        raise ValueError(message)
    for key in ("E2E_BASE_URL", "E2E_MINIAPP_URL"):
        if not env.get(key):
            continue
        url = urlsplit(env[key])
        if (
            url.scheme != "http"
            or url.hostname
            not in {
                "localhost",
                "127.0.0.1",
                "::1",
                "admin-test",
                "admin_test",
                "miniapp_test",
                "testserver",
            }
            or url.username
            or url.password
        ):
            raise ValueError(message)
    if env.get("E2E_BOT_TOKEN", "test-token") != "test-token":
        raise ValueError(message)
    if env.get("E2E_DATABASE_URL"):
        try:
            require_test_database(env["E2E_DATABASE_URL"])
        except ValueError:
            raise ValueError(message) from None


if __name__ == "__main__":
    with (
        isolated_financial_database(
            require_test_database(os.environ.get("FINANCIAL_TEST_DATABASE_URL"))
        ) as migrated,
        migrated.connect() as connection,
    ):
        print(
            "Isolated migrations ready:",
            connection.scalar(text("SELECT version_num FROM alembic_version")),
        )


def upgrade_financial_schema(engine, *, target_revision: str):
    """Advance an existing isolated test schema through the actual graph."""
    from sqlalchemy import text

    require_test_database(
        engine.url.set(query={}).render_as_string(hide_password=False)
    )
    with engine.connect() as db:
        schema = db.scalar(text("SELECT current_schema()"))
    if not re.fullmatch(r"financial_test_[a-f0-9]{32}", schema or ""):
        raise ValueError("An isolated financial schema is required")
    env = os.environ.copy()
    env.pop("MIGRATION_SCHEMA", None)
    scoped_url = engine.url.render_as_string(hide_password=False)
    env["DATABASE_URL"] = scoped_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", target_revision],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        raise RuntimeError(
            "Isolated schema upgrade failed:\n"
            + result.stderr.replace(scoped_url, "<isolated database>")
        )


def add_current_instagram_reads(engine):
    """Current profile reads alongside an intentionally historical ledger.

    Do not advance financial migrations just to supply an empty availability
    table. These fixtures keep their old refund/ledger guards under test.
    """
    from ugc_bot.infrastructure.db.instagram_maintenance_models import HEALTH

    with engine.begin() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
        if not re.fullmatch(r"financial_test_[a-f0-9]{32}", schema or ""):
            raise ValueError("An isolated financial schema is required")
        HEALTH.create(connection, checkfirst=True)
