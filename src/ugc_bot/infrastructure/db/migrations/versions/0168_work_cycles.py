"""Keep old prompts as history. Only confirmed new requests start a window."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.work_cycles import CYCLES

revision = "0168_work_cycles"
down_revision = "0167_contact_retries"
branch_labels = None
depends_on = None

TABLE = "creator_contact_checks"


def _outcomes(include_timeout):
    db = op.get_bind()
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    constraints = sa.inspect(db).get_check_constraints(TABLE)
    (name,) = [c["name"] for c in constraints if "outcome" in c["sqltext"]]
    op.drop_constraint(name, TABLE, type_="check")
    allowed = "'resolved','refused','no_answer'"
    if include_timeout:
        allowed += ",'timeout'"
    op.create_check_constraint(
        "ck_contact_outcome", TABLE, f"outcome IN ({allowed})"
    )


def _archive_history(db, cutoff):
    """Snapshot the rollout boundary once. No calendar rule in the scheduler."""
    from ugc_bot.infrastructure.db.models import OrderModel
    from ugc_bot.infrastructure.db.order_result_models import WORK_RESULTS
    from ugc_bot.infrastructure.db.repositories.order_result_contacts import (
        confirmed_order_contacts,
    )

    o = OrderModel.__table__.c
    scope = sa.select(o.order_id).where(o.work_results_enabled.is_(True))
    contacts = confirmed_order_contacts(scope).subquery()
    c = contacts.c
    r = WORK_RESULTS.c
    settled = sa.and_(
        r.creator_answer == r.client_answer,
        r.creator_answer.in_(("worked", "not_agreed")),
    )
    historical = sa.and_(
        o.status == "closed",
        o.created_at < cutoff,
        sa.func.coalesce(o.completed_at, o.created_at) < cutoff,
        c.contact_at < cutoff,
        sa.func.coalesce(r.client_answered_at, c.contact_at) < cutoff,
        sa.func.coalesce(r.creator_answered_at, c.contact_at) < cutoff,
    )
    pairs = (
        sa.select(
            sa.func.uuid_generate_v4(),
            c.order_id,
            c.creator_id,
            c.client_id,
            sa.literal("archive"),
            sa.func.now(),
            sa.func.json_build_object(),
        )
        .select_from(contacts)
        .join(OrderModel, o.order_id == c.order_id)
        .outerjoin(
            WORK_RESULTS,
            sa.and_(r.order_id == c.order_id, r.creator_id == c.creator_id),
        )
        .where(
            sa.or_(historical, settled, r.financial_assignment_id.is_not(None))
        )
    )
    db.execute(
        CYCLES.insert().from_select(
            [
                "cycle_id",
                "order_id",
                "creator_id",
                "client_id",
                "phase",
                "started_at",
                "snapshot",
            ],
            pairs,
        )
    )


def upgrade():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    CYCLES.create(op.get_bind())
    _archive_history(
        op.get_bind(), datetime(2026, 12, 1, tzinfo=ZoneInfo("Europe/Moscow"))
    )
    _outcomes(True)


def downgrade():
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE order_work_cycles IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(
        sa.select(CYCLES.c.cycle_id).where(CYCLES.c.phase != "archive").limit(1)
    ) or db.scalar(
        sa.text("SELECT 1 FROM creator_contact_checks WHERE outcome='timeout'")
    ):
        raise RuntimeError("work_completion_history_not_empty")
    _outcomes(False)
    CYCLES.drop(db)
