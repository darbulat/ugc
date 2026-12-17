"""Dated receipts without a browser invoice. Old receipts remain immutable."""

import sqlalchemy as sa
from alembic import op

revision = "0164_bank_details"
down_revision = "0163_creator_work_cities"
branch_labels = None
depends_on = None
TABLE = "order_bank_transfer_receipts"


def upgrade():
    db = op.get_bind()
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    # Fresh installations of 0158 use the current table definition.
    if "paid_at" in {c["name"] for c in sa.inspect(db).get_columns(TABLE)}:
        return
    op.alter_column(TABLE, "invoice_attempt_id", nullable=True)
    op.add_column(TABLE, sa.Column("paid_at", sa.DateTime(timezone=True)))
    op.add_column(TABLE, sa.Column("document_number", sa.String(100)))
    op.add_column(TABLE, sa.Column("comment", sa.String(1000)))
    op.create_check_constraint(
        "ck_bank_receipt_source",
        TABLE,
        "(invoice_attempt_id IS NOT NULL AND paid_at IS NULL "
        "AND document_number IS NULL) OR "
        "(invoice_attempt_id IS NULL AND paid_at IS NOT NULL "
        "AND document_number IS NOT NULL "
        "AND length(trim(document_number)) > 0)",
    )


def downgrade():
    db = op.get_bind()
    db.execute(
        sa.text(
            "LOCK TABLE order_bank_transfer_receipts IN ACCESS EXCLUSIVE MODE"
        )
    )
    if db.scalar(
        sa.text(
            "SELECT 1 FROM order_bank_transfer_receipts "
            "WHERE invoice_attempt_id IS NULL LIMIT 1"
        )
    ):
        raise RuntimeError("Preserve recorded bank transfers before downgrade")
    op.drop_constraint("ck_bank_receipt_source", TABLE, type_="check")
    op.alter_column(TABLE, "invoice_attempt_id", nullable=False)
    for name in ("paid_at", "document_number", "comment"):
        op.drop_column(TABLE, name)
