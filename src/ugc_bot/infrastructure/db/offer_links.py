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
    sa.Column("in_main", sa.Boolean, nullable=False, server_default=sa.false()),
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


async def available(db, order):
    from ugc_bot.application.creator_offer_cards import (
        validate_creator_card_activation,
    )
    from ugc_bot.domain.offer_intake import roster_open
    from ugc_bot.infrastructure.db.admin_markers import (
        is_test_order,
        order_archived,
    )
    from ugc_bot.infrastructure.db.dispatch_control import CONTROLS
    from ugc_bot.infrastructure.db.models import OrderModel

    if not (order and roster_open(order) and order.creator_offer_card):
        return False
    try:
        validate_creator_card_activation(order)
    except ValueError:
        return False
    if await db.scalar(
        sa.select(OrderModel.order_id).where(
            OrderModel.order_id == order.order_id,
            is_test_order() | order_archived(),
        )
    ):
        return False
    return not await db.scalar(
        sa.select(CONTROLS.c.paused).where(
            CONTROLS.c.order_id == order.order_id
        )
    )


async def manual_member(db, order_id, profile):
    from ugc_bot.domain.creator_invites import instagram_handle

    if not profile or not profile.confirmed:
        return False
    try:
        handle = instagram_handle(profile.instagram_url or "")
    except ValueError:
        return False
    return bool(
        await db.scalar(
            sa.select(CONTACTS.c.id).where(
                CONTACTS.c.order_id == order_id,
                CONTACTS.c.instagram == handle,
                CONTACTS.c.in_main.is_(True),
            )
        )
    )
