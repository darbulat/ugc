"""Protect existing drafts until prior reminder history is imported."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.creator_reminders import REMINDERS

revision = "0160_creator_reminders"
down_revision = "0159_order_work_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    REMINDERS.create(db)
    db.execute(
        sa.text("""
        INSERT INTO creator_registration_reminders
            (user_id, started_at, history_pending)
        SELECT user_id, CURRENT_TIMESTAMP, TRUE FROM blogger_profiles
        WHERE agreement_confirmed_at IS NULL OR NOT confirmed
    """)
    )


def downgrade() -> None:
    REMINDERS.drop(op.get_bind())
