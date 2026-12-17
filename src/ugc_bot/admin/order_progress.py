"""Batch counts of filled positions and unique transferred contacts."""

from dataclasses import dataclass

from sqlalchemy import String, case, cast, func, literal, or_, select, union_all

from ugc_bot.admin.manual_deliveries import (
    delivery_schema,
    manual_delivery_rows,
)
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.models import (
    InteractionModel,
    ItemAssignmentModel,
    OrderItemModel,
    OrderModel,
)
from ugc_bot.infrastructure.db.offer_links import CONTACTS
from ugc_bot.infrastructure.db.order_selection import (
    picked_order_count,
    use_financial_positions,
)
from ugc_bot.infrastructure.db.replacement_models import TABLES as REPLACEMENTS
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    delivered_author_rows,
)
from ugc_bot.infrastructure.db.selection_delivery_models import ACCEPTED


@dataclass(frozen=True, slots=True)
class OrderProgress:
    picked_count: int
    transferred_count: int
    manual_count: int = 0


async def load_async_order_progress(session, orders):
    order_ids = [order.order_id for order in orders]
    if not order_ids:
        return {}
    return await session.run_sync(load_order_progress, order_ids)


def admin_picked_order_count(manual=None, *, include_direct=True):
    if manual is None:
        return picked_order_count(include_direct=include_direct)
    assigned = (
        select(ItemAssignmentModel.assignment_id)
        .where(
            ItemAssignmentModel.paid_item_id == OrderItemModel.paid_item_id,
            ItemAssignmentModel.valid_to.is_(None),
        )
        .exists()
    )
    handed_off = (
        select(manual.c.item_id)
        .where(manual.c.item_id == OrderItemModel.paid_item_id)
        .exists()
    )
    filled = (
        select(func.count())
        .select_from(OrderItemModel)
        .where(
            OrderItemModel.order_id == OrderModel.order_id,
            or_(assigned, handed_off),
        )
        .correlate(OrderModel)
        .scalar_subquery()
    )
    return case(
        (use_financial_positions(), filled),
        else_=picked_order_count(include_direct=include_direct),
    )


def admin_picked_order_sort(session):
    installed, manual_available = delivery_schema(session, {CONTACTS.name})
    manual = manual_delivery_rows().subquery() if manual_available else None
    return admin_picked_order_count(
        manual, include_direct=CONTACTS.name in installed
    )


def load_order_progress(session, order_ids):
    if not order_ids:
        return {}
    tables = {
        TRANSFERS.name,
        ACCEPTED.name,
        REPLACEMENTS["allocations"].name,
        REPLACEMENTS["contacts"].name,
    }
    interactions = InteractionModel.__tablename__

    installed, manual_available = delivery_schema(
        session, tables | {interactions, CONTACTS.name}
    )
    if not tables <= installed:
        return {}
    authors = delivered_author_rows(
        order_ids, include_interactions=interactions in installed
    )
    sources = [
        select(
            authors.c.order_id,
            cast(authors.c.creator_id, String).label("creator_key"),
            literal(0).label("manual"),
        )
    ]
    manual = manual_delivery_rows(order_ids).cte() if manual_available else None
    from ugc_bot.admin.manual_deliveries import direct_contacts

    handoffs = [manual] if manual is not None else []
    if (
        CONTACTS.name in installed
        and session.get_bind().dialect.name == "postgresql"
    ):
        handoffs.append(direct_contacts(order_ids).subquery())
    for source in handoffs:
        sources.append(
            select(
                source.c.order_id,
                func.coalesce(
                    cast(source.c.user_id, String),
                    literal("instagram:") + func.lower(source.c.instagram),
                ).label("creator_key"),
                literal(1).label("manual"),
            )
        )
    combined = union_all(*sources).subquery()
    unique = (
        select(
            combined.c.order_id,
            combined.c.creator_key,
            func.max(combined.c.manual).label("manual"),
        )
        .group_by(combined.c.order_id, combined.c.creator_key)
        .subquery()
    )
    scope = OrderModel.order_id.in_(order_ids)
    if interactions not in installed:
        scope &= use_financial_positions()
    rows = session.execute(
        select(
            OrderModel.order_id,
            func.count(unique.c.creator_key),
            admin_picked_order_count(
                manual, include_direct=CONTACTS.name in installed
            ),
            func.coalesce(func.sum(unique.c.manual), 0),
        )
        .outerjoin(unique, unique.c.order_id == OrderModel.order_id)
        .where(scope)
        .group_by(OrderModel.order_id)
    )
    return {
        order_id: OrderProgress(int(picked), int(transferred), int(manual))
        for order_id, transferred, picked, manual in rows
    }
