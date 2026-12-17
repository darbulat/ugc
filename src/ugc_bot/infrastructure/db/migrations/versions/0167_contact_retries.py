"""Keep contact retries separate from the original question deadline."""

import sqlalchemy as sa
from alembic import op

revision = "0167_contact_retries"
down_revision = "0166_manual_roster"
branch_labels = None
depends_on = None

COLUMNS = {
    "attempts": "integer NOT NULL DEFAULT 0",
    "retry_at": "timestamptz",
    "sending": "boolean NOT NULL DEFAULT false",
    "errors": "text",
    "alert_at": "timestamptz",
    "alert_attempts": "integer NOT NULL DEFAULT 0",
    "alert_sent_at": "timestamptz",
}


def upgrade():
    op.execute("SET LOCAL lock_timeout = '3s'")
    # 0161 creates the table from live metadata on a fresh install.
    for name, definition in COLUMNS.items():
        op.execute(
            "ALTER TABLE creator_contact_notices "
            f"ADD COLUMN IF NOT EXISTS {name} {definition}"
        )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("LOCK TABLE creator_contact_notices IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM creator_contact_notices "
            "WHERE attempts > 0 OR errors IS NOT NULL OR alert_at IS NOT NULL)"
        )
    ):
        raise RuntimeError("Preserve contact delivery history")
    for name in COLUMNS:
        op.drop_column("creator_contact_notices", name)
