"""Shared dashboard counts and directory filters for the creator base."""

from datetime import datetime, timezone
from typing import Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from ugc_bot.admin.business_metrics import (
    _creator_order_activity,
    _legacy_creator_picks,
)
from ugc_bot.admin.dashboard_periods import PeriodKey, dashboard_period_window
from ugc_bot.admin.order_worklist import business_order_conditions
from ugc_bot.domain.enums import (
    InteractionStatus,
    MessengerType,
    OrderStatus,
    UserStatus,
)
from ugc_bot.domain.registration_source import source_label
from ugc_bot.infrastructure.db.admin_markers import is_service_account
from ugc_bot.infrastructure.db.collaboration_models import CollaborationModel
from ugc_bot.infrastructure.db.creator_reminders import (
    REMINDERS,
    archived_registration,
)
from ugc_bot.infrastructure.db.manager_application_models import APPLICATIONS
from ugc_bot.infrastructure.db.messenger_attribution import (
    OFFER_CHANNELS,
    REGISTRATION_CHANNELS,
)
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel,
    BloggerProfileModel,
    InteractionModel,
    OfferDispatchModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.repositories.bot_availability import (
    BOT_AVAILABLE_EVENT,
    BOT_UNAVAILABLE_EVENT,
    creator_directory_status,
    latest_bot_availability,
)

CREATOR_ACTIVITY_PERIODS = {
    "today": "Сегодня",
    "yesterday": "Вчера",
    "7d": "7 дней",
    "30d": "30 дней",
    "90d": "90 дней",
    "all": "Всё время",
}
CreatorPeriod = PeriodKey | Literal["90d"]
CREATOR_BASE_CARDS = (
    (
        "Регистрация",
        (
            ("profiles", "Всего профилей"),
            ("registered", "Завершили регистрацию"),
            ("no_agreement", "Ожидают принятия условий"),
            ("no_instagram", "Ожидают подтверждения Instagram"),
            (
                "archived_registration",
                "Архив анкет · от 30 дней без активности",
            ),
        ),
    ),
    (
        "Зарегистрированные креаторы",
        (
            ("registered_telegram", "С Telegram"),
            ("registered_max", "С MAX"),
            ("registered_both", "С Telegram и MAX"),
            ("registered_max_only", "Только с MAX"),
        ),
    ),
    (
        "Доступность Telegram",
        (
            ("telegram_account", "Есть аккаунт Telegram"),
            ("telegram_available", "Доступен"),
            ("telegram_unavailable", "Бот недоступен"),
            ("telegram_unknown", "Нет данных о доступности"),
        ),
    ),
    (
        "Доступность MAX",
        (
            ("max_account", "Есть аккаунт MAX"),
            ("max_available", "Доступен"),
            ("max_unavailable", "Бот недоступен"),
            ("max_unknown", "Нет данных о доступности"),
        ),
    ),
)
CREATOR_ACTIVITY_LABELS = {
    "offered": "Получили предложение",
    "accepted": "Приняли предложение",
    "worked": "Работали",
    "responded": "Все отклики",
}
TELEGRAM_ACTIVITY_LABELS = {
    "offered_via_telegram": "Получили оффер",
    "responded_via_telegram": "Откликнулись",
    "registered_via_telegram": "Завершили регистрацию",
}
MAX_ACTIVITY_LABELS = {
    "offered_via_max": "Получили предложение в MAX",
    "max_only_offer": "Получили хотя бы один оффер только в MAX",
    "max_only_reached": "Получали предложения только в MAX за период",
    "responded_via_max": "Откликнулись в MAX",
    "registered_via_max": "Завершили регистрацию через MAX",
}
CREATOR_ACTIVITY_SEGMENTS = (
    CREATOR_ACTIVITY_LABELS.keys()
    | TELEGRAM_ACTIVITY_LABELS.keys()
    | MAX_ACTIVITY_LABELS.keys()
)
CREATOR_FUNNEL_LABELS = {
    "funnel_profiles": "Создали профиль креатора",
    "funnel_agreements": "Приняли условия",
    "funnel_registered": "Завершили регистрацию",
    "funnel_no_agreement": "Ожидают принятия условий",
    "funnel_no_instagram": "Ожидают подтверждения Instagram",
    "funnel_archived": "Архив незавершённых анкет",
}
CREATOR_BASE_LABELS = {
    **{key: label for _, items in CREATOR_BASE_CARDS for key, label in items},
    **CREATOR_ACTIVITY_LABELS,
    **{
        key: f"Telegram · {label}"
        for key, label in TELEGRAM_ACTIVITY_LABELS.items()
    },
    **MAX_ACTIVITY_LABELS,
    **CREATOR_FUNNEL_LABELS,
    "telegram_available": "Telegram · доступен",
    "reminded": "Получили напоминание о регистрации",
    "reminded_twice": "Получили два напоминания о регистрации",
    "registered_after_reminder": "Завершили регистрацию после напоминания",
    "telegram_ready": "Готовы к подбору в Telegram",
    "telegram_unavailable": "Telegram · бот недоступен",
    "telegram_unknown": "Telegram · нет данных о доступности",
    "max_available": "MAX · доступен",
    "max_unavailable": "MAX · бот недоступен",
    "max_unknown": "MAX · нет данных о доступности",
}


