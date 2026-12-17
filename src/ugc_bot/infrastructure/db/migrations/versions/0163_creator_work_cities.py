"""Store additional confirmed work locations separately from home."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.work_cities import CITIES

revision = "0163_creator_work_cities"
down_revision = "0162_offer_links"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    db.execute(sa.text("SET LOCAL lock_timeout = '3s'"))
    CITIES.create(db)


def downgrade():
    db = op.get_bind()
    db.execute(
        sa.text("LOCK TABLE creator_work_cities IN ACCESS EXCLUSIVE MODE")
    )
    if db.scalar(sa.select(CITIES.c.user_id).limit(1)) is not None:
        raise RuntimeError("Preserve saved creator cities before downgrade")
    CITIES.drop(db)
