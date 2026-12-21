"""Create invitations and accept them through the normal paid allocation."""

import re
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, exists, func, or_, select, text

from ugc_bot.domain.creator_invites import instagram_handle
from ugc_bot.domain.enums import OrderStatus
from ugc_bot.infrastructure.db.creator_invite_models import INVITES
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    ItemAssignmentModel,
    ManagerOrderModel,
    OrderItemModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.paid_selection_models import INTERESTS, JOBS
from ugc_bot.infrastructure.db.repositories.bot_availability import (
    creator_directory_status,
)
from ugc_bot.infrastructure.db.repositories.invite_preview import (
    preview_item,
    preview_order,
)


async def invitations_available(db):
    # Ordinary paid delivery also runs against historical schemas before 0135.
    return await db.scalar(select(func.to_regclass(INVITES.name))) is not None


def staff_consent_available():
    return text(
        "EXISTS (SELECT 1 FROM pg_attribute WHERE "
        "attrelid = to_regclass('order_creator_invites') "
        "AND attname = 'reported_at' AND NOT attisdropped)"
    )


def free_positions(order_id):
    return select(OrderItemModel).where(
        OrderItemModel.order_id == order_id,
        or_(
            and_(
                OrderItemModel.captured_at.is_not(None),
                OrderItemModel.selection_state == "paid",
            ),
            preview_item(),
        ),
        ~exists().where(
            ItemAssignmentModel.paid_item_id == OrderItemModel.paid_item_id
        ),
    )


def _outstanding(at):
    """Unconfirmed links expire. Staff-recorded consent keeps its position."""
    return and_(
        INVITES.c.consented_at.is_(None),
        or_(INVITES.c.reported_at.is_not(None), INVITES.c.expires_at > at),
    )


def _pending_invite(order_id, at):
    # A normal response can fill a place while its link is still valid.
    # Preserve that link in history without blocking another free place.
    return and_(
        INVITES.c.order_id == order_id,
        _outstanding(at),
        INVITES.c.item_id.in_(
            free_positions(order_id).with_only_columns(
                OrderItemModel.paid_item_id
            )
        ),
    )


def inviting_order(at):
    """A stopped private rehearsal is never a paid invitation."""
    from ugc_bot.infrastructure.db.admin_markers import (
        is_test_order,
        order_archived,
    )

    return and_(
        OrderModel.status == OrderStatus.ACTIVE,
        ~order_archived(),
        or_(
            preview_order(),
            and_(
                OrderModel.financial_version.is_not(None),
                OrderModel.complimentary.is_(False),
                OrderModel.dispatch_stopped.is_(False),
                ~is_test_order(),
                or_(
                    OrderModel.offer_reserve_until.is_(None),
                    OrderModel.offer_reserve_until > at,
                ),
            ),
        ),
    )


def open_positions(order_id, at):
    """Free positions on an order that still accepts invitations."""
    return free_positions(order_id).where(
        select(OrderModel.order_id)
        .where(OrderModel.order_id == order_id, inviting_order(at))
        .correlate(OrderItemModel)
        .exists(),
    )


def available_positions(order_id, at):
    return open_positions(order_id, at).where(
        ~exists().where(
            INVITES.c.item_id == OrderItemModel.paid_item_id,
            _outstanding(at),
        ),
    )


def creator_availability(db, instagram, telegram):
    targets = matching_creator_profiles(db, instagram, telegram)
    if not targets:
        handle = instagram_handle(instagram)
        pending = db.scalars(
            select(BloggerProfileModel.instagram_url).where(
                BloggerProfileModel.instagram_url.ilike(f"%{handle}%")
            )
        )
        return (
            "unverified"
            if any(_matches(url, handle) for url in pending)
            else "external"
        )
    user, status, stable_id = db.execute(
        select(
            UserModel,
            creator_directory_status(),
            BloggerProfileModel.instagram_user_id,
        )
        .join(
            BloggerProfileModel,
            BloggerProfileModel.user_id == UserModel.user_id,
        )
        .where(UserModel.user_id == next(iter(targets)))
    ).one()
    if not stable_id:
        return "unverified"
    if status == "bot_blocked":
        return "blocked"
    if status == "active" and user.telegram_id and user.telegram_id.isdecimal():
        return "ready"
    return "unavailable"


def team(order):
    return (
        select(UserModel.user_id, UserModel.username, UserModel.telegram)
        .join(ManagerOrderModel, ManagerOrderModel.user_id == UserModel.user_id)
        .where(
            ManagerOrderModel.order_id == order.order_id,
            UserModel.status == "active",
            UserModel.user_id != order.advertiser_id,
        )
        .order_by(UserModel.username, UserModel.user_id)
    )