def normalize_creator_period(period: str) -> CreatorPeriod:
    return (
        cast(CreatorPeriod, period)
        if period in CREATOR_ACTIVITY_PERIODS
        else "30d"
    )


def _registration_stages() -> dict[str, ColumnElement[bool]]:
    profile = BloggerProfileModel
    saved = profile.user_id.is_not(None)
    agreement = profile.agreement_confirmed_at.is_not(None)
    verified = profile.confirmed.is_(True)
    archived = archived_registration(datetime.now(timezone.utc))
    return {
        "funnel_profiles": saved,
        "funnel_agreements": agreement,
        "funnel_registered": agreement & verified,
        "funnel_no_agreement": saved & ~agreement & ~archived,
        "funnel_no_instagram": agreement & ~verified & ~archived,
        "funnel_archived": archived,
    }


def _profile_conditions(
    telegram_availability: ColumnElement[str | None] | None = None,
    max_availability: ColumnElement[str | None] | None = None,
) -> dict[str, ColumnElement[bool]]:
    user = UserModel
    profile = BloggerProfileModel
    agreement = profile.agreement_confirmed_at.is_not(None)
    registered = agreement & profile.confirmed.is_(True)
    archived = archived_registration(datetime.now(timezone.utc))
    history = REMINDERS.c
    reminded = select(history.user_id).where(history.first_state == "accepted")
    completed = (
        reminded.outerjoin(
            REGISTRATION_CHANNELS,
            REGISTRATION_CHANNELS.c.user_id == history.user_id,
        )
        .where(
            history.user_id == profile.user_id,
            or_(
                REGISTRATION_CHANNELS.c.completed_at >= history.first_at,
                profile.agreement_confirmed_at >= history.first_at,
            ),
        )
        .correlate(profile)
        .exists()
    )
    telegram = func.nullif(func.trim(user.telegram_id), "").is_not(None)
    max_id = func.nullif(func.trim(user.max_id), "").is_not(None)
    return {
        "profiles": user.user_id.is_not(None),
        "registered": registered,
        "no_agreement": ~agreement & ~archived,
        "no_instagram": agreement & profile.confirmed.is_not(True) & ~archived,
        "archived_registration": archived,
        "reminded": user.user_id.in_(reminded),
        "reminded_twice": user.user_id.in_(
            reminded.where(history.second_state == "accepted")
        ),
        "registered_after_reminder": registered & completed,
        "registered_telegram": registered & telegram,
        "registered_max": registered & max_id,
        "registered_both": registered & telegram & max_id,
        "registered_max_only": registered & max_id & ~telegram,
        "telegram_account": telegram,
        "max_account": max_id,
        **_availability(
            MessengerType.TELEGRAM, telegram, telegram_availability
        ),
        **_availability(MessengerType.MAX, max_id, max_availability),
    }


# Group once per directory or dashboard query, including when several
# availability counters use the same evidence.
_TELEGRAM_OFFER_SENDS = (
    select(
        OFFER_CHANNELS.c.blogger_id,
        func.max(OFFER_CHANNELS.c.telegram_sent_at).label("sent_at"),
    )
    .join(OrderModel, OrderModel.order_id == OFFER_CHANNELS.c.order_id)
    .where(
        OFFER_CHANNELS.c.telegram_sent_at.is_not(None),
        *business_order_conditions(),
    )
    .group_by(OFFER_CHANNELS.c.blogger_id)
    .cte()
)


