"""Private intake for public offer links. No reservation or billing on visit."""

import sqlalchemy as sa

from ugc_bot.infrastructure.db.base import Base

CONTACTS = sa.Table(
    "offer_link_contacts",
    Base.metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column(
        "order_id", sa.Uuid, sa.ForeignKey("orders.order_id"), nullable=False
    ),
    sa.Column("instagram", sa.String(30), nullable=False),
    sa.Column("telegram", sa.String(32), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("consent", sa.String(16)),
    sa.Column("state", sa.String(12), nullable=False),
    sa.UniqueConstraint("order_id", "instagram"),
    sa.UniqueConstraint("order_id", "telegram"),
    sa.CheckConstraint(
        "state IN ('saved','sending','sent','failed','unknown')"
    ),
    sa.CheckConstraint("state='saved' OR consent IS NOT NULL"),
)

VISITS = sa.Table(
    "offer_link_visits",
    Base.metadata,
    sa.Column(
        "order_id", sa.Uuid, sa.ForeignKey("orders.order_id"), primary_key=True
    ),
    sa.Column(
        "user_id",
        sa.Uuid,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("contact_id", sa.Uuid, sa.ForeignKey(CONTACTS.c.id)),
    sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("state", sa.String(16), nullable=False),
    sa.Index("ix_offer_link_waiting", "state", "opened_at"),
)
