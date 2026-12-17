"""Resume a requested offer after creator verification."""

import asyncio
import hmac
import logging
import re
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, update

from ugc_bot.application.creator_offer_cards import (
    validate_creator_card_activation,
)
from ugc_bot.application.errors import OrderGeographyUnavailableError
from ugc_bot.domain.creator_invites import instagram_handle
from ugc_bot.domain.enums import UserStatus
from ugc_bot.domain.offer_intake import intake_open, reserve_notice
from ugc_bot.infrastructure.db.dispatch_control import CLAIMS, CONTROLS
from ugc_bot.infrastructure.db.models import (
    BloggerProfileModel,
    OfferDispatchModel,
    UserModel,
)
from ugc_bot.infrastructure.db.offer_links import (
    CONTACTS,
    VISITS,
    manual_member,
)

logger = logging.getLogger(__name__)
CLOSED = "Набор недоступен. Уточните ссылку у организатора."
ALREADY = (
    "Приглашение уже отправлено. Откройте карточку заказа в переписке с ботом."
)
IN_ROSTER = "Вы уже в основном составе этого заказа. Повторный отклик не нужен."
MISMATCH = (
    "Эта ссылка для другого профиля Instagram. Попросите свою у организатора."
)
FILTERED = "Пока ваша анкета не подходит под условия этого заказа."
WAIT = "Приглашение сохранено. Подтвердите Instagram в анкете креатора."
PENDING = "Отправка уже началась. Проверьте сообщения бота."
TTL = timedelta(days=30)
_VISIT_STATE = {
    WAIT: "waiting",
    FILTERED: "filtered",
    ALREADY: "existing",
    IN_ROSTER: "existing",
    PENDING: "pending",
    MISMATCH: "mismatch",
    CLOSED: "finished",
    None: "sending",
}


@dataclass(frozen=True)
class _ReserveSignup:
    notice: str


def link_payload(token, identity, personal=False):
    key = ("author_" if personal else "offer_") + identity.hex
    mac = hmac.digest(token.encode(), key.encode(), "sha256").hex()[:24]
    return key + "_" + mac


def decode(token, value):
    match = re.fullmatch(r"(offer|author)_([a-f0-9]{32})_[a-f0-9]{24}", value)
    if not match:
        return None
    private = match[1] == "author"
    identity = UUID(hex=match[2])
    if not hmac.compare_digest(link_payload(token, identity, private), value):
        return None
    return identity, private


def active(order):
    return bool(
        order
        and intake_open(
            order.status, order.dispatch_stopped, order.offer_reserve_until
        )
        and order.creator_offer_card
    )


def _ready(profile):
    return profile and profile.confirmed and profile.instagram_user_id


def _visit(order_id, user_id):
    return (VISITS.c.order_id == order_id) & (VISITS.c.user_id == user_id)


async def available(db, order):
    from ugc_bot.admin.order_worklist import _is_test_order, order_archived
    from ugc_bot.infrastructure.db.models import OrderModel

    if not active(order):
        return False
    try:
        validate_creator_card_activation(order)
    except ValueError:
        return False
    if await db.scalar(
        select(OrderModel.order_id).where(
            OrderModel.order_id == order.order_id,
            _is_test_order() | order_archived(),
        )
    ):
        return False
    return not await db.scalar(
        select(CONTROLS.c.paused).where(CONTROLS.c.order_id == order.order_id)
    )


async def _check(db, order, user_id, contact_id):
    if not await available(db, order) or order.advertiser_id == user_id:
        return CLOSED
    contact = None
    if contact_id:
        contact = await db.scalar(
            select(CONTACTS.c.instagram).where(
                CONTACTS.c.id == contact_id,
                CONTACTS.c.order_id == order.order_id,
                CONTACTS.c.created_at > datetime.now(timezone.utc) - TTL,
            )
        )
        if not contact:
            return CLOSED
    if await db.scalar(
        select(OfferDispatchModel.order_id).where(
            OfferDispatchModel.order_id == order.order_id,
            OfferDispatchModel.blogger_id == user_id,
        )
    ):
        return ALREADY
    profile = await db.get(BloggerProfileModel, user_id)
    if not _ready(profile):
        return WAIT
    if contact:
        try:
            if instagram_handle(profile.instagram_url) != contact:
                return MISMATCH
        except ValueError:
            return MISMATCH
    if await manual_member(db, order.order_id, profile):
        return IN_ROSTER
    return None


async def _claim(db, service, order_id, user_id, contact_id, *, resume):
    # Use the same order lock as audience preparation and the delivery worker.
    order = await service.order_repo.get_by_id_for_update(order_id, session=db)
    scope = _visit(order_id, user_id)
    previous = await db.scalar(select(VISITS.c.state).where(scope))
    if resume and previous != "waiting":
        return None
    if previous == "sent":
        return ALREADY if await available(db, order) else CLOSED
    if previous in ("sending", "unknown"):
        return PENDING
    user = await db.get(UserModel, user_id)
    if not user or user.status != UserStatus.ACTIVE or not user.telegram_id:
        return CLOSED
    reason = await _check(db, order, user_id, contact_id)
    if not reason:
        reason = await _eligible(db, service, order, user_id)
    if reason == CLOSED and previous != "waiting":
        return reason
    # Background verification isn't another visit. Never refresh its timestamp.
    values = {"state": _VISIT_STATE[reason], "contact_id": contact_id}
    if not resume:
        values["opened_at"] = datetime.now(timezone.utc)
    if previous:
        await db.execute(update(VISITS).where(scope).values(**values))
    else:
        await db.execute(
            VISITS.insert().values(order_id=order_id, user_id=user_id, **values)
        )
    if reason == WAIT and not resume and order.offer_reserve_until:
        return _ReserveSignup(
            reserve_notice(order.offer_reserve_until, user.language or "ru")
        )
    return reason or (order, user.telegram_id, user.language or "ru")


