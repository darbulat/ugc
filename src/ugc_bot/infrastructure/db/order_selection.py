"""Shared count of assigned positions for an order."""

from sqlalchemy import case, func, select

from ugc_bot.infrastructure.db.models import (
    ItemAssignmentModel,
    OfferDispatchModel,
    OrderItemModel,
    OrderModel,
)


def manual_slots(order_id):
    from ugc_bot.infrastructure.db.offer_links import CONTACTS

    # Reserve during delivery, including an uncertain provider outcome.
    return (
        select(func.count())
        .select_from(CONTACTS)
        .where(CONTACTS.c.order_id == order_id, CONTACTS.c.in_main.is_(True))
        .correlate(OrderModel)
        .scalar_subquery()
    )


def picked_order_count(*, include_direct=True):
    positions = (
        select(func.count())
        .select_from(ItemAssignmentModel)
        .join(
            OrderItemModel,
            OrderItemModel.paid_item_id == ItemAssignmentModel.paid_item_id,
        )
        .where(
            OrderItemModel.order_id == OrderModel.order_id,
            ItemAssignmentModel.valid_to.is_(None),
        )
        .correlate(OrderModel)
        .scalar_subquery()
    )
    responses = (
        select(func.count())
        .select_from(OfferDispatchModel)
        .where(
            OfferDispatchModel.order_id == OrderModel.order_id,
            OfferDispatchModel.in_offer.is_(True),
        )
        .correlate(OrderModel)
        .scalar_subquery()
    )
    if include_direct:
        responses = responses + manual_slots(OrderModel.order_id)
    return case(
        (use_financial_positions(), positions),
        else_=responses,
    )


def use_financial_positions():
    return OrderModel.financial_version.is_not(
        None
    ) & OrderModel.complimentary.is_(False)


async def filled_count(db, oid):
    """Use the same manual and assigned slots in the order list and admin."""
    from ugc_bot.admin.order_progress import admin_picked_order_sort

    count = await db.run_sync(admin_picked_order_sort)
    return await db.scalar(select(count).where(OrderModel.order_id == oid)) or 0
