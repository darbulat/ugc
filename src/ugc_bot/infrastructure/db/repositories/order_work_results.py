"""Store and read work outcomes against confirmed contact delivery."""

from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from ugc_bot.domain.enums import OrderStatus, UserStatus
from ugc_bot.infrastructure.db.collaboration_models import CollaborationModel
from ugc_bot.infrastructure.db.models import (
    ItemAssignmentModel,
    OrderItemModel,
    OrderModel,
    PaymentItemAllocationModel,
    UserModel,
)
from ugc_bot.infrastructure.db.order_result_models import (
    WORK_RESULT_NOTICES,
    WORK_RESULTS,
)
from ugc_bot.infrastructure.db.repositories.financial_items import _session
from ugc_bot.infrastructure.db.repositories.order_result_contacts import (
    confirmed_order_contacts,
)


def _rows(*, actor=None, order_id=None, creator_id=None):
    order = OrderModel
    scope = select(order.order_id).where(
        order.work_results_enabled.is_(True),
        order.status.in_((OrderStatus.ACTIVE, OrderStatus.CLOSED)),
    )
    if order_id is not None:
        scope = scope.where(order.order_id == order_id)
    contacts = confirmed_order_contacts(scope).subquery()
    creator = aliased(UserModel)
    client = aliased(UserModel)
    result = WORK_RESULTS.c
    statement = (
        select(
            contacts.c.order_id,
            contacts.c.creator_id,
            contacts.c.client_id,
            contacts.c.contact_at,
            order.status.label("order_status"),
            order.order_type,
            order.creator_offer_card,
            order.offer_text,
            creator.username.label("creator_name"),
            creator.telegram.label("creator_telegram"),
            creator.telegram_id.label("creator_chat"),
            creator.status.label("creator_status"),
            client.telegram_id.label("client_chat"),
            client.status.label("client_status"),
            *[
                column
                for column in result
                if column.name not in ("order_id", "creator_id")
            ],
        )
        .join(order, order.order_id == contacts.c.order_id)
        .join(creator, creator.user_id == contacts.c.creator_id)
        .join(client, client.user_id == contacts.c.client_id)
        .outerjoin(
            WORK_RESULTS,
            and_(
                result.order_id == contacts.c.order_id,
                result.creator_id == contacts.c.creator_id,
            ),
        )
    )
    if actor is not None:
        statement = statement.where(
            or_(actor == contacts.c.client_id, actor == contacts.c.creator_id)
        )
    if creator_id is not None:
        statement = statement.where(contacts.c.creator_id == creator_id)
    return statement


