"""Reserve a registration reminder before crossing the provider boundary."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ugc_bot.domain.enums import MessengerType, UserStatus
from ugc_bot.infrastructure.db.creator_reminders import (
    ARCHIVE_AFTER,
    REMINDERS,
    registration_activity,
)
from ugc_bot.infrastructure.db.customer_workflow_models import SERIES
from ugc_bot.infrastructure.db.legal_evidence import LEGAL_EVIDENCE
from ugc_bot.infrastructure.db.models import BloggerProfileModel, UserModel
from ugc_bot.infrastructure.db.reminder_coordination import (
    lock_customer_reminders,
)
from ugc_bot.infrastructure.db.repositories.bot_availability import (
    BOT_UNAVAILABLE_EVENT,
    latest_bot_availability,
)


@dataclass(frozen=True)
class Reservation:
    user_id: UUID
    channel: str
    address: str
    locale: str
    instagram: bool
    second: bool
    at: datetime
    start_profile: bool = False
    title: str | None = None


def _invitations(at):
    """One current invitation per creator, including personal work links."""
    from ugc_bot.infrastructure.db.admin_markers import (
        is_test_order,
        order_archived,
    )
    from ugc_bot.infrastructure.db.creator_invite_models import INVITES
    from ugc_bot.infrastructure.db.dispatch_control import CONTROLS
    from ugc_bot.infrastructure.db.invite_handoff_models import (
        VISITS as PERSONAL,
    )
    from ugc_bot.infrastructure.db.models import ItemAssignmentModel
    from ugc_bot.infrastructure.db.models import OfferDispatchModel as D
    from ugc_bot.infrastructure.db.models import OrderModel as O
    from ugc_bot.infrastructure.db.offer_links import CONTACTS, VISITS
    from ugc_bot.infrastructure.db.repositories.invite_preview import (
        PREVIEW_CONSENT,
    )

    v, c, i, p = VISITS.c, CONTACTS.c, INVITES.c, PERSONAL.c
    cutoff = at - ARCHIVE_AFTER
    starts = sa.union_all(
        sa.select(
            v.user_id, v.order_id, v.opened_at, sa.false().label("personal")
        ).where(
            v.state == "waiting",
            sa.or_(
                v.contact_id.is_(None),
                sa.exists().where(
                    c.id == v.contact_id,
                    c.order_id == v.order_id,
                    c.created_at > cutoff,
                ),
            ),
        ),
        sa.select(p.user_id, i.order_id, p.opened_at, sa.true())
        .join(INVITES, i.id == p.invite_id)
        .where(
            i.expires_at > at,
            i.consented_at.is_(None),
            ~sa.exists().where(
                ItemAssignmentModel.paid_item_id == i.item_id,
                ItemAssignmentModel.valid_to.is_(None),
            ),
            i.consent_source.is_distinct_from(PREVIEW_CONSENT),
            sa.or_(i.target_id.is_(None), i.target_id == p.user_id),
        ),
    ).subquery()
    s = starts.c
    return (
        sa.select(
            s.user_id,
            s.opened_at,
            O.creator_offer_card["title"].as_string().label("title"),
        )
        .select_from(starts)
        .join(O, O.order_id == s.order_id)
        .where(
            s.opened_at > cutoff,
            O.advertiser_id != s.user_id,
            O.dispatch_stopped.is_(False),
            ~is_test_order(),
            ~order_archived(),
            sa.or_(
                O.status == "active",
                sa.and_(
                    ~s.personal,
                    O.status == "closed",
                    O.offer_reserve_until > at,
                ),
            ),
            sa.or_(O.offer_reserve_until.is_(None), O.offer_reserve_until > at),
            sa.or_(
                s.personal,
                O.creator_offer_card["title"].as_string().is_not(None),
            ),
            ~sa.exists().where(
                CONTROLS.c.order_id == s.order_id, CONTROLS.c.paused.is_(True)
            ),
            ~sa.exists().where(
                D.order_id == s.order_id, D.blogger_id == s.user_id
            ),
        )
        .distinct(s.user_id)
        .order_by(s.user_id, s.opened_at.desc(), s.order_id)
        .subquery()
    )


def _eligible(at: datetime, max_enabled: bool):
    p, u, history = BloggerProfileModel, UserModel, REMINDERS.c
    invite = _invitations(at)
    activity = sa.func.greatest(registration_activity(), invite.c.opened_at)
    telegram = sa.and_(
        u.telegram_id.op("~")(r"^[1-9][0-9]{0,15}$"),
        latest_bot_availability(MessengerType.TELEGRAM).is_distinct_from(
            BOT_UNAVAILABLE_EVENT
        ),
    )
    max_chat = sa.and_(
        sa.literal(max_enabled),
        u.max_id.is_not(None),
        u.max_chat_id.op("~")(r"^-?[1-9][0-9]{0,18}$"),
        latest_bot_availability(MessengerType.MAX).is_distinct_from(
            BOT_UNAVAILABLE_EVENT
        ),
    )
    use_max = sa.and_(
        max_chat,
        sa.or_(u.messenger_type == MessengerType.MAX, telegram.is_not(True)),
    )
    evidence = LEGAL_EVIDENCE.c
    last_choice = (
        sa.select(evidence.withdrawn_at)
        .where(
            evidence.subject_id == u.user_id, evidence.kind == "registration"
        )
        .order_by(evidence.recorded_at.desc())
        .limit(1)
        .correlate(u)
        .scalar_subquery()
    )
    return (
        sa.select(
            u.user_id,
            sa.case((use_max, "max"), else_="telegram").label("channel"),
            sa.case((use_max, u.max_chat_id), else_=u.telegram_id).label(
                "address"
            ),
            u.language,
            p.agreement_confirmed_at.is_not(None).label("instagram"),
            history.first_at.is_not(None).label("second"),
            p.user_id.is_(None).label("start_profile"),
            sa.func.coalesce(invite.c.opened_at, p.created_at).label("started"),
            invite.c.title,
        )
        .select_from(u)
        .outerjoin(p, u.user_id == p.user_id)
        .outerjoin(invite, invite.c.user_id == u.user_id)
        .outerjoin(REMINDERS, history.user_id == u.user_id)
        .where(
            sa.or_(p.user_id.is_not(None), invite.c.user_id.is_not(None)),
            u.status == UserStatus.ACTIVE,
            u.admin.is_(False),
            sa.or_(telegram, max_chat),
            last_choice.is_(None),
            ~sa.select(SERIES.c.user_id)
            .where(SERIES.c.user_id == u.user_id, SERIES.c.opted_out.is_(True))
            .exists(),
            sa.or_(
                p.agreement_confirmed_at.is_(None), p.confirmed.is_not(True)
            ),
            history.history_pending.is_not(True),
            history.second_at.is_(None),
            activity > at - ARCHIVE_AFTER,
            activity <= at - timedelta(days=1),
            sa.or_(
                history.first_at.is_(None),
                sa.and_(
                    history.first_state == "accepted",
                    history.first_at <= at - timedelta(days=1),
                    history.started_at <= at - timedelta(days=5),
                ),
            ),
        )
        .order_by(p.created_at, u.user_id)
    )


async def candidates(
    db: AsyncSession,
    at: datetime,
    max_enabled: bool,
    pilot: frozenset[UUID] | None = None,
):
    query = _eligible(at, max_enabled)
    if pilot is not None:
        query = query.where(UserModel.user_id.in_(pilot))
    return (await db.execute(query)).all()


async def reserve(
    db: AsyncSession, user_id: UUID, at: datetime, max_enabled: bool
) -> Reservation | None:
    await lock_customer_reminders(db, user_id)
    row = (
        await db.execute(
            _eligible(at, max_enabled).where(UserModel.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        return None
    history = REMINDERS.c
    statement: sa.Update | sa.Insert
    if row.second:
        statement = (
            REMINDERS.update()
            .where(history.user_id == user_id, history.second_at.is_(None))
            .values(second_at=at, second_state="reserved")
        )
    else:
        statement = (
            insert(REMINDERS)
            .values(
                user_id=user_id,
                started_at=row.started,
                first_at=at,
                first_state="reserved",
            )
            .on_conflict_do_update(
                index_elements=[history.user_id],
                set_={"first_at": at, "first_state": "reserved"},
                where=sa.and_(
                    history.first_at.is_(None),
                    history.history_pending.is_(False),
                ),
            )
        )
    if await db.scalar(statement.returning(history.user_id)) is None:
        return None
    return Reservation(
        user_id,
        row.channel,
        row.address,
        row.language or "ru",
        row.instagram,
        row.second,
        at,
        row.start_profile,
        row.title,
    )


async def finish(db: AsyncSession, item: Reservation, result: str) -> None:
    history = REMINDERS.c
    slot_time = history.second_at if item.second else history.first_at
    state = history.second_state if item.second else history.first_state
    await db.execute(
        REMINDERS.update()
        .where(
            history.user_id == item.user_id,
            slot_time == item.at,
            state == "reserved",
        )
        .values({state: result})
    )
