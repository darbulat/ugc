"""Bounded, owner-scoped order pages read saved payment and position facts."""

from uuid import UUID

from sqlalchemy import func, select

from ugc_bot.domain.enums import InteractionStatus
from ugc_bot.domain.order_display import public_order_number
from ugc_bot.infrastructure.db.collaboration_models import CollaborationModel
from ugc_bot.infrastructure.db.models import (
    InteractionModel,
    ItemAssignmentModel,
    OrderItemModel,
    OrderModel,
)
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    delivered_count,
    delivered_counts,
)
from ugc_bot.infrastructure.db.repositories.customer_workflows import (
    SqlAlchemyCustomerWorkflowRepository,
)
from ugc_bot.infrastructure.db.repositories.financial_items import _session


class SqlAlchemyClientOrderViewRepository:
    async def payment_state(self, order_id: UUID, *, session: object) -> str:
        workflow = SqlAlchemyCustomerWorkflowRepository()
        return await workflow.order_list_payment_state(
            order_id, session=session, display_receipts=True
        )

    async def _progress(self, order, session, delivered, assigned):
        db = _session(session)
        if order.financial_version and not order.complimentary:
            active = (
                select(ItemAssignmentModel.assignment_id)
                .join(
                    OrderItemModel,
                    OrderItemModel.paid_item_id
                    == ItemAssignmentModel.paid_item_id,
                )
                .where(
                    OrderItemModel.order_id == order.order_id,
                    ItemAssignmentModel.valid_to.is_(None),
                )
            )
            if assigned is None:
                assigned = await db.scalar(
                    select(func.count()).select_from(active.subquery())
                )
            completed = await db.scalar(
                select(func.count())
                .select_from(CollaborationModel)
                .where(
                    CollaborationModel.order_id == order.order_id,
                    CollaborationModel.assignment_id.in_(active),
                    CollaborationModel.state.in_(
                        ("success_final", "available")
                    ),
                )
            )
        else:
            if assigned is None:
                assigned = await db.scalar(
                    select(func.count())
                    .select_from(InteractionModel)
                    .where(
                        InteractionModel.order_id == order.order_id,
                        InteractionModel.status != InteractionStatus.DELETED,
                    )
                )
            completed = await db.scalar(
                select(func.count())
                .select_from(InteractionModel)
                .where(
                    InteractionModel.order_id == order.order_id,
                    InteractionModel.status == InteractionStatus.OK,
                )
            )
        return {
            "assigned": assigned or 0,
            "delivered": delivered,
            "completed": completed or 0,
            "total": order.bloggers_needed,
        }

    async def _summary(self, order, session, *, delivered=None, assigned=None):
        db = _session(session)
        payment = await self.payment_state(order.order_id, session=db)
        totals = (
            await db.execute(
                select(
                    func.coalesce(func.sum(OrderItemModel.selection_minor), 0),
                    func.coalesce(
                        func.sum(OrderItemModel.accompaniment_minor), 0
                    ),
                    func.min(OrderItemModel.selection_due_at),
                ).where(OrderItemModel.order_id == order.order_id)
            )
        ).one()
        transfer = None
        if payment == "paid":
            from ugc_bot.infrastructure.db.order_bank_transfers import (
                BANK_TRANSFERS,
                FIRST_ORDER,
            )

            transfer = await db.scalar(
                select(BANK_TRANSFERS.c.amount_minor)
                .join(
                    OrderModel, OrderModel.order_id == BANK_TRANSFERS.c.order_id
                )
                .where(
                    OrderModel.order_id == order.order_id,
                    OrderModel.created_at >= FIRST_ORDER,
                )
            )
        if order.complimentary:
            totals = (0, 0, None)
        if delivered is None:
            delivered = await delivered_count(db, order.order_id)
        progress = await self._progress(order, session, delivered, assigned)
        status = order.status.value
        customer_status = (
            "selecting"
            if status == "active" and progress["assigned"] < progress["total"]
            else status
        )
        return {
            "order_id": str(order.order_id),
            "public_number": public_order_number(order.order_id),
            "status": status,
            "customer_status": customer_status,
            "work_results_enabled": order.work_results_enabled,
            "public_title": order.offer_text.strip().splitlines()[0][:120]
            if order.offer_text.strip()
            else order.product_link,
            "product_link": order.product_link,
            "offer_text": order.offer_text,
            "price": float(order.price),
            "order_type": order.order_type.value,
            "created_at": order.created_at.isoformat(),
            "financial_version": None
            if order.complimentary
            else order.financial_version,
            "bloggers_needed": order.bloggers_needed,
            "deadlines": order.deadlines,
            "selection_due_at": totals[2].isoformat() if totals[2] else None,
            "payment_state": payment,
            "progress": progress,
            "selection_base_minor": totals[0],
            "accompaniment_minor": totals[1],
            "total_minor": transfer or totals[0] + totals[1],
            "currency_symbol": "₽"
            if order.currency == "RUB"
            else order.currency,
            "payment_link": "",
        }

    async def page(self, owner_id, page, limit, status, *, session):
        db = _session(session)
        conditions = [OrderModel.advertiser_id == owner_id]
        if status:
            conditions.append(OrderModel.status == status)
        count = (
            await db.scalar(
                select(func.count()).select_from(OrderModel).where(*conditions)
            )
            or 0
        )
        rows = (
            await db.scalars(
                select(OrderModel)
                .where(*conditions)
                .order_by(OrderModel.created_at.desc(), OrderModel.order_id)
                .offset(page * limit)
                .limit(limit)
            )
        ).all()
        from ugc_bot.admin.order_progress import load_async_order_progress
        from ugc_bot.infrastructure.db.models import OfferDispatchModel
        from ugc_bot.infrastructure.db.work_cities import current_order

        progress = await load_async_order_progress(
            db, [row for row in rows if current_order(row)]
        )
        legacy = [row.order_id for row in rows if row.order_id not in progress]
        counts = await delivered_counts(db, legacy) if legacy else {}
        # An older manual introduction may exist without a dispatch record.
        fallback = [
            row.order_id
            for row in rows
            if row.order_id in progress
            and not row.financial_version
            and not progress[row.order_id].picked_count
        ]
        tracked = (
            set(
                await db.scalars(
                    select(OfferDispatchModel.order_id)
                    .where(OfferDispatchModel.order_id.in_(fallback))
                    .distinct()
                )
            )
            if fallback
            else set()
        )
        items = []
        for order in rows:
            oid = order.order_id
            item = progress.get(oid)
            items.append(
                await self._summary(
                    order,
                    session,
                    delivered=item.transferred_count
                    if item
                    else counts.get(oid, 0),
                    assigned=item.picked_count
                    if item and (oid not in fallback or oid in tracked)
                    else None,
                )
            )
        return {
            "orders": items,
            "total": count,
            "page": page,
            "has_more": (page + 1) * limit < count,
        }
