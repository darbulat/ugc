"""Keep manual leads and pending Telegram visits outside paid selection."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.offer_links import CONTACTS, VISITS

revision = "0162_offer_links"
down_revision = "0161_contact_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    CONTACTS.create(db)
    VISITS.create(db)


def downgrade() -> None:
    db = op.get_bind()
    VISITS.drop(db)
    CONTACTS.drop(db)
