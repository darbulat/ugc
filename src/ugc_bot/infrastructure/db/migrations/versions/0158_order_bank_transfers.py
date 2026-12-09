"""Account for bank transfers separately from provider captures."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.order_bank_transfers import BANK_TRANSFERS

revision = "0158_order_bank_transfers"
down_revision = "0157_legal_evidence"
branch_labels = None
depends_on = None


def upgrade():
    BANK_TRANSFERS.create(op.get_bind())


def downgrade():
    db = op.get_bind()
    db.execute(
        sa.text(
            "LOCK TABLE order_bank_transfer_receipts IN ACCESS EXCLUSIVE MODE"
        )
    )
    if db.scalar(sa.select(BANK_TRANSFERS.c.order_id).limit(1)) is not None:
        raise RuntimeError("Cannot remove recorded bank transfers")
    BANK_TRANSFERS.drop(db)
