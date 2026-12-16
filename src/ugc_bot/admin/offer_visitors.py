"""Order-scoped projection of recorded bot starts, including older invites."""

import re
from datetime import datetime, timezone

from sqlalchemy import and_, false, func, select

from ugc_bot.admin.people import instagram_link
from ugc_bot.application.creator_offer_cards import telegram_contact_url
from ugc_bot.bot.offer_links import TTL
from ugc_bot.domain.enums import UserStatus
from ugc_bot.infrastructure.db.creator_invite_models import INVITES
from ugc_bot.infrastructure.db.invite_handoff_models import VISITS as PERSONAL
from ugc_bot.infrastructure.db.messenger_attribution import OFFER_CHANNELS
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel as Profile,
)
from ugc_bot.infrastructure.db.models import (
    OfferDispatchModel as Dispatch,
)
from ugc_bot.infrastructure.db.models import (
    UserModel as User,
)
from ugc_bot.infrastructure.db.offer_links import VISITS
from ugc_bot.infrastructure.db.repositories.invite_preview import (
    PREVIEW_CONSENT,
)

DELIVERY = {
    "filtered": "Не подходит по фильтрам",
    "mismatch": "Другой Instagram",
    "finished": "Проверка завершена без отправки",
    "pending": "Ожидает отправки",
    "sending": "Отправка начата",
    "failed": "Карточка не доставлена",
    "unknown": "Доставка не подтверждена",
    "sent": "Карточка отправлена",
    "existing": "Карточка отправлена ранее",
}


def _stage(row, cutoff):
    if row.accepted:
        return "Откликнулся" if row.in_offer else "В резерве"
    if row.consented:
        return "Откликнулся"
    if row.desired_price is not None:
        return "Предложил цену"
    if row.accepted is False:
        return "Пропустил"
    if row.response_started_at:
        return "Не подтвердил отклик"
    if row.dispatched:
        return "Карточка отправлена"
    return _signup_stage(row, cutoff)


def _signup_stage(row, cutoff):
    if row.state in DELIVERY:
        return DELIVERY[row.state]
    if row.state == "waiting" and row.opened_at <= cutoff:
        return "Срок ожидания истёк"
    if not row.instagram_url:
        return "Анкета не заполнена"
    if not row.confirmed or not row.instagram_user_id:
        return "Не подтвердил Instagram"
    return "Проверка условий" if row.state else "Открыл приглашение"


def _visitor(row, cutoff):
    url = telegram_contact_url(row.telegram)
    alias = url.rsplit("/", 1)[1] if url else None
    if not url and re.fullmatch(r"[1-9][0-9]{0,18}", row.telegram_id or ""):
        url = f"tg://user?id={row.telegram_id}"
    return dict(
        user_id=row.user_id,
        name=row.username.strip(),
        alias=alias,
        url=url if row.status == UserStatus.ACTIVE else None,
        instagram=instagram_link(row.instagram_url),
        opened_at=row.opened_at,
        stage=_stage(row, cutoff),
    )


async def order_visitors(db, oid):
    # A creator can open both the common link and several personal links.
    starts = (
        select(VISITS.c.user_id, VISITS.c.opened_at, false().label("consented"))
        .where(VISITS.c.order_id == oid)
        .union_all(
            select(
                PERSONAL.c.user_id,
                PERSONAL.c.opened_at,
                INVITES.c.creator_id == PERSONAL.c.user_id,
            )
            .join(INVITES, INVITES.c.id == PERSONAL.c.invite_id)
            .where(
                INVITES.c.order_id == oid,
                INVITES.c.consent_source.is_distinct_from(PREVIEW_CONSENT),
            )
        )
        .subquery()
    )
    visits = (
        select(
            starts.c.user_id,
            func.max(starts.c.opened_at).label("opened_at"),
            func.bool_or(starts.c.consented).label("consented"),
        )
        .group_by(starts.c.user_id)
        .subquery()
    )
    rows = await db.execute(
        select(
            visits,
            VISITS.c.state,
            User.username,
            User.telegram,
            User.telegram_id,
            User.status,
            Profile.instagram_url,
            Profile.confirmed,
            Profile.instagram_user_id,
            Dispatch.order_id.label("dispatched"),
            Dispatch.accepted,
            Dispatch.in_offer,
            Dispatch.desired_price,
            OFFER_CHANNELS.c.response_started_at,
        )
        .select_from(visits)
        .join(User, User.user_id == visits.c.user_id)
        .outerjoin(Profile, Profile.user_id == visits.c.user_id)
        .outerjoin(
            VISITS,
            and_(
                VISITS.c.order_id == oid, VISITS.c.user_id == visits.c.user_id
            ),
        )
        .outerjoin(
            Dispatch,
            and_(
                Dispatch.order_id == oid,
                Dispatch.blogger_id == visits.c.user_id,
            ),
        )
        .outerjoin(
            OFFER_CHANNELS,
            and_(
                OFFER_CHANNELS.c.order_id == oid,
                OFFER_CHANNELS.c.blogger_id == visits.c.user_id,
            ),
        )
        .where(User.status != UserStatus.DELETED)
        .order_by(visits.c.opened_at.desc(), visits.c.user_id)
    )
    cutoff = datetime.now(timezone.utc) - TTL
    return [_visitor(row, cutoff) for row in rows]
