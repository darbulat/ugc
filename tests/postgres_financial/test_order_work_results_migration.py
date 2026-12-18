"""Upgrade tested on the prior schema with old orders and the new default."""

from datetime import UTC, datetime, timedelta
from importlib import import_module
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.helpers.financial_environment import isolated_financial_database
from ugc_bot.infrastructure.db.order_result_models import (
    WORK_RESULT_NOTICES,
    WORK_RESULTS,
)
from ugc_bot.infrastructure.db.order_summary_models import JOBS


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
    shampoo = UUID("e38bd586-0000-4000-8000-000000000001")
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
        add_order(shampoo)
        add_order(unrelated)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            add_order(new)
            rows = conn.execute(
                sa.text("SELECT order_id, work_results_enabled FROM orders")
            ).all()
            assert dict(rows) == {
                target: True,
                shampoo: True,
                unrelated: False,
                new: True,
            }
            migration.downgrade()

            sent_at = datetime(2026, 12, 3, 8, 25, tzinfo=UTC)
            for order_id, kind, delivered_at, reference in (
                (shampoo, "summary", sent_at, "203"),
                (shampoo, "reminder", sent_at + timedelta(days=3), "219"),
                (unrelated, "summary", sent_at, "85"),
            ):
                conn.execute(
                    JOBS.insert().values(
                        job_id=uuid4(),
                        order_id=order_id,
                        recipient_id=client,
                        kind=kind,
                        state="sent",
                        due_at=delivered_at,
                        delivered_at=delivered_at,
                        provider_reference=reference,
                    )
                )
            migration.upgrade()
            notices = conn.execute(sa.select(WORK_RESULT_NOTICES)).all()
            assert notices == [(shampoo, client, "client", sent_at, 203)]
            conn.execute(
                WORK_RESULTS.insert().values(
                    order_id=target, creator_id=creator
                )
            )
            with pytest.raises(RuntimeError, match="Cannot remove recorded"):
                migration.downgrade()


def test_cycle_upgrade_preserves_contact_history_and_refuses_loss(
    financial_pg_engine,
):
    migration = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0168_work_cycles"
    )
    from ugc_bot.infrastructure.db.contact_checks import CASES

    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    with (
        isolated_financial_database(
            url, target_revision="0167_contact_retries"
        ) as engine,
        engine.begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        # Reproduce the actual pre-upgrade check, including its generated name.
        migration._outcomes(False)
        cid = uuid4()
        conn.execute(
            CASES.insert().values(
                id=cid,
                order_id=uuid4(),
                creator_id=uuid4(),
                client_id=uuid4(),
                source="client",
                opened_at=datetime.now(UTC),
                note="history",
            )
        )
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        assert (
            conn.scalar(sa.select(CASES.c.note).where(CASES.c.id == cid))
            == "history"
        )
        conn.execute(
            CASES.update().where(CASES.c.id == cid).values(outcome="timeout")
        )
        with pytest.raises(RuntimeError, match="history_not_empty"):
            migration.downgrade()
