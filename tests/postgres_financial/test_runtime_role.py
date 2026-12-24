"""Exercise the actual grants in a migrated, test-only schema."""

import re
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from tests.postgres_financial.test_payout_runtime import (
    capture_env as capture_env,
)
from tests.postgres_financial.test_payout_runtime import (
    payout_env as payout_env,
)
from tests.postgres_financial.test_payout_runtime import (
    prepare,
    result_command,
    wallet,
)
from ugc_bot.infrastructure.db.session import _RUNTIME_ROLE_CHECK

__all__ = ["capture_env", "payout_env"]

INSTALL = (
    Path(__file__).resolve().parents[2] / "scripts/install_runtime_role.sql"
)


@pytest.fixture
def financial_pg_engine(financial_pg_engine):
    owner = financial_pg_engine
    role = "runtime_test_" + uuid4().hex
    with owner.begin() as conn:
        schema = conn.scalar(text("SELECT current_schema()"))
        assert re.fullmatch("financial_test_[0-9a-f]{32}", schema)
        # Keep the install transaction under the fixture's control.
        grants = INSTALL.with_name("grant_runtime_role.sql").read_text()
        sql = INSTALL.read_text().replace(r"\ir grant_runtime_role.sql", grants)
        sql = sql.replace("ugc_runtime", role)
        sql = re.sub(r"\bpublic\b", schema, sql)
        sql = sql.replace("\nBEGIN;\n", "\n").removesuffix("COMMIT;\n")
        conn.connection.driver_connection.execute(sql)
    options = owner.url.query["options"]
    engine = create_engine(
        owner.url.update_query_dict({"options": f"{options} -crole={role}"})
    )
    try:
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT current_user")) == role
        yield engine
    finally:
        engine.dispose()
        with owner.begin() as conn:
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


@pytest.mark.asyncio
async def test_runtime_payout_and_history(payout_env):
    env = payout_env
    pg = env["pg"]
    state = await prepare(env)
    command = result_command(env, state)
    paid = await env["execute"](command)
    assert paid["state"] == "paid"
    assert await env["execute"](command) == paid
    recipient = env["flow"]["manager"]
    before = wallet(env, recipient)
    assert before["paid_minor"] == 60000
    with pg.connect() as conn:
        assert (
            conn.scalar(
                text("SELECT count(*) FROM order_first_selection_contacts")
            )
            is not None
        )
        obligation = conn.scalar(
            text(
                "SELECT lock_payout_obligation(id) FROM financial_obligations "
                "LIMIT 1"
            )
        )
        assert obligation is not None
        lock = text("SELECT lock_payout_obligation(:id)")
        with pytest.raises(DBAPIError) as timeout, pg.connect() as second:
            second.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
            second.scalar(lock, {"id": obligation})
        assert timeout.value.orig.sqlstate == "55P03"
    with pg.connect() as conn:
        assert conn.scalar(lock, {"id": obligation}) == obligation
    for statement in (
        "UPDATE financial_obligations SET id=id",
        "DELETE FROM financial_movements",
        "UPDATE financial_audit_events SET id=id",
        "DELETE FROM financial_wallets",
        "TRUNCATE financial_payout_events CASCADE",
        "DELETE FROM users",
        "UPDATE referral_income_entries SET commission_amount=0",
        "INSERT INTO legacy_balance_transfers DEFAULT VALUES",
        "DELETE FROM user_referral_bindings",
        "ALTER TABLE financial_obligations DISABLE TRIGGER ALL",
        "SET session_replication_role=replica",
        "UPDATE alembic_version SET version_num=version_num",
    ):
        with pytest.raises(DBAPIError) as error, pg.connect() as conn:
            conn.exec_driver_sql(statement)
        assert error.value.orig.sqlstate == "42501"
    assert wallet(env, recipient) == before


@pytest.mark.parametrize(
    "extra",
    [
        "UPDATE (id) ON financial_movements",
        "DELETE ON financial_wallets",
        "TRUNCATE ON financial_payout_events",
        "UPDATE ON referral_income_entries",
        "INSERT (amount_minor) ON legacy_balance_transfers",
    ],
)
def test_role_check_rejects_later_grants(financial_pg_engine, extra):
    # The harness logs in as the test owner with -crole. Simulate the real
    # login in this transaction only. Rollback also removes the extra grant.
    with financial_pg_engine.connect() as conn:
        role, schema = conn.exec_driver_sql(
            "SELECT current_user, current_schema()"
        ).one()
        assert re.fullmatch("runtime_test_[0-9a-f]{32}", role)
        check = re.sub(r"\bpublic\b", schema, _RUNTIME_ROLE_CHECK)
        check = check.replace("ugc_runtime", role)
        assert conn.exec_driver_sql(check).scalar_one() is False
        conn.exec_driver_sql(f"SET LOCAL SESSION AUTHORIZATION {role}")
        assert conn.exec_driver_sql(check).scalar_one() is True
        conn.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION DEFAULT")
        conn.exec_driver_sql(f"GRANT {extra} TO {role}")
        conn.exec_driver_sql(f"SET LOCAL SESSION AUTHORIZATION {role}")
        assert conn.exec_driver_sql(check).scalar_one() is False
