"""Selection decisions on the existing dispatch and audit history."""

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select

from ugc_bot.domain.creator_invites import instagram_handle
from ugc_bot.domain.enums import AuditAction, OrderStatus, UserStatus
from ugc_bot.domain.offer_intake import RESERVE_WINDOW, intake_open
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.instagram_maintenance_models import (
    instagram_available,
)
from ugc_bot.infrastructure.db.models import AuditLogModel as Event
from ugc_bot.infrastructure.db.models import BloggerProfileModel as Profile
from ugc_bot.infrastructure.db.models import OfferDispatchModel as Offer
from ugc_bot.infrastructure.db.models import OrderModel as Order
from ugc_bot.infrastructure.db.models import UserModel as User
from ugc_bot.infrastructure.db.offer_links import CONTACTS
from ugc_bot.infrastructure.db.order_selection import picked_order_count
from ugc_bot.infrastructure.db.repositories.paid_selection import (
    SqlAlchemyPaidSelectionRepository,
)
from ugc_bot.infrastructure.db.work_cities import check_location, current_order

KIND = "creator_selection_decision"
LABELS = {
    "ask": "На согласовании",
    "failed": "Запрос не доставлен",
    "approve": "Согласовано",
    "reject": "Отклонено",
    "main": "В составе",
    "reserve": "В резерве",
}


def require(ok):
    if not ok:
        raise ValueError("selection_decision_stale")


async def histories(db, oid):
    result = {}
    entries = await db.scalars(
        select(Event)
        .where(Event.entity_type == KIND, Event.entity_id == oid)
        .order_by(Event.changed_at, Event.id)
    )
    for entry in entries:
        data = entry.new_values
        result.setdefault(data["creator"], []).append(
            dict(
                **data,
                id=entry.id,
                at=entry.changed_at,
                label=LABELS[data["action"]],
            )
        )
    return result


async def context(db, oid, cid):
    repo = SqlAlchemyPaidSelectionRepository()
    parties = await repo.discover(oid, session=db)
    owner = await db.scalar(
        select(Order.advertiser_id).where(Order.order_id == oid)
    )
    require(owner and owner != cid)
    locked = tuple(sorted({*(parties or []), owner, cid}, key=str))
    await repo.lock_users(locked, session=db)
    order = await db.scalar(
        select(Order).where(Order.order_id == oid).with_for_update()
    )
    require(
        order
        and order.advertiser_id == owner
        and current_order(order)
        and bool(parties)
        == bool(order.financial_version and not order.complimentary)
        and intake_open(
            order.status, order.dispatch_stopped, order.offer_reserve_until
        )
    )
    offer = await db.scalar(
        select(Offer)
        .where(Offer.order_id == oid, Offer.blogger_id == cid)
        .with_for_update()
    )
    require(offer)
    client = await db.get(User, owner)
    past = (await histories(db, oid)).get(str(cid), [])
    return order, offer, client, locked, past


async def checked_profile(db, order, cid):
    profile = await db.scalar(
        select(Profile)
        .where(
            Profile.user_id == cid,
            Profile.confirmed.is_(True),
            instagram_available(Profile.__table__),
        )
        .with_for_update()
    )
    user = await db.get(User, cid)
    require(
        profile
        and (profile.instagram_user_id or "").strip()
        and user.status == UserStatus.ACTIVE
    )
    await db.run_sync(check_location, order, cid)
    handle = instagram_handle(profile.instagram_url)
    require(
        not await db.scalar(
            select(CONTACTS.c.id).where(
                CONTACTS.c.order_id == order.order_id,
                CONTACTS.c.instagram == handle,
                CONTACTS.c.state.in_(("sent", "sending", "unknown")),
            )
        )
    )
    return handle


def record(db, offer, action, actor, handle=None):
    eid = uuid4()
    db.add(
        Event(
            id=eid,
            entity_type=KIND,
            entity_id=offer.order_id,
            action=AuditAction.UPDATE,
            new_values=dict(
                creator=str(offer.blogger_id),
                action=action,
                actor=actor,
                handle=handle,
                price=str(offer.desired_price) if offer.desired_price else None,
            ),
        )
    )
    return eid


async def request_price(db, oid, cid, operator):
    order, offer, client, _, past = await context(db, oid, cid)
    require(not past or past[-1]["action"] == "failed")
    require(
        offer.accepted is False
        and not offer.in_offer
        and offer.desired_price
        and offer.desired_price > 0
    )
    require(
        client.status == UserStatus.ACTIVE
        and client.telegram_id
        and str(client.telegram_id).isdigit()
    )
    handle = await checked_profile(db, order, cid)
    eid = record(db, offer, "ask", operator, handle)
    title = (order.creator_offer_card or {}).get("title") or order.offer_text[
        :100
    ]
    return (
        eid,
        client.telegram_id,
        title,
        handle,
        offer.desired_price,
        order.currency,
    )


async def request_failed(db, eid):
    event = await db.get(Event, eid)
    data = event.new_values
    _, offer, _, _, past = await context(
        db, event.entity_id, UUID(data["creator"])
    )
    if past[-1]["id"] == eid:
        record(db, offer, "failed", data["actor"])


