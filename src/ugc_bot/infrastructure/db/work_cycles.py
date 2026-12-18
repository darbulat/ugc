"""Only confirmed notifications within a round start its clock."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base

TIME = sa.DateTime(timezone=True)
CYCLES = sa.Table(
    "order_work_cycles",
    Base.metadata,
    sa.Column("cycle_id", sa.Uuid, primary_key=True),
    sa.Column("order_id", sa.Uuid, nullable=False),
    sa.Column("creator_id", sa.Uuid, nullable=False),
    sa.Column("client_id", sa.Uuid, nullable=False),
    sa.Column("phase", sa.String(16), nullable=False),
    sa.Column("started_at", TIME, nullable=False),
    sa.Column("next_at", TIME),
    sa.Column("finished_at", TIME),
    sa.Column("retired_at", TIME),
    sa.Column("renewed", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("review_note", sa.String(500)),
    sa.Column("reviewer", sa.String(150)),
    sa.Column("snapshot", sa.JSON, nullable=False),
    *[
        sa.Column(f"{s}_{attr}", TIME)
        for s in ("client", "creator")
        for attr in ("claim", "sent")
    ],
    sa.CheckConstraint(
        "phase IN ('waiting','working','confirming','problem',"
        "'undelivered','worked','not_agreed','silent','archive')"
    ),
)
sa.Index(
    "uq_work_current",
    CYCLES.c.order_id,
    CYCLES.c.creator_id,
    unique=True,
    postgresql_where=CYCLES.c.retired_at.is_(None),
)
sa.Index(
    "ix_work_due",
    CYCLES.c.next_at,
    postgresql_where=CYCLES.c.retired_at.is_(None),
)
