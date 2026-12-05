"""Store explicit legal choices separately from registration milestones."""

from alembic import op

from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE

revision = "0157_legal_evidence"
down_revision = "0156_publication_orders"
branch_labels = None
depends_on = None


def upgrade():
    LEGAL_EVIDENCE.create(op.get_bind())


def downgrade():
    LEGAL_EVIDENCE.drop(op.get_bind())