def _telegram_availability() -> ColumnElement[str | None]:
    user = UserModel
    last_sent = (
        select(_TELEGRAM_OFFER_SENDS.c.sent_at)
        .where(
            _TELEGRAM_OFFER_SENDS.c.blogger_id == user.user_id,
            # The legacy flag lacks a reliable timestamp or destination. Keep
            # the existing audit result when the stored flag is still set.
            user.status != UserStatus.BOT_BLOCKED,
        )
        .correlate(user)
        .scalar_subquery()
    )
    legacy = and_(
        user.status == UserStatus.BOT_BLOCKED,
        user.messenger_type == MessengerType.TELEGRAM,
        func.nullif(func.trim(user.max_id), "").is_(None),
        func.nullif(func.trim(user.max_chat_id), "").is_(None),
    )
    return func.coalesce(
        latest_bot_availability(
            MessengerType.TELEGRAM, last_successful_send=last_sent
        ),
        case((legacy, BOT_UNAVAILABLE_EVENT)),
    )


def admin_creator_directory_status() -> ColumnElement[UserStatus]:
    return creator_directory_status(
        telegram_availability=_telegram_availability()
    )


def _availability(
    platform, linked, latest=None
) -> dict[str, ColumnElement[bool]]:
    if latest is None:
        latest = (
            _telegram_availability()
            if platform == MessengerType.TELEGRAM
            else latest_bot_availability(platform)
        )
    return {
        f"{platform}_available": linked & (latest == BOT_AVAILABLE_EVENT),
        f"{platform}_unavailable": linked & (latest == BOT_UNAVAILABLE_EVENT),
        f"{platform}_unknown": linked & latest.is_(None),
    }


def _current_work():
    dispatch = OfferDispatchModel
    work = CollaborationModel
    interactions = (
        select(InteractionModel.interaction_id)
        .where(
            InteractionModel.order_id == dispatch.order_id,
            InteractionModel.blogger_id == dispatch.blogger_id,
            InteractionModel.advertiser_id == OrderModel.advertiser_id,
        )
        .correlate(dispatch, OrderModel)
    )
    open_interaction = interactions.where(
        InteractionModel.status.in_(
            (InteractionStatus.PENDING, InteractionStatus.ISSUE)
        )
    ).exists()
    legacy = _legacy_creator_picks().where(
        dispatch.accepted.is_(True),
        or_(
            open_interaction,
            (OrderModel.status == OrderStatus.ACTIVE) & ~interactions.exists(),
        ),
    )
    paid = (
        select(work.creator_id.label("creator"))
        .join(OrderModel, OrderModel.order_id == work.order_id)
        .where(work.state == "in_progress", *business_order_conditions())
    )
    return legacy.union(paid)


def _activity_conditions(
    period: CreatorPeriod, timezone: ZoneInfo
) -> dict[str, ColumnElement[bool]]:
    window = dashboard_period_window(period, timezone)

    def in_window(column):
        return and_(column >= window.current_start, column < window.current_end)

    dispatch = OfferDispatchModel
    offers = (
        select(dispatch.blogger_id)
        .join(OrderModel, OrderModel.order_id == dispatch.order_id)
        .where(*business_order_conditions())
    )
    response_at = func.coalesce(dispatch.updated_at, dispatch.created_at)
    responses = offers.where(
        dispatch.accepted.is_not(None), in_window(response_at)
    )
    activity = _creator_order_activity()
    started = select(activity.c.creator).where(in_window(activity.c.at))
    work = (
        started
        if period == "yesterday"
        else started.union(select(_current_work().subquery().c.creator))
    )
    channels = OFFER_CHANNELS.c
    tracked = (
        select(channels.blogger_id)
        .join(OrderModel, OrderModel.order_id == channels.order_id)
        .where(*business_order_conditions())
    )
    max_offers = tracked.where(in_window(channels.max_sent_at))
    telegram_offers = tracked.where(in_window(channels.telegram_sent_at))
    registration = REGISTRATION_CHANNELS.c
    user_id = UserModel.user_id
    channel_activity = {}
    for channel, sent in (
        (MessengerType.TELEGRAM, telegram_offers),
        (MessengerType.MAX, max_offers),
    ):
        channel_activity[f"offered_via_{channel.value}"] = user_id.in_(sent)
        channel_activity[f"responded_via_{channel.value}"] = user_id.in_(
            tracked.where(
                channels.response_channel == channel,
                in_window(channels.response_at),
            )
        )
        channel_activity[f"registered_via_{channel.value}"] = user_id.in_(
            select(registration.user_id).where(
                registration.channel == channel,
                in_window(registration.completed_at),
            )
        )
    return {
        **channel_activity,
        "max_only_offer": user_id.in_(
            max_offers.where(channels.telegram_sent_at.is_(None))
        ),
        "max_only_reached": user_id.in_(max_offers)
        & user_id.not_in(telegram_offers),
        "offered": UserModel.user_id.in_(
            offers.where(in_window(dispatch.created_at))
        ),
        "responded": UserModel.user_id.in_(responses),
        "accepted": UserModel.user_id.in_(
            responses.where(dispatch.accepted.is_(True))
        ),
        "worked": user_id.in_(work),
    }


