"""Keep one registration series from first visit through profile creation."""

import sqlalchemy as sa
from alembic import op

revision = "0165_invite_reminders"
down_revision = "0164_bank_details"
branch_labels = None
depends_on = None
TABLE = "creator_registration_reminders"


def _bind(parent):
    db = op.get_bind()
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    [key] = sa.inspect(db).get_foreign_keys(TABLE)
    if key["referred_table"] == parent:
        return  # 0160 uses current metadata on fresh installations.
    if parent == "blogger_profiles" and db.scalar(
        sa.text("""
        SELECT 1 FROM creator_registration_reminders r
        LEFT JOIN blogger_profiles p USING (user_id)
        WHERE p.user_id IS NULL LIMIT 1
    """)
    ):
        raise RuntimeError(
            "Preserve reminder history for visitors without profiles"
        )
    op.drop_constraint(key["name"], TABLE, type_="foreignkey")
    op.create_foreign_key(
        key["name"], TABLE, parent, ["user_id"], ["user_id"], ondelete="CASCADE"
    )


def upgrade():
    _bind("users")


def downgrade():
    _bind("blogger_profiles")