async def _eligible(db, service, order, user_id):
    oid = order.order_id
    reserve = order.offer_reserve_until is not None
    if (
        not reserve
        and await db.scalar(
            select(CONTROLS.c.audience_ready).where(CONTROLS.c.order_id == oid)
        )
        is False
    ):
        return WAIT
    try:
        (
            _,
            confirmed,
            sent,
            disputed,
        ) = await service._get_initial_data_for_order(oid, order, db)
    except OrderGeographyUnavailableError:
        return CLOSED
    if user_id not in confirmed or not await service._collect_eligible_users(
        order, [user_id], sent, disputed, db
    ):
        return FILTERED
    # Never reclaim an in-flight or uncertain bulk delivery.
    claim = (
        await db.execute(
            select(CLAIMS).where(
                CLAIMS.c.order_id == oid, CLAIMS.c.blogger_id == user_id
            )
        )
    ).first()
    # Bulk dispatch stops at capacity. Run zero was queued but never attempted.
    if claim and not (reserve and claim.run == 0):
        if not claim.rejected:
            return PENDING
        await db.execute(
            update(CLAIMS)
            .where(CLAIMS.c.order_id == oid, CLAIMS.c.blogger_id == user_id)
            .values(rejected=False)
        )
    return None


async def deliver(
    service, messenger, order_id, user_id, contact_id=None, *, resume=False
):
    from ugc_bot.kafka_consumer import _send_public_offer

    tm = service.transaction_manager
    async with tm.transaction() as db:
        result = await _claim(
            db, service, order_id, user_id, contact_id, resume=resume
        )
        if result is None or isinstance(result, (str, _ReserveSignup)):
            return result
        order, chat_id, locale = result
        user = await service.user_repo.get_by_id(user_id, session=db)
    sent = await _send_public_offer(
        order, user, [(chat_id, messenger, "telegram")], service, locale
    )
    async with tm.transaction() as db:
        if sent is False:
            await db.execute(
                update(CLAIMS)
                .where(
                    CLAIMS.c.order_id == order_id,
                    CLAIMS.c.blogger_id == user_id,
                )
                .values(rejected=True)
            )
        await db.execute(
            update(VISITS)
            .where(_visit(order_id, user_id))
            .values(
                state={True: "sent", False: "failed", None: "unknown"}[sent]
            )
        )
    if sent is False:
        return "Не удалось отправить карточку. Откройте ссылку ещё раз."
    return None


async def open_link(payload, incoming, roles, service, messenger, token):
    """Return True only when the normal blogger signup should continue."""
    parsed = decode(token, payload)
    if not parsed or not service:
        await messenger.send_text(chat_id=incoming.chat_id, text=CLOSED)
        return False
    identity, private = parsed
    order_id = identity
    if private:
        async with service.transaction_manager.transaction() as db:
            order_id = await db.scalar(
                select(CONTACTS.c.order_id).where(
                    CONTACTS.c.id == identity,
                    CONTACTS.c.created_at > datetime.now(timezone.utc) - TTL,
                )
            )
        if not order_id:
            await messenger.send_text(chat_id=incoming.chat_id, text=CLOSED)
            return False
    who = dict(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    user = await roles.get_user(**who)
    if not user:
        user = await roles.set_user(
            **who,
            username="",
            role_chosen=False,
            telegram_username=incoming.user.username,
        )
    if user.status == UserStatus.BOT_BLOCKED:
        user = await roles.update_status(user.user_id, UserStatus.ACTIVE)
    outcome = await deliver(
        service,
        messenger,
        order_id,
        user.user_id,
        identity if private else None,
    )
    if isinstance(outcome, _ReserveSignup):
        await messenger.send_text(
            chat_id=incoming.chat_id, text=f"{outcome.notice}\n\n{WAIT}"
        )
        return True
    if outcome:
        await messenger.send_text(chat_id=incoming.chat_id, text=outcome)
    return outcome == WAIT


async def resume_ready(service, messenger):
    async with service.transaction_manager.transaction() as db:
        rows = (
            await db.execute(
                select(VISITS, UserModel.telegram_id)
                .join(UserModel, UserModel.user_id == VISITS.c.user_id)
                .join(
                    BloggerProfileModel,
                    BloggerProfileModel.user_id == VISITS.c.user_id,
                )
                .where(
                    VISITS.c.state == "waiting",
                    VISITS.c.opened_at > datetime.now(timezone.utc) - TTL,
                    UserModel.status == UserStatus.ACTIVE,
                    UserModel.telegram_id.is_not(None),
                    BloggerProfileModel.confirmed.is_(True),
                    BloggerProfileModel.instagram_user_id.is_not(None),
                )
                .order_by(VISITS.c.opened_at)
                .limit(20)
            )
        ).all()
    for row in rows:
        result = await deliver(
            service,
            messenger,
            row.order_id,
            row.user_id,
            row.contact_id,
            resume=True,
        )
        if result and result != WAIT:
            await messenger.send_text(chat_id=row.telegram_id, text=result)


@asynccontextmanager
async def resume_scope(config, dispatcher, messenger):
    task = None
    if config.db.database_url.startswith("postgresql") and (
        owner := dispatcher.get("container")
    ):
        task = asyncio.create_task(
            resume_loop(owner.build_offer_dispatch_service(), messenger)
        )
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def resume_loop(service, messenger):
    while True:
        await asyncio.sleep(5)
        try:
            await resume_ready(service, messenger)
        except Exception as exc:
            logger.warning(
                "Offer link resumption failed (%s)", type(exc).__name__
            )
