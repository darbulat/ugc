"""Confirmed contact handoffs for one result per order and creator."""

from sqlalchemy import func, select, union_all

from ugc_bot.domain.enums import InteractionStatus, OrderStatus
from ugc_bot.infrastructure.db.creator_invite_models import INVITES
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.invite_handoff_models import STAFF_DELIVERIES
from ugc_bot.infrastructure.db.models import (
    InteractionModel,
    ItemAssignmentModel,
    OfferDispatchModel,
    OrderItemModel,
    OrderModel,
)
from ugc_bot.infrastructure.db.paid_selection_models import INTERESTS
from ugc_bot.infrastructure.db.replacement_models import TABLES as REPLACEMENTS
from ugc_bot.infrastructure.db.selection_delivery_models import ACCEPTED


def interaction_contacts(order_ids):
    """A dispatch alone does not establish a main-roster introduction."""
    interactions = InteractionModel.__table__
    dispatches = OfferDispatchModel.__table__
    return (
        select(
            interactions.c.order_id,
            interactions.c.blogger_id.label("creator_id"),
            interactions.c.advertiser_id.label("client_id"),
            interactions.c.created_at.label("contact_at"),
        )
        .join(
            dispatches,
            (dispatches.c.order_id == interactions.c.order_id)
            & (dispatches.c.blogger_id == interactions.c.blogger_id),
        )
        .where(
            interactions.c.order_id.in_(order_ids),
            interactions.c.status != InteractionStatus.DELETED,
            dispatches.c.accepted.is_(True),
            dispatches.c.in_offer.is_(True),
        )
    )


def confirmed_order_contacts(order_ids):
    """Use recorded handoffs as evidence of contact delivery."""
    orders = OrderModel.__table__
    assignments = ItemAssignmentModel.__table__
    items = OrderItemModel.__table__
    replacements = REPLACEMENTS["allocations"]
    replacement_contacts = REPLACEMENTS["contacts"]

    paid = select(
        ACCEPTED.c.order_id,
        ACCEPTED.c.creator_id,
        ACCEPTED.c.client_id,
        ACCEPTED.c.accepted_at.label("contact_at"),
    ).where(ACCEPTED.c.order_id.in_(order_ids))

    staff = (
        select(
            STAFF_DELIVERIES.c.order_id,
            assignments.c.creator_id,
            STAFF_DELIVERIES.c.client_id,
            STAFF_DELIVERIES.c.accepted_at.label("contact_at"),
        )
        .join(INVITES, INVITES.c.id == STAFF_DELIVERIES.c.delivery_id)
        .join(INTERESTS, INTERESTS.c.interest_id == INVITES.c.interest_id)
        .join(
            assignments,
            assignments.c.assignment_id == INTERESTS.c.assignment_id,
        )
        .where(
            STAFF_DELIVERIES.c.order_id.in_(order_ids),
            assignments.c.paid_item_id == STAFF_DELIVERIES.c.paid_item_id,
        )
    )

    replacement = (
        select(
            items.c.order_id,
            assignments.c.creator_id,
            replacement_contacts.c.actor_id.label("client_id"),
            replacement_contacts.c.recorded_at.label("contact_at"),
        )
        .select_from(replacement_contacts)
        .join(
            replacements,
            replacements.c.replacement_id
            == replacement_contacts.c.replacement_id,
        )
        .join(
            assignments,
            assignments.c.assignment_id == replacements.c.assignment_id,
        )
        .join(items, items.c.paid_item_id == assignments.c.paid_item_id)
        .where(items.c.order_id.in_(order_ids))
    )

    manual = select(
        TRANSFERS.c.order_id,
        TRANSFERS.c.creator_id,
        TRANSFERS.c.client_id,
        TRANSFERS.c.sent_at.label("contact_at"),
    ).where(TRANSFERS.c.order_id.in_(order_ids), TRANSFERS.c.state == "sent")

    evidence = union_all(
        paid, staff, replacement, manual, interaction_contacts(order_ids)
    ).subquery()
    return (
        select(
            evidence.c.order_id,
            evidence.c.creator_id,
            evidence.c.client_id,
            func.min(evidence.c.contact_at).label("contact_at"),
        )
        .join(orders, orders.c.order_id == evidence.c.order_id)
        .where(
            orders.c.status.in_((OrderStatus.ACTIVE, OrderStatus.CLOSED)),
            orders.c.advertiser_id == evidence.c.client_id,
            evidence.c.contact_at.is_not(None),
            evidence.c.creator_id != evidence.c.client_id,
        )
        .group_by(
            evidence.c.order_id, evidence.c.creator_id, evidence.c.client_id
        )
    )