def order_for_invite(db, order_id, *, lock=False):
    query = select(OrderModel).where(
        OrderModel.order_id == order_id,
        OrderModel.status == OrderStatus.ACTIVE,
        or_(
            and_(
                OrderModel.financial_version.is_not(None),
                OrderModel.complimentary.is_(False),
                exists().where(
                    OrderItemModel.order_id == order_id,
                    OrderItemModel.captured_at.is_not(None),
                ),
            ),
            preview_order(),
        ),
    )
    if lock:
        # A manager may have loaded this order before another writer committed.
        query = query.with_for_update().execution_options(
            populate_existing=True
        )
    return db.scalar(query)


def telegram_handle(value):
    clean = value.strip().removeprefix("https://t.me/").removeprefix("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", clean):
        raise ValueError("creator_invite_telegram_invalid")
    return clean.lower()


def matching_creator_profiles(db, instagram, telegram):
    handle = instagram_handle(instagram)
    telegram = telegram_handle(telegram) if telegram else None
    profiles = db.execute(
        select(BloggerProfileModel.user_id, BloggerProfileModel.instagram_url)
        .where(BloggerProfileModel.confirmed.is_(True))
        .where(BloggerProfileModel.instagram_url.ilike(f"%{handle}%"))
    ).all()
    matches = {
        row.user_id for row in profiles if _matches(row.instagram_url, handle)
    }
    if telegram:
        aliases = db.execute(
            select(
                UserModel.user_id,
                BloggerProfileModel.instagram_url,
                BloggerProfileModel.confirmed,
            )
            .outerjoin(
                BloggerProfileModel,
                BloggerProfileModel.user_id == UserModel.user_id,
            )
            .where(func.lower(func.ltrim(UserModel.telegram, "@")) == telegram)
        ).all()
        telegram_users = {row.user_id for row in aliases}
        different_profile = any(
            row.confirmed and not _matches(row.instagram_url, handle)
            for row in aliases
        )
        if (
            different_profile
            or len(telegram_users) > 1
            or (matches and telegram_users and telegram_users != matches)
        ):
            raise ValueError("creator_invite_profile_conflict")
    if len(matches) > 1:
        raise ValueError("creator_invite_profile_conflict")
    return matches


def _existing_invite(db, order, item_id, handle, telegram, manager_id, at):
    """Reuse matching links and reject conflicts under the order lock."""
    identity = INVITES.c.instagram == handle
    if telegram:
        identity = or_(identity, INVITES.c.telegram == telegram)
    position = INVITES.c.item_id == item_id
    if order.complimentary:
        # Private rehearsals can exercise several links before consent.
        position &= INVITES.c.reported_at.is_not(None)
    existing = None
    for row in db.execute(
        select(
            INVITES.c.id,
            INVITES.c.item_id,
            INVITES.c.instagram,
            INVITES.c.telegram,
            INVITES.c.manager_id,
            INVITES.c.reported_at,
            INVITES.c.expires_at,
        )
        .where(
            _pending_invite(order.order_id, at),
            or_(identity, position),
        )
        .order_by(
            INVITES.c.reported_at.is_not(None).desc(),
            INVITES.c.expires_at.desc(),
            INVITES.c.id,
        )
    ):
        if row.item_id != item_id:
            raise ValueError("creator_invite_already_interested")
        if (row.instagram, row.telegram, row.manager_id) != (
            handle,
            telegram,
            manager_id,
        ):
            raise ValueError("creator_invite_position_unavailable")
        if existing is None:
            existing = row
    return existing


