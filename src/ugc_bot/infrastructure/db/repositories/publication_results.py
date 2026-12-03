"""Persist the publication result of the current funded assignment."""

from sqlalchemy import and_, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert

from ugc_bot.domain.enums import OrderStatus
from ugc_bot.domain.publication_results import publication_deadline
from ugc_bot.infrastructure.db.creator_invite_models import INVITES
from ugc_bot.infrastructure.db.invite_handoff_models import STAFF_DELIVERIES
from ugc_bot.infrastructure.db.messenger_attribution import OFFER_CHANNELS
from ugc_bot.infrastructure.db.models import (
    ItemAssignmentModel,
    ManagerOrderModel,
    OrderItemModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.paid_selection_models import INTERESTS
from ugc_bot.infrastructure.db.publication_result_models import (
    PILOT_ORDERS,
    RESULTS,
)
from ugc_bot.infrastructure.db.replacement_models import TABLES as REPLACEMENTS
from ugc_bot.infrastructure.db.repositories.financial_items import _session
from ugc_bot.infrastructure.db.repositories.order_review import _order_team
from ugc_bot.infrastructure.db.repositories.orders import _to_order_entity
from ugc_bot.infrastructure.db.selection_delivery_models import (
    ACCEPTED,
    ATTEMPTS,
)

assignment = ItemAssignmentModel
item = OrderItemModel
order = OrderModel


def _context():
    staff_contact = (
        select(
            STAFF_DELIVERIES.c.accepted_at,
            INVITES.c.creator_name,
            INVITES.c.instagram,
        )
        .join(INVITES, INVITES.c.id == STAFF_DELIVERIES.c.delivery_id)
        .join(INTERESTS, INTERESTS.c.interest_id == INVITES.c.interest_id)
        .where(
            STAFF_DELIVERIES.c.paid_item_id == item.paid_item_id,
            STAFF_DELIVERIES.c.order_id == item.order_id,
            STAFF_DELIVERIES.c.client_id == order.advertiser_id,
            INTERESTS.c.assignment_id == assignment.assignment_id,
        )
        .correlate(item, assignment, order)
        .lateral()
    )
    replacement = REPLACEMENTS["allocations"]
    contacts = REPLACEMENTS["contacts"]
    replacement_contact = (
        select(contacts.c.recorded_at, contacts.c.contact)
        .join(
            replacement,
            replacement.c.replacement_id == contacts.c.replacement_id,
        )
        .where(
            replacement.c.assignment_id == assignment.assignment_id,
            contacts.c.actor_id == order.advertiser_id,
        )
        .correlate(assignment, order)
        .order_by(contacts.c.recorded_at, contacts.c.contact_id)
        .limit(1)
        .lateral()
    )
    contact_at = func.coalesce(
        ACCEPTED.c.accepted_at,
        staff_contact.c.accepted_at,
        replacement_contact.c.recorded_at,
    )
    return (
        select(
            assignment.assignment_id,
            assignment.creator_id,
            order.advertiser_id.label("client_id"),
            order.order_id,
            order.status.label("order_status"),
            order.creator_offer_card,
            order.order_type,
            PILOT_ORDERS.c.result_days,
            item.ordinal,
            UserModel.language,
            func.coalesce(
                func.nullif(
                    ATTEMPTS.c.source["creator_contact"][
                        "username"
                    ].as_string(),
                    "",
                ),
                func.nullif(staff_contact.c.creator_name, ""),
                func.nullif(
                    replacement_contact.c.contact["display_name"].as_string(),
                    "",
                ),
                UserModel.username,
            ).label("creator_name"),
            func.coalesce(
                ATTEMPTS.c.source["instagram_url"].as_string(),
                staff_contact.c.instagram,
                replacement_contact.c.contact["instagram_url"].as_string(),
            ).label("creator_instagram"),
            contact_at.label("contact_at"),
            *[column for column in RESULTS.c if column.name != "assignment_id"],
        )
        .select_from(assignment)
        .join(item, item.paid_item_id == assignment.paid_item_id)
        .join(order, order.order_id == item.order_id)
        .join(
            PILOT_ORDERS,
            (PILOT_ORDERS.c.order_id == order.order_id)
            & (PILOT_ORDERS.c.client_id == order.advertiser_id),
        )
        .join(UserModel, UserModel.user_id == assignment.creator_id)
        .outerjoin(
            ACCEPTED, ACCEPTED.c.assignment_id == assignment.assignment_id
        )
        .outerjoin(ATTEMPTS, ATTEMPTS.c.attempt_id == ACCEPTED.c.attempt_id)
        .outerjoin(staff_contact, true())
        .outerjoin(replacement_contact, true())
        .outerjoin(RESULTS, RESULTS.c.assignment_id == assignment.assignment_id)
        .where(
            assignment.valid_to.is_(None),
            order.status.in_((OrderStatus.ACTIVE, OrderStatus.CLOSED)),
            item.selection_state == "delivered",
            item.captured_at.is_not(None),
            contact_at.is_not(None),
        )
    )


class PublicationResultsRepository:
    async def list(self, user_id, *, session, order_id=None):
        statement = _context().where(
            or_(
                order.advertiser_id == user_id, assignment.creator_id == user_id
            )
        )
        if order_id is not None:
            statement = statement.where(order.order_id == order_id)
        rows = await _session(session).execute(
            statement.order_by(order.created_at.desc(), item.ordinal).limit(200)
        )
        return rows.mappings().all()

    async def manager_rows(self, user_id, order_id, *, session):
        team = (
            _order_team(order.order_id, order.advertiser_id)
            .where(ManagerOrderModel.user_id == user_id)
            .correlate(order)
        )
        rows = await _session(session).execute(
            _context()
            .where(order.order_id == order_id, team.exists())
            .order_by(item.ordinal)
        )
        return rows.mappings().all()

    async def is_manager(self, row, user_id, *, session):
        team = (
            _order_team(row["order_id"], row["client_id"])
            .where(ManagerOrderModel.user_id == user_id)
            .with_for_update(read=True, of=ManagerOrderModel)
        )
        return bool(await _session(session).scalar(team))

    async def reply_assignment(self, chat, mid, *, session):
        return await _session(session).scalar(
            select(RESULTS.c.assignment_id).where(
                and_(
                    RESULTS.c.intro_chat == chat,
                    RESULTS.c.intro_message_id == mid,
                )
                | and_(
                    RESULTS.c.reminder_chat == chat,
                    RESULTS.c.reminder_message_id == mid,
                )
            )
        )

    async def invite_destination(self, row, now, *, session):
        from ugc_bot.infrastructure.db.repositories.invite_handoff import (
            creator_destination,
        )

        db = _session(session)
        identity = await db.scalar(
            select(INVITES.c.id)
            .join(INTERESTS, INTERESTS.c.interest_id == INVITES.c.interest_id)
            .where(
                INTERESTS.c.assignment_id == row["assignment_id"],
                INVITES.c.creator_id == row["creator_id"],
            )
        )
        if identity:
            return await creator_destination(
                db, identity, row["creator_id"], now
            ) or ("", None)
        return None

    async def offer_for(self, row, *, session):
        db = _session(session)
        model = await db.get(OrderModel, row["order_id"])
        return _to_order_entity(model) if model else None

    async def offer_message(self, row, *, session):
        return await _session(session).scalar(
            select(OFFER_CHANNELS.c.creator_card_message_id).where(
                OFFER_CHANNELS.c.order_id == row["order_id"],
                OFFER_CHANNELS.c.blogger_id == row["creator_id"],
                OFFER_CHANNELS.c.telegram_sent_at.is_not(None),
                OFFER_CHANNELS.c.max_sent_at.is_(None),
                OFFER_CHANNELS.c.response_channel == "telegram",
            )
        )

    async def creator_row(self, order_id, creator_id, *, session):
        rows = await _session(session).execute(
            _context().where(
                order.order_id == order_id, assignment.creator_id == creator_id
            )
        )
        return rows.mappings().one_or_none()

    async def creator_has_results(self, creator_id, client_id, *, session):
        statement = _context().where(
            assignment.creator_id == creator_id,
            order.advertiser_id == client_id,
        )
        return bool(await _session(session).scalar(select(statement.exists())))

    async def for_order(self, order_id, *, session):
        rows = await _session(session).execute(
            _context().where(order.order_id == order_id).order_by(item.ordinal)
        )
        return rows.mappings().all()

    async def get(self, assignment_id, *, session, lock=False):
        statement = _context().where(assignment.assignment_id == assignment_id)
        if lock:
            # Replacement locks the same stable position.
            statement = statement.with_for_update(of=item)
        return (
            (await _session(session).execute(statement))
            .mappings()
            .one_or_none()
        )

    async def initialize(self, row, *, session):
        await _session(session).execute(
            insert(RESULTS)
            .values(
                assignment_id=row["assignment_id"],
                due_at=publication_deadline(
                    row["contact_at"], row["result_days"]
                ),
            )
            .on_conflict_do_nothing(index_elements=[RESULTS.c.assignment_id])
        )

    async def change(self, assignment_id, *, session, **values):
        await _session(session).execute(
            update(RESULTS)
            .where(RESULTS.c.assignment_id == assignment_id)
            .values(**values)
        )

    async def user(self, user_id, *, session):
        result = await _session(session).execute(
            select(
                UserModel.user_id,
                UserModel.telegram_id,
                UserModel.max_id,
                UserModel.status,
            ).where(UserModel.user_id == user_id)
        )
        return result.one_or_none()

    async def recipient(self, user_id, *, session):
        user = await self.user(user_id, session=session)
        return (
            user.telegram_id
            if user is not None and user.status in {"active", "pause"}
            else None
        )

    async def pending(self, client_id, now, *, session, limit=30):
        rows = await _session(session).execute(
            _context()
            .where(
                order.advertiser_id == client_id,
                or_(
                    and_(
                        RESULTS.c.url.is_(None),
                        RESULTS.c.intro_attempted_at.is_(None),
                    ),
                    and_(
                        or_(
                            RESULTS.c.edit_after.is_(None),
                            RESULTS.c.edit_after <= now,
                        ),
                        or_(
                            and_(
                                RESULTS.c.intro_is_offer.is_(True),
                                RESULTS.c.url.is_(None),
                                RESULTS.c.creator_synced_state.is_distinct_from(
                                    "waiting"
                                ),
                            ),
                            and_(
                                RESULTS.c.url.is_not(None),
                                RESULTS.c.creator_synced_state.is_distinct_from(
                                    func.coalesce(RESULTS.c.decision, "review")
                                ),
                            ),
                        ),
                    ),
                    and_(
                        RESULTS.c.decision.is_not(None),
                        RESULTS.c.review_message_id.is_not(None),
                        RESULTS.c.customer_synced_at.is_(None),
                        or_(
                            RESULTS.c.edit_after.is_(None),
                            RESULTS.c.edit_after <= now,
                        ),
                    ),
                    and_(
                        RESULTS.c.url.is_(None),
                        RESULTS.c.reminder_attempted_at.is_(None),
                        RESULTS.c.due_at < now,
                    ),
                    and_(
                        RESULTS.c.url.is_not(None),
                        RESULTS.c.decision.is_(None),
                        RESULTS.c.review_attempted_at.is_(None),
                    ),
                ),
            )
            .order_by(item.ordinal, assignment.assignment_id)
            .limit(limit)
        )
        return rows.mappings().all()
