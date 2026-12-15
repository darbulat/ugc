"""Add independent contact reports without changing existing orders."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS, PAST_FEEDBACK

revision = "0161_contact_checks"
down_revision = "0160_creator_reminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    CASES.create(db)
    JOBS.create(db)
    PAST_FEEDBACK.create(db)
    # Store replaced reviews only. Avoid rewriting or locking old order rows.
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    db.execute(
        sa.text("""
        CREATE FUNCTION archive_creator_feedback() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          IF TG_TABLE_NAME = 'blogger_ratings' THEN
            IF OLD.score <= 3 AND (TG_OP = 'DELETE' OR
                (OLD.score, OLD.comment) IS DISTINCT FROM
                (NEW.score, NEW.comment)) THEN
              INSERT INTO creator_past_feedback
                (creator_id,order_id,recorded_at,score,comment)
              VALUES (OLD.blogger_id,OLD.order_id,
                coalesce(OLD.updated_at,OLD.created_at),OLD.score,OLD.comment);
            END IF;
          ELSIF (OLD.client_rating <= 3 OR OLD.client_answer = 'problem')
            AND (TG_OP = 'DELETE' OR
              (OLD.client_rating,OLD.client_reason,OLD.client_answer)
                IS DISTINCT FROM
              (NEW.client_rating,NEW.client_reason,NEW.client_answer)) THEN
            INSERT INTO creator_past_feedback
              (creator_id,order_id,recorded_at,score,comment)
            VALUES (OLD.creator_id,OLD.order_id,
                    coalesce(OLD.client_answered_at,CURRENT_TIMESTAMP),
                    OLD.client_rating,OLD.client_reason);
          END IF;
          RETURN NULL;
        END $$;
    """)
    )
    for table in ("order_work_results", "blogger_ratings"):
        db.execute(
            sa.text(f"""
            CREATE TRIGGER keep_previous_feedback
            AFTER UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION archive_creator_feedback()
        """)
        )


def downgrade() -> None:
    db = op.get_bind()
    db.execute(
        sa.text("LOCK TABLE creator_contact_checks IN ACCESS EXCLUSIVE MODE")
    )
    for table in ("order_work_results", "blogger_ratings"):
        db.execute(sa.text(f"DROP TRIGGER keep_previous_feedback ON {table}"))
    db.execute(sa.text("DROP FUNCTION archive_creator_feedback()"))
    for history in (CASES, PAST_FEEDBACK):
        if db.scalar(sa.select(history.c.id).limit(1)) is not None:
            raise RuntimeError("contact_history_not_empty")
    PAST_FEEDBACK.drop(db)
    JOBS.drop(db)
    CASES.drop(db)
