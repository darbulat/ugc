"""Upgrade tested on the prior schema with old orders and the new default."""

from importlib import import_module
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.helpers.financial_environment import isolated_financial_database
from ugc_bot.infrastructure.db.order_result_models import WORK_RESULTS


def test_work_results_migrate_only_named_orders_and_keep_report_history(
    financial_pg_engine,
):
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0159_order_work_results"
    )
    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    target = UUID("b1684caf-0000-4000-8000-000000000001")
    unrelated, new, client, creator = (uuid4() for _ in range(4))
    with (
        isolated_financial_database(
            url, target_revision=migration.down_revision
        ) as engine,
        engine.begin() as conn,
    ):
        for actor in (client, creator):
            conn.execute(
                sa.text(
                    "INSERT INTO users "
                    "(user_id, username, messenger_type, status) "
                    "VALUES (:id, 'synthetic', 'telegram', 'active')"
                ),
                {"id": actor},
            )

        def add_order(order_id):
            conn.execute(
                sa.text(
                    "INSERT INTO orders "
                    "(order_id, advertiser_id, product_link, "
                    "offer_text, price, bloggers_needed, status) VALUES "
                    "(:order_id, :client, 'https://example.test/', "
                    "'Synthetic work', 0, 1, 'closed')"
                ),
                {"order_id": order_id, "client": client},
            )

        add_order(target)
        add_order(unrelated)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            add_order(new)
            rows = conn.execute(
                sa.text("SELECT order_id, work_results_enabled FROM orders")
            ).all()
            assert dict(rows) == {target: True, unrelated: False, new: True}
            migration.downgrade()
            migration.upgrade()
            conn.execute(
                WORK_RESULTS.insert().values(
                    order_id=target, creator_id=creator
                )
            )
            with pytest.raises(RuntimeError, match="Cannot remove recorded"):
                migration.downgrade()
