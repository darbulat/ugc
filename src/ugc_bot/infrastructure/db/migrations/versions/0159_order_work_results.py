"""Introduce a single result and notice history for delivered creators."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.order_result_models import (
    WORK_RESULT_NOTICES,
    WORK_RESULTS,
)

revision = "0159_order_work_results"
down_revision = "0158_order_bank_transfers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    op.add_column(
        "orders",
        sa.Column(
            "work_results_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM orders
                WHERE left(order_id::text, 8) IN ('b1684caf', 'e38bd586')
                GROUP BY left(order_id::text, 8) HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'work_result_backfill_ambiguous_order';
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        UPDATE orders SET work_results_enabled = TRUE
        WHERE left(order_id::text, 8) IN ('b1684caf', 'e38bd586')
        """
    )
    op.alter_column("orders", "work_results_enabled", server_default=sa.true())

    op.alter_column("financial_collaborations", "due_at", nullable=True)
    WORK_RESULTS.create(db)
    WORK_RESULT_NOTICES.create(db)

    # Keep historical bodies and old message IDs readable during the rollout.
    # Only the current assignment can seed a pair's active result.
    op.execute(
        """
        INSERT INTO order_work_results
            (order_id, creator_id, url, url_saved_at, url_saved_by,
             creator_answer, creator_answered_at,
             client_answer, client_answered_at, client_reason)
        SELECT i.order_id, a.creator_id, r.url, r.submitted_at, r.submitted_by,
               CASE WHEN r.source = 'creator' THEN 'worked' END,
               CASE WHEN r.source = 'creator' THEN r.submitted_at END,
               CASE r.decision WHEN 'accepted' THEN 'worked'
                               WHEN 'problem' THEN 'problem' END,
               r.decided_at, r.reason
        FROM publication_results r
        JOIN item_assignments a USING (assignment_id)
        JOIN order_items i USING (paid_item_id)
        JOIN orders o USING (order_id)
        WHERE o.work_results_enabled AND a.valid_to IS NULL
          AND (r.url IS NOT NULL OR r.decision IS NOT NULL)
        ON CONFLICT (order_id, creator_id) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO order_work_results
            (order_id, creator_id, client_answer, client_answered_at)
        SELECT t.order_id, t.creator_id,
               CASE t.feedback WHEN 'worked' THEN 'worked'
                               WHEN 'not_agreed' THEN 'not_agreed'
                               WHEN 'not_worked' THEN 'problem' END,
               t.feedback_at
        FROM order_creator_transfers t
        JOIN orders o ON o.order_id = t.order_id
        WHERE o.work_results_enabled AND o.advertiser_id = t.client_id
          AND t.state = 'sent' AND t.feedback_at IS NOT NULL
          AND t.feedback IS NOT NULL
        ON CONFLICT (order_id, creator_id) DO UPDATE SET
            client_answer = excluded.client_answer,
            client_answered_at = excluded.client_answered_at
        WHERE order_work_results.client_answer IS NULL
        """
    )
    op.execute(
        """
        INSERT INTO order_work_result_notices
            (order_id, recipient_id, audience, claimed_at, message_id)
        SELECT i.order_id, a.creator_id, 'creator',
               r.reminder_attempted_at, r.reminder_message_id
        FROM publication_results r
        JOIN item_assignments a USING (assignment_id)
        JOIN order_items i USING (paid_item_id)
        JOIN orders o USING (order_id)
        WHERE o.work_results_enabled AND r.reminder_attempted_at IS NOT NULL
        ON CONFLICT (order_id, recipient_id, audience) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO order_work_result_notices
            (order_id, recipient_id, audience, claimed_at, message_id)
        SELECT DISTINCT ON (i.order_id) i.order_id, o.advertiser_id, 'client',
               r.review_attempted_at, r.review_message_id
        FROM publication_results r
        JOIN item_assignments a USING (assignment_id)
        JOIN order_items i USING (paid_item_id)
        JOIN orders o USING (order_id)
        WHERE o.work_results_enabled AND r.review_attempted_at IS NOT NULL
        ORDER BY i.order_id, r.review_attempted_at
        ON CONFLICT (order_id, recipient_id, audience) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO order_work_result_notices
            (order_id, recipient_id, audience, claimed_at, message_id)
        SELECT DISTINCT ON (j.order_id)
               j.order_id, j.recipient_id, 'client',
               COALESCE(j.delivered_at, j.claimed_at),
               CASE WHEN j.provider_reference ~ '^[1-9][0-9]{0,17}$'
                    THEN j.provider_reference::bigint END
        FROM telegram_order_summary_jobs j
        JOIN orders o ON o.order_id = j.order_id
        WHERE o.work_results_enabled AND o.advertiser_id = j.recipient_id
          AND j.kind IN ('summary', 'reminder') AND NOT j.requested
          AND j.state IN ('sent', 'sending', 'unknown')
          AND COALESCE(j.delivered_at, j.claimed_at) IS NOT NULL
        ORDER BY j.order_id, COALESCE(j.delivered_at, j.claimed_at), j.job_id
        ON CONFLICT (order_id, recipient_id, audience) DO NOTHING
        """
    )


def downgrade() -> None:
    db = op.get_bind()
    db.execute(
        sa.text(
            "LOCK TABLE order_work_results, order_work_result_notices "
            "IN ACCESS EXCLUSIVE MODE"
        )
    )
    if any(
        db.scalar(sa.select(table.c.order_id).limit(1)) is not None
        for table in (WORK_RESULTS, WORK_RESULT_NOTICES)
    ):
        raise RuntimeError("Cannot remove recorded work results or notices")
    WORK_RESULT_NOTICES.drop(db)
    WORK_RESULTS.drop(db)
    op.alter_column("financial_collaborations", "due_at", nullable=False)
    op.drop_column("orders", "work_results_enabled")