async def owner_choice(db, eid, principal, choice):
    event = await db.get(Event, eid)
    require(
        principal
        and principal.platform == "telegram"
        and event
        and event.entity_type == KIND
        and event.new_values["action"] == "ask"
        and choice in {"approve", "reject"}
    )
    cid = UUID(event.new_values["creator"])
    state = await decide(
        db,
        event.entity_id,
        cid,
        choice,
        "Заказчик",
        request=eid,
        principal=principal,
    )
    return state, event.entity_id, cid


async def decide(db, oid, cid, choice, actor, *, request=None, principal=None):
    order, offer, client, locked, past = await context(db, oid, cid)
    if principal:
        require(
            client.user_id == principal.user_id
            and str(client.telegram_id) == str(principal.external_id)
            and past
            and past[-1]["id"] == request
            and Decimal(past[-1]["price"]) == offer.desired_price
        )
    if choice in {"main", "reserve"}:
        require(
            offer.accepted is True
            and not principal
            and (order.complimentary or not order.financial_version)
        )
        require(offer.in_offer == (choice == "reserve"))
    else:
        require(
            offer.accepted is False
            and not offer.in_offer
            and offer.desired_price
            and offer.desired_price > 0
            and choice in {"approve", "reject"}
            and (not past or past[-1]["action"] in ("ask", "failed"))
        )
    record(db, offer, choice, actor)
    if choice == "reject":
        return "rejected"
    if choice == "reserve":
        require(
            not await db.scalar(
                select(TRANSFERS.c.state).where(
                    TRANSFERS.c.order_id == oid,
                    TRANSFERS.c.creator_id == cid,
                    TRANSFERS.c.state.in_(("sending", "unknown")),
                )
            )
        )
        offer.in_offer = False
        return "reserve"
    handle = await checked_profile(db, order, cid)
    if principal:
        require(handle == past[-1]["handle"])
    if order.financial_version and not order.complimentary:
        # Keep the original refusal price. Only the verified command above can
        # transition it to the standard allocation and delivery path.
        offer.accepted = None
        await db.flush()
        result = await SqlAlchemyPaidSelectionRepository().confirm(
            oid, cid, locked, lambda: datetime.now(timezone.utc), session=db
        )
        return "queued" if result.accepted else "reserve"
    return await place(db, order, offer, choice)


async def place(db, order, offer, choice):
    count = await db.scalar(
        select(picked_order_count()).where(Order.order_id == order.order_id)
    )
    free = count < order.bloggers_needed
    require(free or choice == "approve")
    state = await db.scalar(
        select(TRANSFERS.c.state).where(
            TRANSFERS.c.order_id == order.order_id,
            TRANSFERS.c.creator_id == offer.blogger_id,
        )
    )
    require(state not in ("sending", "unknown"))
    offer.accepted = True
    offer.in_offer = free
    if not free:
        return "reserve"
    now = datetime.now(timezone.utc)
    if count + 1 == order.bloggers_needed:
        order.status = OrderStatus.CLOSED
        order.completed_at = order.completed_at or now
        order.offer_reserve_until = (
            order.offer_reserve_until or now + RESERVE_WINDOW
        )
    from ugc_bot.infrastructure.db.models import InteractionModel

    known = await db.scalar(
        select(InteractionModel.interaction_id).where(
            InteractionModel.order_id == order.order_id,
            InteractionModel.advertiser_id == order.advertiser_id,
            InteractionModel.blogger_id == offer.blogger_id,
        )
    )
    return "sent" if state == "sent" or known else "handoff"


async def manual_pick(db, oid, form, operator):
    from ugc_bot.infrastructure.db.repositories.creator_invites import (
        matching_creator_profiles,
        telegram_handle,
    )

    require(
        form.get("consent") == "1"
        and form.get("source") in {"telegram", "instagram", "threads", "other"}
    )
    ig = instagram_handle(str(form.get("instagram", "")))
    tg = telegram_handle(str(form.get("telegram", "")))
    matches = await db.run_sync(matching_creator_profiles, ig, tg)
    if not matches:
        return None
    require(len(matches) == 1)
    cid = next(iter(matches))
    owner = await db.scalar(
        select(Order.advertiser_id).where(Order.order_id == oid)
    )
    require(owner and owner != cid)
    await SqlAlchemyPaidSelectionRepository().lock_users(
        [owner, cid], session=db
    )
    order = await db.scalar(
        select(Order).where(Order.order_id == oid).with_for_update()
    )
    require(
        order
        and order.advertiser_id == owner
        and current_order(order)
        and (order.complimentary or not order.financial_version)
        and intake_open(
            order.status, order.dispatch_stopped, order.offer_reserve_until
        )
    )
    require(await checked_profile(db, order, cid) == ig)
    creator = await db.get(User, cid)
    require(creator.telegram and telegram_handle(creator.telegram) == tg)
    offer = await db.get(Offer, (oid, cid), with_for_update=True)
    require(not offer or offer.accepted is None)
    if not offer:
        offer = Offer(order_id=oid, blogger_id=cid, in_offer=False)
        db.add(offer)
    record(db, offer, "main", operator + " · " + form["source"])
    return await place(db, order, offer, "main"), cid
