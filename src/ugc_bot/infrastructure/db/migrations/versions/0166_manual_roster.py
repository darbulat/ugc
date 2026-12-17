"""Existing additional contacts stay outside the main selection."""

import sqlalchemy as sa
from alembic import op

revision = "0166_manual_roster"
down_revision = "0165_invite_reminders"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '3s'")
    # 0162 uses current metadata when building a fresh database.
    op.execute(
        "ALTER TABLE offer_link_contacts ADD COLUMN IF NOT EXISTS "
        "in_main boolean NOT NULL DEFAULT false"
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("LOCK TABLE offer_link_contacts IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM offer_link_contacts WHERE in_main)"
        )
    ):
        raise RuntimeError("Preserve manual roster positions")
    op.drop_column("offer_link_contacts", "in_main")
