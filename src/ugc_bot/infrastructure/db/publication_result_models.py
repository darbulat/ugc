"""One report per paid assignment and its Telegram delivery receipts."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base

PILOT_ORDERS = sa.Table(
    "publication_pilot_orders",
    Base.metadata,
    sa.Column(
        "order_id",
        sa.Uuid,
        sa.ForeignKey("orders.order_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column(
        "client_id",
        sa.Uuid,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    ),
    sa.Column("result_days", sa.Integer, nullable=False),
    sa.CheckConstraint("result_days IN (3, 7, 14)"),
)

RESULTS = sa.Table(
    "publication_results",
    Base.metadata,
    sa.Column(
        "assignment_id",
        sa.Uuid,
        sa.ForeignKey("item_assignments.assignment_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("url", sa.String(2048)),
    sa.Column("source", sa.String(12)),
    sa.Column("submitted_by", sa.String(100)),
    sa.Column("submitted_at", sa.DateTime(timezone=True)),
    sa.Column("decision", sa.String(12)),
    sa.Column("decided_at", sa.DateTime(timezone=True)),
    sa.Column("reason", sa.String(500)),
    sa.Column("intro_attempted_at", sa.DateTime(timezone=True)),
    sa.Column("intro_message_id", sa.BigInteger),
    sa.Column(
        "intro_is_offer", sa.Boolean, nullable=False, server_default=sa.false()
    ),
    sa.Column("intro_chat", sa.BigInteger),
    sa.Column("reminder_attempted_at", sa.DateTime(timezone=True)),
    sa.Column("reminder_message_id", sa.BigInteger),
    sa.Column("reminder_chat", sa.BigInteger),
    sa.Column("review_attempted_at", sa.DateTime(timezone=True)),
    sa.Column("review_message_id", sa.BigInteger),
    sa.Column("review_chat", sa.BigInteger),
    sa.Column("edit_after", sa.DateTime(timezone=True)),
    sa.Column("creator_synced_state", sa.String(12)),
    sa.Column("customer_synced_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint("source IN ('creator', 'manager', 'admin')"),
    sa.CheckConstraint("decision IN ('accepted', 'problem')"),
    sa.CheckConstraint("(url IS NULL) = (submitted_at IS NULL)"),
    sa.CheckConstraint("(url IS NULL) = (source IS NULL)"),
    sa.CheckConstraint("(url IS NULL) = (submitted_by IS NULL)"),
    sa.CheckConstraint("(decision IS NULL) = (decided_at IS NULL)"),
    sa.CheckConstraint(
        "(decision IS NOT DISTINCT FROM 'problem') = (reason IS NOT NULL)"
    ),
    sa.CheckConstraint("decision IS NULL OR url IS NOT NULL"),
)
