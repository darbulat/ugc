"""Store and read work outcomes against confirmed contact delivery."""

from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from ugc_bot.domain.enums import OrderStatus
from ugc_bot.infrastructure.db.collaboration_models import CollaborationModel
from ugc_bot.infrastructure.db.models import (
    ItemAssignmentModel,
    OrderItemModel,
    OrderModel,
    PaymentItemAllocationModel,
    UserModel,
)
from ugc_bot.infrastructure.db.order_result_models import (
    WORK_RESULTS,
)
from ugc_bot.infrastructure.db.repositories.financial_items import _session
from ugc_bot.infrastructure.db.repositories.order_result_contacts import (
    confirmed_order_contacts,
)
from ugc_bot.infrastructure.db.work_cycles import CYCLES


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
    # A claim or dispute opened under agreed contract terms has its own
    # deadlines. Leave it on its original path and do not request new votes.
    existing = (
        select(CollaborationModel.assignment_id)
        .join(
            ItemAssignmentModel,
            ItemAssignmentModel.assignment_id
            == CollaborationModel.assignment_id,
        )
        .where(
            CollaborationModel.order_id == contacts.c.order_id,
            CollaborationModel.creator_id == contacts.c.creator_id,
            ItemAssignmentModel.valid_to.is_(None),
            CollaborationModel.state.not_in(("assigned", "in_progress")),
        )
        .exists()
    )
    statement = (
        select(
            existing.label("contract_handled"),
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
            creator.max_id.label("creator_max"),
            creator.messenger_type.label("creator_platform"),
            client.max_id.label("client_max"),
            client.messenger_type.label("client_platform"),
            *[
                c
                for c in CYCLES.c
                if c.name
                not in (
                    "order_id",
                    "creator_id",
                    "client_id",
                    "snapshot",
                    "retired_at",
                )
            ],
            CYCLES.c.client_id.label("cycle_client"),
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
            CYCLES,
            and_(
                CYCLES.c.order_id == contacts.c.order_id,
                CYCLES.c.creator_id == contacts.c.creator_id,
                CYCLES.c.retired_at.is_(None),
            ),
        )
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

    async def store_cycle(self, row, values, at, *, session):
        db = _session(session)
        if values["cycle_id"] != row.get("cycle_id"):
            if row.get("cycle_id"):
                await db.execute(
                    update(CYCLES)
                    .where(CYCLES.c.cycle_id == row["cycle_id"])
                    .values(retired_at=at)
                )
            await db.execute(
                insert(CYCLES).values(
                    order_id=row["order_id"],
                    creator_id=row["creator_id"],
                    client_id=row["client_id"],
                    **values,
                )
            )
        else:
            await db.execute(
                update(CYCLES)
                .where(CYCLES.c.cycle_id == row["cycle_id"])
                .values(**values)
            )

    async def pending(self, at, *, session, limit=30):
        rows = _rows().subquery().c
        due = func.coalesce(rows.next_at, rows.contact_at)
        query = (
            select(rows.order_id)
            .where(
                rows.financial_assignment_id.is_(None),
                ~rows.contract_handled,
                or_(
                    rows.next_at <= at,
                    and_(
                        rows.cycle_id.is_(None),
                        or_(
                            rows.contact_at <= at - timedelta(days=7),
                            rows.creator_answer.is_not(None),
                            rows.client_answer.is_not(None),
                        ),
                    ),
                ),
            )
            .group_by(rows.order_id)
            .order_by(func.min(due), rows.order_id)
            .limit(limit)
        )
        return (await _session(session).scalars(query)).all()

    async def receipt(self, ids, side, sent_at, *, session):
        c = CYCLES.c
        await _session(session).execute(
            update(CYCLES)
            .where(
                c.cycle_id.in_(ids),
                c.retired_at.is_(None),
                c.phase.in_(("waiting", "confirming")),
                c[f"{side}_claim"].is_not(None),
                c[f"{side}_sent"].is_(None),
            )
            .values(**{f"{side}_sent": sent_at, "next_at": sent_at})
        )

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
                        (
                            "success_final",
                            "available",
                            "disputed",
                            "rejected",
                            "success_claimed",
                            "unconfirmed_expired",
                        )
                    ),
                ),
                select(CYCLES.c.cycle_id)
                .where(
                    CYCLES.c.order_id == result.order_id,
                    CYCLES.c.creator_id == result.creator_id,
                    CYCLES.c.client_id == OrderModel.advertiser_id,
                    CYCLES.c.retired_at.is_(None),
                    CYCLES.c.phase == "worked",
                    CYCLES.c.finished_at >= assignment.valid_from,
                    CYCLES.c.finished_at >= item.captured_at,
                )
                .exists(),
            )
            .order_by(item.captured_at, assignment.assignment_id)
            .limit(limit)
        )
        return rows.all()
