"""A net transfer must preserve gross history and prevent lossy rollback."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import insert, text
from sqlalchemy.exc import IntegrityError

from tests.postgres_financial.test_payout_api_postgres import money_history
from tests.postgres_financial.test_payout_runtime import (
    capture_env,
    payout_env,
    prepare,
    result_command,
    rows,
)
from ugc_bot.infrastructure.db.payout_models import TABLE_MAP

__all__ = ["capture_env", "payout_env"]


@pytest.mark.asyncio
async def test_existing_paid_history_and_tax_constraints(payout_env):
    env = payout_env
    engine = env["pg"]
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0172_payout_ndfl"
    )
    prepared = await prepare(env)
    command = result_command(env, prepared)
    paid = await env["execute"](command)
    assert paid["state"] == "paid"
    before = money_history(engine)
    (original,) = rows(env, "intents")
    assert original["amount_minor"] == original["gross_minor"] == 60000
    assert original["ndfl_minor"] == 0
    with (
        engine.begin() as db,
        Operations.context(MigrationContext.configure(db)),
    ):
        migration.downgrade()
        previous = (
            db.execute(text("SELECT * FROM financial_payout_intents"))
            .mappings()
            .one()
        )
        assert dict(previous) == {
            k: v
            for k, v in original.items()
            if k not in ("ndfl_minor", "gross_minor")
        }
        migration.upgrade()
    assert rows(env, "intents") == [original]
    assert money_history(engine) == before
    assert await env["execute"](command) == paid

    def instruction(net, tax):
        data = dict(original)
        del data["gross_minor"]
        data.update(
            execution_id=uuid4(),
            fence=uuid4(),
            amount_minor=net,
            ndfl_minor=tax,
        )
        return insert(TABLE_MAP["intents"]).values(**data)

    for net, tax in ((59999, 1), (60100, -100), (52000, 7800), (0, 60000)):
        with pytest.raises(IntegrityError), engine.begin() as db:
            db.execute(instruction(net, tax))
    with (
        pytest.raises(RuntimeError, match="payout_ndfl_history_present"),
        engine.begin() as db,
        Operations.context(MigrationContext.configure(db)),
    ):
        db.execute(instruction(52200, 7800))
        migration.downgrade()
    assert rows(env, "intents") == [original]
    assert money_history(engine) == before