def create_invite(  # noqa: C901, PLR0912
    db,
    order_id,
    item_id,
    manager_id,
    instagram,
    at,
    *,
    telegram="",
    actor_id=None,
    consent_source="",
    creator_name="",
    direct=False,
):
    handle = instagram_handle(instagram)
    telegram = telegram_handle(telegram) if telegram else None
    order = order_for_invite(db, order_id, lock=True)
    if order is None:
        raise ValueError("creator_invite_position_unavailable")
    if direct and creator_availability(db, handle, telegram) != "ready":
        raise ValueError("creator_invite_direct_unavailable")
    if item_id is None:
        previous_item = db.scalar(
            select(INVITES.c.item_id)
            .where(
                _pending_invite(order_id, at),
                INVITES.c.instagram == handle,
                INVITES.c.telegram.is_not_distinct_from(telegram),
                INVITES.c.manager_id.is_not_distinct_from(manager_id),
            )
            .order_by(INVITES.c.expires_at.desc())
            .limit(1)
        )
        item_id = previous_item or db.scalar(
            available_positions(order_id, at)
            .with_only_columns(OrderItemModel.paid_item_id)
            .order_by(OrderItemModel.ordinal)
            .limit(1)
        )
    if not db.scalar(
        open_positions(order_id, at).where(
            OrderItemModel.paid_item_id == item_id
        )
    ):
        raise ValueError("creator_invite_position_unavailable")
    managers = {row.user_id for row in db.execute(team(order))}
    if manager_id is not None and manager_id not in managers:
        raise ValueError("creator_invite_manager_unavailable")
    if actor_id is not None and (
        actor_id not in managers or manager_id != actor_id
    ):
        raise PermissionError("creator_invite_manager_unavailable")

    matches = matching_creator_profiles(db, handle, telegram)
    if order.advertiser_id in matches:
        raise ValueError("creator_invite_profile_conflict")
    target_id = next(iter(matches), None)
    if target_id is not None and not order.complimentary:
        from ugc_bot.infrastructure.db.work_cities import check_location

        check_location(db, order, target_id)
    if consent_source and not telegram:
        raise ValueError("creator_invite_telegram_invalid")
    if (consent_source or direct) and db.scalar(
        select(INTERESTS.c.interest_id).where(
            INTERESTS.c.order_id == order_id,
            func.lower(
                func.split_part(
                    func.rtrim(INTERESTS.c.instagram_url, "/"), "/", -1
                )
            )
            == handle,
        )
    ):
        raise ValueError("creator_invite_already_interested")

    existing = _existing_invite(
        db, order, item_id, handle, telegram, manager_id, at
    )
    values = {}
    if consent_source and (existing is None or existing.reported_at is None):
        values = dict(
            reported_at=at,
            reported_by=str(actor_id) if actor_id else "admin",
            consent_source=consent_source,
            creator_name=creator_name or None,
        )
    if existing:
        if existing.expires_at <= at or (
            values and existing.expires_at < at + timedelta(days=30)
        ):
            values["expires_at"] = at + timedelta(days=30)
        if values:
            db.execute(
                INVITES.update()
                .where(INVITES.c.id == existing.id)
                .values(**values)
            )
        return existing.id
    identity = uuid4()
    db.execute(
        INVITES.insert().values(
            id=identity,
            order_id=order_id,
            item_id=item_id,
            manager_id=manager_id,
            target_id=target_id,
            instagram=handle,
            telegram=telegram,
            expires_at=at + timedelta(days=30),
            **values,
        )
    )
    return identity


def _matches(url, handle):
    try:
        return instagram_handle(url) == handle
    except ValueError:
        return False


async def invitation(db, identity, at, creator_id=None, *, lock=False):
    stmt = (
        select(
            INVITES,
            OrderModel.offer_text,
            OrderModel.creator_offer_card,
            OrderModel.order_type,
            OrderModel.deadlines,
            OrderModel.geography,
            OrderModel.status,
            OrderModel.complimentary,
        )
        .join(OrderModel, OrderModel.order_id == INVITES.c.order_id)
        .where(INVITES.c.id == identity)
    )
    if lock:
        stmt = stmt.with_for_update(of=INVITES)
    row = (await db.execute(stmt)).mappings().one_or_none()
    if (
        row is None
        or (row["target_id"] is not None and row["target_id"] != creator_id)
        or (row["creator_id"] is not None and row["creator_id"] != creator_id)
        or row["expires_at"] <= at
    ):
        raise ValueError("creator_invite_unavailable")
    return row


def contact_job_query(client_id, assignment_id):
    return (
        select(JOBS.c.job_id, JOBS.c.state, JOBS.c.current_attempt_id)
        .join(INTERESTS, INTERESTS.c.interest_id == JOBS.c.interest_id)
        .join(INVITES, INVITES.c.interest_id == INTERESTS.c.interest_id)
        .join(
            ItemAssignmentModel,
            ItemAssignmentModel.assignment_id == INTERESTS.c.assignment_id,
        )
        .join(OrderModel, OrderModel.order_id == INTERESTS.c.order_id)
        .join(
            OrderItemModel,
            OrderItemModel.paid_item_id == INTERESTS.c.paid_item_id,
        )
        .where(
            INTERESTS.c.client_id == client_id,
            INTERESTS.c.assignment_id == assignment_id,
            OrderModel.advertiser_id == client_id,
            OrderModel.status.in_((OrderStatus.ACTIVE, OrderStatus.CLOSED)),
            OrderItemModel.selection_state.in_(("paid", "delivered")),
            ItemAssignmentModel.valid_to.is_(None),
        )
    )
