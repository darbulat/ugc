"""Use the admin-edited order geography independently of the intake receipt."""

import sqlalchemy as sa
from alembic import op

revision = "0154_order_dispatch_geography"
down_revision = "0153_combined_checkout"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_dispatch_geography_edits",
        sa.Column(
            "order_id",
            sa.Uuid(),
            sa.ForeignKey("order_intake_receipts.order_id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )


def downgrade() -> None:
    op.drop_table("order_dispatch_geography_edits")