def creator_base_filter(
    segment: str, period: str, timezone: ZoneInfo
) -> ColumnElement[bool]:
    normalized = normalize_creator_period(period)
    if segment in CREATOR_FUNNEL_LABELS:
        return and_(
            UserModel.status != UserStatus.DELETED,
            _new_accounts(normalized, timezone),
            _registration_stages()[segment],
        )
    conditions = (
        _activity_conditions(normalized, timezone)
        if segment in CREATOR_ACTIVITY_SEGMENTS
        else _profile_conditions()
    )
    condition = (
        conditions["registered"] & conditions["telegram_available"]
        if segment == "telegram_ready"
        else conditions[segment]
    )
    return and_(UserModel.status != UserStatus.DELETED, condition)


def _new_accounts(
    period: CreatorPeriod, timezone: ZoneInfo
) -> ColumnElement[bool]:
    window = dashboard_period_window(period, timezone)
    return and_(
        UserModel.created_at >= window.current_start,
        UserModel.created_at < window.current_end,
    )


async def creator_base_counts(
    db: AsyncSession, period: str, timezone: ZoneInfo
) -> dict[str, int | list[dict]]:
    normalized = normalize_creator_period(period)
    # Availability is shared by six counters. Materialize its two values once
    # per creator instead of repeating the correlated history lookups.
    availability = (
        select(
            UserModel.user_id,
            case(
                (
                    func.nullif(func.trim(UserModel.telegram_id), "").is_not(
                        None
                    ),
                    _telegram_availability(),
                )
            ).label("telegram"),
            case(
                (
                    func.nullif(func.trim(UserModel.max_id), "").is_not(None),
                    latest_bot_availability(MessengerType.MAX),
                )
            ).label("max"),
        )
        .join(
            BloggerProfileModel,
            BloggerProfileModel.user_id == UserModel.user_id,
        )
        .where(UserModel.status != UserStatus.DELETED)
        .cte("creator_availability")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    conditions = {
        **_profile_conditions(availability.c.telegram, availability.c.max),
        **_activity_conditions(normalized, timezone),
    }
    result = await db.execute(
        select(
            *(
                func.count().filter(condition).label(name)
                for name, condition in conditions.items()
            )
        )
        .select_from(BloggerProfileModel)
        .join(UserModel, UserModel.user_id == BloggerProfileModel.user_id)
        .join(availability, availability.c.user_id == UserModel.user_id)
        .where(UserModel.status != UserStatus.DELETED)
    )
    # All three joins are one-to-one on user_id. Keep service accounts in
    # the existing totals, but separate them from real acquisition channels.
    source = case(
        (is_service_account(UserModel.user_id), "service"),
        else_=UserModel.registration_source,
    ).label("source")
    stages = _registration_stages()
    funnel = await db.execute(
        select(
            source,
            func.count(AdvertiserProfileModel.user_id).label("advertisers"),
            func.count(APPLICATIONS.c.submitted_at).label("managers"),
            func.count().label("funnel_accounts"),
            *(
                func.count().filter(condition).label(name)
                for name, condition in stages.items()
            ),
        )
        .select_from(UserModel)
        .outerjoin(
            BloggerProfileModel,
            BloggerProfileModel.user_id == UserModel.user_id,
        )
        .outerjoin(
            AdvertiserProfileModel,
            AdvertiserProfileModel.user_id == UserModel.user_id,
        )
        .outerjoin(APPLICATIONS, APPLICATIONS.c.user_id == UserModel.user_id)
        .where(
            UserModel.status != UserStatus.DELETED,
            _new_accounts(normalized, timezone),
        )
        .group_by(source)
        .order_by(func.count().desc(), source)
    )
    totals = dict.fromkeys(("funnel_accounts", *stages), 0)
    sources = []
    for row in funnel.mappings():
        for key in totals:
            totals[key] += row[key]
        sources.append(
            {
                "label": "Служебные аккаунты"
                if row["source"] == "service"
                else source_label(row["source"]),
                "accounts": row["funnel_accounts"],
                "profiles": row["funnel_profiles"],
                "registered": row["funnel_registered"],
                "advertisers": row["advertisers"],
                "managers": row["managers"],
            }
        )
    return {**result.one()._mapping, **totals, "sources": sources}
