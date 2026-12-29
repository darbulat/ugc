"""Keep first entry on new accounts only. Existing origins are unknown."""

import sqlalchemy as sa
from alembic import op

revision = "0174_registration_source"
down_revision = "0173_referral_archive"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.add_column(
        "users", sa.Column("registration_source", sa.String(48), nullable=True)
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.execute("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM users "
            "WHERE registration_source IS NOT NULL)"
        )
    ):
        raise RuntimeError(
            "Keep registration sources when rolling back the application"
        )
    op.drop_column("users", "registration_source")