class OrderWorkResultsRepository:
    async def user(self, user_id, *, session):
        return await _session(session).scalar(
            select(UserModel)
            .where(UserModel.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )

    async def lock_order(self, order_id, *, session):
        return await _session(session).scalar(
            select(OrderModel.order_id)
            .where(
                OrderModel.order_id == order_id,
                OrderModel.work_results_enabled.is_(True),
            )
            .with_for_update()
        )

    async def list(self, actor_id, order_id, *, session):
        rows = await _session(session).execute(
            _rows(actor=actor_id, order_id=order_id).order_by(
                "contact_at", "creator_id"
            )
        )
        return rows.mappings().all()

    async def for_order(self, order_id, *, session):
        rows = await _session(session).execute(
            _rows(order_id=order_id).order_by("contact_at", "creator_id")
        )
        return rows.mappings().all()

    async def get(self, order_id, creator_id, *, session):
        row = await _session(session).execute(
            _rows(order_id=order_id, creator_id=creator_id)
        )
        return row.mappings().one_or_none()

    async def save(self, order_id, creator_id, changes, *, session):
        await _session(session).execute(
            insert(WORK_RESULTS)
            .values(order_id=order_id, creator_id=creator_id, **changes)
            .on_conflict_do_update(
                index_elements=[
                    WORK_RESULTS.c.order_id,
                    WORK_RESULTS.c.creator_id,
                ],
                set_=changes,
            )
        )

    async def pending(self, at, *, session, limit=30):
        cutoff = at - timedelta(days=7)
        rows = _rows().cte("eligible_order_work_results")
        notices = WORK_RESULT_NOTICES.c
        creator_unanswered = or_(
            rows.c.creator_answer.is_(None), rows.c.creator_answer == "working"
        )
        client_unanswered = or_(
            rows.c.client_answer.is_(None), rows.c.client_answer == "working"
        )
        creator_due = and_(
            rows.c.url.is_(None),
            creator_unanswered,
            client_unanswered,
        )
        creator_jobs = (
            select(
                rows.c.order_id,
                rows.c.creator_id.label("recipient_id"),
                rows.c.contact_at.label("contact_at"),
            )
            .where(
                creator_due,
                rows.c.contact_at <= cutoff,
                rows.c.creator_status == UserStatus.ACTIVE,
                rows.c.creator_chat.op("~")(r"^[1-9][0-9]*$"),
                ~select(notices.order_id)
                .where(
                    notices.order_id == rows.c.order_id,
                    notices.recipient_id == rows.c.creator_id,
                    notices.audience == "creator",
                )
                .exists(),
            )
            .order_by(rows.c.contact_at, rows.c.order_id, rows.c.creator_id)
            .limit(limit)
        )
        client_jobs = (
            select(
                rows.c.order_id,
                rows.c.client_id.label("recipient_id"),
                func.max(rows.c.contact_at).label("contact_at"),
            )
            .where(
                rows.c.order_status == OrderStatus.CLOSED,
                rows.c.client_status == UserStatus.ACTIVE,
                rows.c.client_chat.op("~")(r"^[1-9][0-9]*$"),
                ~select(notices.order_id)
                .where(
                    notices.order_id == rows.c.order_id,
                    notices.recipient_id == rows.c.client_id,
                    notices.audience == "client",
                )
                .exists(),
            )
            .group_by(rows.c.order_id, rows.c.client_id)
            .having(
                func.max(rows.c.contact_at) <= cutoff,
                func.count().filter(client_unanswered) > 0,
            )
            .order_by("contact_at", rows.c.order_id)
            .limit(limit)
        )
        db = _session(session)
        return [
            dict(row, audience=audience)
            for audience, query in (
                ("creator", creator_jobs),
                ("client", client_jobs),
            )
            for row in (await db.execute(query)).mappings()
        ]

    async def pending_financial_results(self, *, session, limit=30):
        result = WORK_RESULTS.c
        item = OrderItemModel
        assignment = ItemAssignmentModel
        collab = CollaborationModel
        rows = await _session(session).scalars(
            select(assignment.assignment_id)
            .select_from(WORK_RESULTS)
            .join(OrderModel, OrderModel.order_id == result.order_id)
            .join(item, item.order_id == result.order_id)
            .join(
                assignment,
                and_(
                    assignment.paid_item_id == item.paid_item_id,
                    assignment.creator_id == result.creator_id,
                    assignment.valid_to.is_(None),
                ),
            )
            .outerjoin(collab, collab.assignment_id == assignment.assignment_id)
            .where(
                OrderModel.work_results_enabled.is_(True),
                result.financial_assignment_id.is_(None),
                OrderModel.status.in_((OrderStatus.ACTIVE, OrderStatus.CLOSED)),
                item.captured_at.is_not(None),
                item.selection_state == "delivered",
                select(PaymentItemAllocationModel.allocation_key)
                .where(
                    PaymentItemAllocationModel.paid_item_id
                    == item.paid_item_id,
                    PaymentItemAllocationModel.order_id == item.order_id,
                    PaymentItemAllocationModel.component == "selection",
                )
                .exists(),
                or_(
                    collab.state.is_(None),
                    collab.state.not_in(
                        ("success_final", "available", "disputed", "rejected")
                    ),
                ),
                or_(
                    and_(
                        result.creator_answer == "worked",
                        result.client_answer.is_distinct_from("not_agreed"),
                        result.client_answer.is_distinct_from("problem"),
                    ),
                    and_(
                        result.client_answer == "worked",
                        result.creator_answer.is_distinct_from("not_agreed"),
                        result.creator_answer.is_distinct_from("problem"),
                    ),
                ),
            )
            .order_by(item.captured_at, assignment.assignment_id)
            .limit(limit)
        )
        return rows.all()

    async def claim(self, order_id, recipient_id, audience, at, *, session):
        return await _session(session).scalar(
            insert(WORK_RESULT_NOTICES)
            .values(
                order_id=order_id,
                recipient_id=recipient_id,
                audience=audience,
                claimed_at=at,
            )
            .on_conflict_do_nothing()
            .returning(WORK_RESULT_NOTICES.c.claimed_at)
        )

    async def acknowledge(
        self, order_id, recipient_id, audience, message_id, *, session
    ):
        notices = WORK_RESULT_NOTICES
        await _session(session).execute(
            update(notices)
            .where(
                notices.c.order_id == order_id,
                notices.c.recipient_id == recipient_id,
                notices.c.audience == audience,
                notices.c.message_id.is_(None),
            )
            .values(message_id=message_id)
        )
