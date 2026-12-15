"""Handlers for advertiser and blogger orders."""

import logging
from datetime import datetime
from math import ceil
from typing import Optional
from uuid import UUID

from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ugc_bot.application.creator_order_view import (
    CreatorOrderView,
    creator_order_pairs,
    creator_order_title,
    read_creator_order,
)
from ugc_bot.application.messenger.dto import (
    Button,
    IncomingCallback,
    Keyboard,
    KeyboardKind,
)
from ugc_bot.application.messenger.ports import (
    MessengerClient,
    MessengerEventAdapter,
)
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.ports import CountryRepository
from ugc_bot.application.services.bot_texts_service import BotTextsService
from ugc_bot.application.services.client_order_view_service import (
    ClientOrderViewService,
)
from ugc_bot.application.services.offer_response_service import (
    OfferResponseService,
)
from ugc_bot.application.services.order_cancellation_service import (
    OrderCancellationService,
)
from ugc_bot.application.services.order_service import OrderService
from ugc_bot.application.services.profile_service import ProfileService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot.creator_order_buttons import creator_order_button
from ugc_bot.bot.customer_actions import order_number
from ugc_bot.bot.customer_intake import principal_for
from ugc_bot.bot.telegram.filters import TextEqualsKey
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_PROFILE_AGREE,
    CALLBACK_PROFILE_MENU_MY_ORDERS,
    PAY_ORDER_CALLBACK_PREFIX,
    confirm_agreement_inline_keyboard,
)
from ugc_bot.bot.telegram.handlers.order_controls import (
    CANCEL_ORDER_PREFIX,
    CONFIRM_CANCEL_ORDER_PREFIX,
    KEEP_ORDER,
    cancel_order_button,
    cancellation_confirmation,
    payment_help_button,
    payment_help_keyboard,
)
from ugc_bot.bot.telegram.handlers.order_summary import summary_button
from ugc_bot.bot.telegram.handlers.profile import (
    _ADVERTISER_AGREEMENTS_STATE,
    _BLOGGER_AGREEMENTS_STATE,
)
from ugc_bot.bot.telegram.handlers.utils import (
    format_agreements_message,
    get_user_and_ensure_allowed,
    get_user_and_ensure_allowed_callback,
    resolve_messenger_dependencies,
)
from ugc_bot.bot.telegram.navigation import NavigationMiddleware, callback_role
from ugc_bot.bot.texts.defaults.customer import customer_text
from ugc_bot.config import AppConfig
from ugc_bot.domain.entities import OfferDispatch, Order
from ugc_bot.domain.enums import MessengerType, OrderStatus, OrderType

logger = logging.getLogger(__name__)
router = Router()
_navigation = NavigationMiddleware(None)
router.message.middleware(_navigation)
router.callback_query.middleware(_navigation)

ORDER_STATUS_KEYS = {
    OrderStatus.NEW: "msg_status_new",
    OrderStatus.PENDING_MODERATION: "msg_status_pending_moderation",
    OrderStatus.ACTIVE: "msg_status_active",
    OrderStatus.CLOSED: "msg_status_closed",
}

MY_ORDERS_TEXTS_KEYS = (
    "msg_orders_title",
    "msg_orders_blogger_title",
    "msg_order_status",
    "msg_order_creators",
    "msg_order_matched",
    "msg_order_date_created",
    "msg_order_date_completed",
    "msg_order_link",
    "msg_order_format",
    "msg_order_price",
    "msg_order_barter",
    "msg_order_type_ugc",
    "msg_order_type_placement",
    "order_type_stories",
    "msg_status_new",
    "msg_status_pending_moderation",
    "msg_status_active",
    "msg_status_closed",
    "btn_back_arrow",
    "btn_forward_arrow",
    "btn_pay_order",
)


def _format_price(price: float, currency_symbol: str = "₽") -> str:
    """Format price with space as thousands separator and currency symbol."""
    return f"{int(price):,}".replace(",", " ") + f" {currency_symbol}"


def _format_date(dt: Optional[datetime]) -> str:
    """Format date as DD.MM.YYYY or em dash if None."""
    if dt is None:
        return "—"
    return dt.strftime("%d.%m.%Y")


def _format_order_type(
    order: Order, texts: dict[str, str] | None = None
) -> str:
    """Format order type for display."""
    t = texts or {}
    if order.order_type == OrderType.STORIES:
        return t.get("order_type_stories", "Сторис")
    if order.order_type == OrderType.UGC_PLUS_PLACEMENT:
        return t.get("msg_order_type_placement", "UGC + размещение")
    return t.get("msg_order_type_ugc", "UGC-видео для бренда")


def _format_price_and_barter(
    order: Order,
    currency_symbol: str = "₽",
    texts: dict[str, str] | None = None,
) -> list[str]:
    """Return lines for price and/or barter (0-2 lines)."""
    t = texts or {}
    result: list[str] = []
    if order.price > 0:
        price_str = _format_price(order.price, currency_symbol)
        result.append(
            t.get("msg_order_price", "Стоимость 1 UGC: {price}").format(
                price=price_str
            )
        )
    if order.barter_description:
        desc = order.barter_description
        desc_short = desc[:50] + ("…" if len(desc) > 50 else "")
        result.append(
            t.get("msg_order_barter", "Бартер: {desc}").format(desc=desc_short)
        )
    return result


async def _build_currency_map(
    country_repo: CountryRepository | None,
) -> dict[str, str]:
    """Build mapping from currency code to currency symbol."""
    if country_repo is None:
        return {}
    countries = await country_repo.list_enabled()
    result: dict[str, str] = {}
    for c in countries:
        if c.currency_code not in result:
            result[c.currency_code] = c.currency_symbol
    return result


_PAGE_SIZE = 5
_MY_ORDERS_CALLBACK_PREFIX = "my_orders:"
_MY_ORDERS_BLOGGER_CALLBACK_PREFIX = "my_orders_blogger:"


async def _send_my_orders_content(
    incoming,
    state: FSMContext,
    user,
    advertiser,
    blogger,
    order_service: OrderService,
    offer_response_service: OfferResponseService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    messenger_client: MessengerClient,
    locale: str,
    country_repo: CountryRepository | None = None,
    order_cancellation_service: OrderCancellationService | None = None,
    order_summary_service=None,
    client_order_view_service: ClientOrderViewService | None = None,
    order_work_results_service=None,
) -> None:
    """Send fill profile, agreement, or order lists depending on user state."""
    if advertiser is None and blogger is None:
        msg_fill = await bot_texts_service.get(
            "msg_fill_profile_orders", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_fill,
        )
        return

    agreement_confirmed_at = (
        blogger.agreement_confirmed_at if blogger is not None else None
    ) or (advertiser.agreement_confirmed_at if advertiser is not None else None)
    if agreement_confirmed_at is None:
        agree_keys = [
            "btn_confirm_agreement",
            "msg_confirm_agreement",
            "msg_agreements_intro_default",
            "msg_label_offer",
            "msg_label_privacy",
            "msg_label_consent",
            "msg_confirm_docs_fallback",
        ]
        agree_texts = await bot_texts_service.get_many(agree_keys, locale)
        agreements_text = format_agreements_message(
            config,
            intro=agree_texts.get("msg_confirm_agreement"),
            texts=agree_texts,
            country_code=getattr(user, "country", None),
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=agreements_text,
            keyboard=confirm_agreement_inline_keyboard(
                CALLBACK_PROFILE_AGREE, agree_texts
            ),
            parse_mode="HTML",
        )
        await state.update_data(user_id=user.user_id)
        if blogger is not None:
            await state.set_state(_BLOGGER_AGREEMENTS_STATE)
        else:
            await state.set_state(_ADVERTISER_AGREEMENTS_STATE)
        return

    currency_map = await _build_currency_map(country_repo)
    order_texts = await bot_texts_service.get_many(
        list(MY_ORDERS_TEXTS_KEYS), locale
    )
    if advertiser is not None:
        orders = sorted(
            await order_service.list_by_advertiser(user.user_id),
            key=lambda item: item.created_at,
            reverse=True,
        )
        if orders:
            text, keyboard = await _render_page(
                orders,
                page=1,
                offer_response_service=offer_response_service,
                currency_map=currency_map,
                default_currency_symbol=config.market.currency_symbol,
                texts=order_texts,
                locale=locale,
                cancellation=order_cancellation_service,
                summary_enabled=order_summary_service is not None,
                payment_view=client_order_view_service,
                principal=principal_for(incoming, user.user_id),
            )
            if order_work_results_service is not None:
                from ugc_bot.bot.telegram.order_work_results import (
                    RESULTS_CALLBACK,
                )

                keyboard.rows.append(
                    [Button("Результаты работ", callback_data=RESULTS_CALLBACK)]
                )
            await messenger_client.send_text(
                chat_id=incoming.chat_id, text=text, keyboard=keyboard
            )
        else:
            msg_no_orders = await bot_texts_service.get("msg_no_orders", locale)
            await messenger_client.send_text(
                chat_id=incoming.chat_id,
                text=msg_no_orders,
            )

    if blogger is not None:
        order_responses = await creator_order_pairs(
            user.user_id, offer_response_service, order_service
        )
        if order_responses:
            text, keyboard = _render_blogger_orders_page(
                order_responses,
                page=1,
                currency_map=currency_map,
                default_currency_symbol=config.market.currency_symbol,
                texts=order_texts,
                locale=locale,
            )
            if order_work_results_service is not None:
                from ugc_bot.bot.telegram.order_work_results import (
                    RESULTS_CALLBACK,
                )

                keyboard.rows.append(
                    [Button("Результаты работ", callback_data=RESULTS_CALLBACK)]
                )
            await messenger_client.send_text(
                chat_id=incoming.chat_id, text=text, keyboard=keyboard
            )
        else:
            msg_no_blogger = await bot_texts_service.get(
                "msg_no_blogger_orders", locale
            )
            await messenger_client.send_text(
                chat_id=incoming.chat_id,
                text=msg_no_blogger,
            )


@router.message(Command("my_orders"))
@router.message(TextEqualsKey("btn_my_orders"))
async def show_my_orders(
    message: Message,
    state: FSMContext,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    order_service: OrderService,
    offer_response_service: OfferResponseService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    country_repo: CountryRepository | None = None,
    order_cancellation_service: OrderCancellationService | None = None,
    order_summary_service=None,
    client_order_view_service: ClientOrderViewService | None = None,
    order_work_results_service=None,
) -> None:
    """Show advertiser and blogger orders in two separate messages."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    locale = user_locale
    order_msgs = await bot_texts_service.get_many(
        [
            "msg_profile_not_found_role",
            "msg_my_orders_blocked",
            "msg_my_orders_pause",
        ],
        locale,
    )
    user = await get_user_and_ensure_allowed(
        incoming,
        messenger_client,
        user_role_service,
        user_not_found_msg=order_msgs.get("msg_profile_not_found_role", ""),
        blocked_msg=order_msgs.get("msg_my_orders_blocked", ""),
        pause_msg=order_msgs.get("msg_my_orders_pause", ""),
    )
    if user is None:
        return

    advertiser = await profile_service.get_advertiser_profile(user.user_id)
    blogger = await profile_service.get_blogger_profile(user.user_id)
    await _send_my_orders_content(
        incoming,
        state,
        user,
        advertiser,
        blogger,
        order_service,
        offer_response_service,
        config,
        bot_texts_service,
        messenger_client,
        locale,
        country_repo=country_repo,
        order_cancellation_service=order_cancellation_service,
        order_summary_service=order_summary_service,
        client_order_view_service=client_order_view_service,
        order_work_results_service=order_work_results_service,
    )


@router.callback_query(
    lambda c: (
        c.data
        in (
            CALLBACK_PROFILE_MENU_MY_ORDERS,
            CALLBACK_PROFILE_MENU_MY_ORDERS + ":blogger",
            CALLBACK_PROFILE_MENU_MY_ORDERS + ":advertiser",
        )
    )
)
async def show_my_orders_from_profile_callback(
    callback: CallbackQuery,
    state: FSMContext,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    order_service: OrderService,
    offer_response_service: OfferResponseService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    country_repo: CountryRepository | None = None,
    order_cancellation_service: OrderCancellationService | None = None,
    order_summary_service=None,
    client_order_view_service: ClientOrderViewService | None = None,
    order_work_results_service=None,
) -> None:
    """Show my orders from profile inline menu."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    locale = user_locale
    order_msgs = await bot_texts_service.get_many(
        [
            "msg_profile_not_found_role",
            "msg_my_orders_blocked",
            "msg_my_orders_pause",
        ],
        locale,
    )
    user = await get_user_and_ensure_allowed_callback(
        incoming,
        messenger_client,
        user_role_service,
        user_not_found_msg=order_msgs.get("msg_profile_not_found_role", ""),
        blocked_msg=order_msgs.get("msg_my_orders_blocked", ""),
        pause_msg=order_msgs.get("msg_my_orders_pause", ""),
    )
    if user is None:
        return
    advertiser = await profile_service.get_advertiser_profile(user.user_id)
    blogger = await profile_service.get_blogger_profile(user.user_id)
    role = callback_role(incoming.data)
    if role == "blogger":
        advertiser = None
    elif role == "advertiser":
        blogger = None
    if role:
        await state.update_data(profile_view_role=role)
    await _send_my_orders_content(
        incoming,
        state,
        user,
        advertiser,
        blogger,
        order_service,
        offer_response_service,
        config,
        bot_texts_service,
        messenger_client,
        locale,
        country_repo=country_repo,
        order_cancellation_service=order_cancellation_service,
        order_summary_service=order_summary_service,
        client_order_view_service=client_order_view_service,
        order_work_results_service=order_work_results_service,
    )


@router.callback_query(
    lambda c: (
        c.data
        and (
            c.data.startswith(_MY_ORDERS_CALLBACK_PREFIX)
            or c.data.startswith(_MY_ORDERS_BLOGGER_CALLBACK_PREFIX)
        )
    )
)
async def paginate_orders(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    order_service: OrderService,
    offer_response_service: OfferResponseService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    country_repo: CountryRepository | None = None,
    order_cancellation_service: OrderCancellationService | None = None,
    order_summary_service=None,
    client_order_view_service: ClientOrderViewService | None = None,
) -> None:
    """Handle pagination for advertiser and blogger orders."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    locale = user_locale
    order_msgs = await bot_texts_service.get_many(
        [
            "msg_profile_not_found_role",
            "msg_my_orders_blocked",
            "msg_my_orders_pause",
        ],
        locale,
    )
    user = await get_user_and_ensure_allowed_callback(
        incoming,
        messenger_client,
        user_role_service,
        user_not_found_msg=order_msgs.get("msg_profile_not_found_role", ""),
        blocked_msg=order_msgs.get("msg_my_orders_blocked", ""),
        pause_msg=order_msgs.get("msg_my_orders_pause", ""),
    )
    if user is None:
        return

    currency_map = await _build_currency_map(country_repo)
    order_texts = await bot_texts_service.get_many(
        list(MY_ORDERS_TEXTS_KEYS), locale
    )
    data = incoming.data or ""
    if data.startswith(_MY_ORDERS_BLOGGER_CALLBACK_PREFIX):
        raw = data.split(_MY_ORDERS_BLOGGER_CALLBACK_PREFIX, 1)[-1]
        blogger = await profile_service.get_blogger_profile(user.user_id)
        if blogger is None:
            msg = await bot_texts_service.get(
                "msg_blogger_profile_empty", locale
            )
            await messenger_client.answer_callback(
                callback_id=incoming.callback_id,
                text=msg,
            )
            return
        try:
            page = int(raw)
        except ValueError:
            page = 1
        order_responses = await creator_order_pairs(
            user.user_id, offer_response_service, order_service
        )
        text, keyboard = _render_blogger_orders_page(
            order_responses,
            page=page,
            currency_map=currency_map,
            default_currency_symbol=config.market.currency_symbol,
            texts=order_texts,
            locale=locale,
        )
    else:
        raw = data.split(_MY_ORDERS_CALLBACK_PREFIX, 1)[-1]
        advertiser = await profile_service.get_advertiser_profile(user.user_id)
        if advertiser is None:
            msg = await bot_texts_service.get(
                "msg_advertiser_profile_empty", locale
            )
            await messenger_client.answer_callback(
                callback_id=incoming.callback_id,
                text=msg,
            )
            return
        try:
            page = int(raw)
        except ValueError:
            page = 1
        orders = sorted(
            await order_service.list_by_advertiser(user.user_id),
            key=lambda item: item.created_at,
            reverse=True,
        )
        text, keyboard = await _render_page(
            orders,
            page=page,
            offer_response_service=offer_response_service,
            currency_map=currency_map,
            default_currency_symbol=config.market.currency_symbol,
            texts=order_texts,
            locale=locale,
            cancellation=order_cancellation_service,
            summary_enabled=order_summary_service is not None,
            payment_view=client_order_view_service,
            principal=principal_for(incoming, user.user_id),
        )

    if incoming.message_id:
        await messenger_client.edit_text(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            text=text,
            keyboard=keyboard,
        )
    await messenger_client.answer_callback(callback_id=incoming.callback_id)


@router.callback_query(
    lambda c: bool(
        c.data
        and (
            c.data == KEEP_ORDER
            or c.data.startswith(
                (CANCEL_ORDER_PREFIX, CONFIRM_CANCEL_ORDER_PREFIX)
            )
        )
    )
)
async def cancel_order_callback(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    order_cancellation_service: OrderCancellationService | None = None,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger, adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = adapter.from_callback(callback)
    data = incoming.data or ""
    await messenger.answer_callback(callback_id=incoming.callback_id)
    if incoming.chat_id != incoming.user.external_id:
        return
    if data == KEEP_ORDER:
        if incoming.message_id:
            await messenger.edit_text(
                chat_id=incoming.chat_id,
                message_id=incoming.message_id,
                text=customer_text(user_locale, "order_keep_button"),
                keyboard=None,
            )
        return
    user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    confirm = data.startswith(CONFIRM_CANCEL_ORDER_PREFIX)
    try:
        order_id = UUID(data.split(":", 2)[2])
        if user is None or order_cancellation_service is None:
            raise PermissionError("customer_order_forbidden")
        result = await order_cancellation_service.cancel(
            user.user_id,
            order_id,
            principal=principal_for(incoming, user.user_id),
            confirm=confirm,
        )
    except (ValueError, PermissionError):
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(user_locale, "order_cancel_unavailable"),
        )
        return
    text = customer_text(
        user_locale, f"order_cancel_{result}", number=order_number(order_id)
    )
    if result == "confirm":
        keyboard = cancellation_confirmation(order_id, user_locale)
    elif result in {"paid", "processing"}:
        keyboard = payment_help_keyboard(order_id, user_locale)
    else:
        keyboard = None
    if confirm and incoming.message_id:
        await messenger.edit_text(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            text=text,
            keyboard=keyboard,
        )
    else:
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=text,
            keyboard=keyboard,
        )


async def _payment_states(
    orders: list[Order],
    payment_view: ClientOrderViewService | None,
    principal: AuthenticatedMessengerPrincipal | None,
) -> dict[UUID, str]:
    if payment_view is None or principal is None:
        return {}
    order_ids = [order.order_id for order in orders if not order.complimentary]
    if not order_ids:
        return {}
    try:
        return await payment_view.payment_states(principal, order_ids)
    except Exception as exc:
        logger.warning(
            "Order payment labels unavailable",
            extra={"error_type": type(exc).__name__},
        )
        return {}


def _payment_label(order: Order, state: str | None, locale: str) -> str:
    if order.complimentary:
        state = "complimentary"
    elif state == "unpaid" and order.status == OrderStatus.NEW:
        state = "awaiting"
    return customer_text(locale, f"order_payment_{state}") if state else ""


def _order_results_button(order, number, summary_enabled, cancelled):
    if order.status not in (OrderStatus.ACTIVE, OrderStatus.CLOSED):
        return None
    if order.work_results_enabled:
        return Button(
            f"Итоги работы №{number}",
            callback_data=f"wr:order:{order.order_id.hex}",
        )
    if (
        summary_enabled
        and order.financial_version is not None
        and not order.complimentary
        and order.order_id not in cancelled
    ):
        return summary_button(order.order_id, number)
    return None


async def _render_page(
    orders,
    page: int,
    offer_response_service: OfferResponseService,
    currency_map: dict[str, str] | None = None,
    default_currency_symbol: str = "₽",
    texts: dict[str, str] | None = None,
    *,
    locale: str = "ru",
    cancellation: OrderCancellationService | None = None,
    summary_enabled: bool = False,
    payment_view: ClientOrderViewService | None = None,
    principal: AuthenticatedMessengerPrincipal | None = None,
) -> tuple[str, Keyboard]:
    """Render paginated orders list."""
    t = texts or {}
    cur_map = currency_map or {}
    total_pages = max(1, ceil(len(orders) / _PAGE_SIZE))
    page = max(1, min(page, total_pages))
    start = (page - 1) * _PAGE_SIZE
    end = start + _PAGE_SIZE
    slice_orders = orders[start:end]
    cancelled = (
        await cancellation.cancelled_orders(
            [
                order.order_id
                for order in slice_orders
                if order.status == OrderStatus.CLOSED
            ]
        )
        if cancellation is not None
        else set()
    )

    payment_states = await _payment_states(
        slice_orders, payment_view, principal
    )

    title_tpl = t.get(
        "msg_orders_title", "Ваши заказы (страница {page}/{total_pages}):"
    )
    lines = [title_tpl.format(page=page, total_pages=total_pages)]
    buttons_rows: list[list[Button]] = []

    for idx, order in enumerate(slice_orders):
        creation_number = len(orders) - start - idx
        matched_count = await offer_response_service.count_by_order(
            order.order_id
        )
        status_key = ORDER_STATUS_KEYS.get(order.status, "msg_status_new")
        status_label = t.get(status_key, order.status.value)
        if order.order_id in cancelled:
            status_label = customer_text(locale, "order_cancel_status")
        status_line = t.get(
            "msg_order_status", "Статус: {status_label}"
        ).format(status_label=status_label)
        creators_line = t.get(
            "msg_order_creators", "Креаторов: {bloggers_needed}"
        ).format(bloggers_needed=order.bloggers_needed)
        matched_line = t.get(
            "msg_order_matched",
            "Подобрано: {matched_count} / {bloggers_needed}",
        ).format(
            matched_count=matched_count, bloggers_needed=order.bloggers_needed
        )
        date_created_line = t.get(
            "msg_order_date_created", "Дата создания: {date}"
        ).format(date=_format_date(order.created_at))
        date_completed_line = t.get(
            "msg_order_date_completed", "Дата завершения: {date}"
        ).format(date=_format_date(order.completed_at))
        link_line = t.get("msg_order_link", "Ссылка на проект: {link}").format(
            link=order.product_link
        )
        sym = cur_map.get(order.currency, default_currency_symbol)
        order_lines = [
            f"№ {creation_number}",
            status_line,
            creators_line,
            matched_line,
            *_format_price_and_barter(order, sym, t),
            date_created_line,
            date_completed_line,
            link_line,
        ]
        payment_label = _payment_label(
            order, payment_states.get(order.order_id), locale
        )
        if payment_label:
            order_lines.insert(2, payment_label)
        lines.append("\n".join(order_lines))
        result_button = _order_results_button(
            order, creation_number, summary_enabled, cancelled
        )
        if result_button:
            buttons_rows.append([result_button])
        if order.status == OrderStatus.NEW:
            pay_btn_tpl = t.get(
                "btn_pay_order", "💳 Оплатить №{creation_number}"
            )
            buttons_rows.append(
                [
                    Button(
                        text=pay_btn_tpl.format(
                            creation_number=creation_number
                        ),
                        callback_data=f"{PAY_ORDER_CALLBACK_PREFIX}{order.order_id}",
                    )
                ]
            )
            if cancellation is not None:
                buttons_rows[-1].append(
                    cancel_order_button(
                        order.order_id, locale, f" №{creation_number}"
                    )
                )
            buttons_rows.append(
                [
                    payment_help_button(
                        order.order_id, locale, f" №{creation_number}"
                    )
                ]
            )

    btn_back = t.get("btn_back_arrow", "⬅️ Назад")
    btn_forward = t.get("btn_forward_arrow", "Вперед ➡️")
    nav_buttons: list[Button] = []
    if page > 1:
        nav_buttons.append(
            Button(
                text=btn_back,
                callback_data=f"{_MY_ORDERS_CALLBACK_PREFIX}{page - 1}",
            )
        )
    if page < total_pages:
        nav_buttons.append(
            Button(
                text=btn_forward,
                callback_data=f"{_MY_ORDERS_CALLBACK_PREFIX}{page + 1}",
            )
        )
    if nav_buttons:
        buttons_rows.append(nav_buttons)

    keyboard = Keyboard(kind=KeyboardKind.INLINE, rows=buttons_rows)
    return "\n\n".join(lines), keyboard


def _render_blogger_orders_page(
    order_responses: list[tuple[Order, OfferDispatch]],
    page: int = 1,
    currency_map: dict[str, str] | None = None,
    default_currency_symbol: str = "₽",
    texts: dict[str, str] | None = None,
    locale: str = "ru",
) -> tuple[str, Keyboard]:
    """Render paginated list of orders the blogger responded to."""
    t = texts or {}
    cur_map = currency_map or {}
    total_pages = max(1, ceil(len(order_responses) / _PAGE_SIZE))
    page = max(1, min(page, total_pages))
    start = (page - 1) * _PAGE_SIZE
    end = start + _PAGE_SIZE
    slice_pairs = order_responses[start:end]

    orders_sorted_by_created = sorted(
        order_responses, key=lambda pair: pair[0].created_at
    )
    order_id_to_number = {
        order.order_id: idx + 1
        for idx, (order, _) in enumerate(orders_sorted_by_created)
    }

    title_tpl = t.get(
        "msg_orders_blogger_title",
        "Заказы, на которые вы откликнулись (страница {page}/{total_pages}):",
    )
    lines = [title_tpl.format(page=page, total_pages=total_pages)]
    buttons_rows: list[list[Button]] = []

    for order, _response in slice_pairs:
        creation_number = order_id_to_number.get(order.order_id, 0)
        status_key = ORDER_STATUS_KEYS.get(order.status, "msg_status_new")
        status_label = t.get(status_key, order.status.value)
        status_line = t.get(
            "msg_order_status", "Статус: {status_label}"
        ).format(status_label=status_label)
        format_line = t.get("msg_order_format", "Формат: {order_type}").format(
            order_type=_format_order_type(order, t)
        )
        sym = cur_map.get(order.currency, default_currency_symbol)
        order_lines = [
            f"№ {creation_number} · {creator_order_title(order)}",
            "Отклик принят в подборку"
            if locale.startswith("ru")
            else "Response selected",
            status_line,
            format_line,
            *_format_price_and_barter(order, sym, t),
        ]
        lines.append("\n".join(order_lines))
        buttons_rows.append(
            [
                creator_order_button(
                    order.order_id, locale, page=page, number=creation_number
                )
            ]
        )

    btn_back = t.get("btn_back_arrow", "⬅️ Назад")
    btn_forward = t.get("btn_forward_arrow", "Вперед ➡️")
    nav_buttons: list[Button] = []
    if page > 1:
        nav_buttons.append(
            Button(
                text=btn_back,
                callback_data=f"{_MY_ORDERS_BLOGGER_CALLBACK_PREFIX}{page - 1}",
            )
        )
    if page < total_pages:
        nav_buttons.append(
            Button(
                text=btn_forward,
                callback_data=f"{_MY_ORDERS_BLOGGER_CALLBACK_PREFIX}{page + 1}",
            )
        )
    if nav_buttons:
        buttons_rows.append(nav_buttons)

    keyboard = Keyboard(kind=KeyboardKind.INLINE, rows=buttons_rows)
    return "\n\n".join(lines), keyboard


def _creator_workspace_page(
    view: CreatorOrderView,
    order_id: UUID,
    action: str,
    page: int,
    part: int,
    locale: str,
) -> tuple[str, Keyboard]:
    ru = locale.startswith("ru")
    brief = action == "brief"
    heading = (
        ("ТЗ и материалы" if ru else "Brief and materials")
        if brief
        else view.title
    )
    body = view.brief if brief else view.summary
    # Keep even all-emoji legacy descriptions below Telegram's UTF-16 limit.
    chunk = 1800
    last = max(0, (len(body) - 1) // chunk)
    part = min(max(0, part), last)
    text = (heading + "\n\n" + body[part * chunk : (part + 1) * chunk]).strip()
    rows: list[list[Button]] = []

    def button(label: str, mode: str, offset: int = 0) -> Button:
        return Button(
            label, callback_data=f"cw:{mode}:{order_id.hex}:{page}:{offset}"
        )

    nav = []
    mode = "brief" if brief else "card"
    if part:
        nav.append(button("←", mode, part - 1))
    if part < last:
        nav.append(button("→", mode, part + 1))
    if nav:
        rows.append(nav)
    if brief:
        if view.document:
            rows.append(
                [
                    Button(
                        "Документ с ТЗ" if ru else "Brief document",
                        url=view.document,
                    )
                ]
            )
        if view.product:
            rows.append(
                [
                    Button(
                        "Карточка товара" if ru else "Product page",
                        url=view.product,
                    )
                ]
            )
    else:
        rows.append(
            [button("Открыть полное ТЗ" if ru else "Open full brief", "brief")]
        )
    if view.contact:
        rows.append([Button(view.contact_label, url=view.contact)])
    rows.append(
        [Button("Поддержка UMC" if ru else "UMC support", url=view.support)]
    )
    if brief:
        rows.append([button("← К заказу" if ru else "← Order", "card")])
    rows.append(
        [
            Button(
                "← Мои заказы" if ru else "← My orders",
                callback_data=f"{_MY_ORDERS_BLOGGER_CALLBACK_PREFIX}{page}",
            )
        ]
    )
    return text, Keyboard(KeyboardKind.INLINE, rows)


@router.callback_query(lambda c: (c.data or "").startswith("cw:"))
async def open_creator_order(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    offer_response_service: OfferResponseService,
    order_service: OrderService,
    config: AppConfig,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_work_results_service=None,
) -> None:
    messenger, adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = adapter.from_callback(callback)
    await show_creator_workspace(
        incoming,
        messenger,
        user_role_service,
        offer_response_service,
        order_service,
        config,
        user_locale,
        order_work_results_service,
    )


async def show_creator_workspace(
    incoming: IncomingCallback,
    messenger: MessengerClient,
    user_role_service: UserRoleService,
    offer_response_service: OfferResponseService,
    order_service: OrderService,
    config: AppConfig,
    user_locale: str,
    order_work_results_service=None,
) -> None:
    is_max = incoming.user.messenger_type == MessengerType.MAX
    unavailable = (
        "Заказ недоступен"
        if user_locale.startswith("ru")
        else "Order unavailable"
    )
    try:
        _, action, key, page_s, part_s = (incoming.data or "").split(":")
        order_id, page, part = UUID(key), int(page_s), int(part_s)
        if (
            action not in {"entry", "card", "brief"}
            or (not is_max and incoming.chat_id != incoming.user.external_id)
            or not incoming.message_id
        ):
            raise ValueError
    except ValueError:
        await messenger.answer_callback(
            callback_id=incoming.callback_id, text=unavailable
        )
        return
    user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    view = (
        await read_creator_order(
            order_id,
            user,
            offer_response_service,
            order_service,
            user_role_service,
            user_locale,
            config.market.support_contact,
        )
        if user
        and (
            not is_max
            or (user.max_chat_id and incoming.chat_id == user.max_chat_id)
        )
        else None
    )
    if view is None or user is None:
        await messenger.answer_callback(
            callback_id=incoming.callback_id, text=unavailable
        )
        return
    text, keyboard = _creator_workspace_page(
        view, order_id, action, page, part, user_locale
    )
    if order_work_results_service is not None:
        principal = principal_for(incoming, user.user_id)
        async with (
            order_work_results_service.transactions.transaction() as session
        ):
            results = await order_work_results_service.list(
                principal, order_id, session=session
            )
        if results:
            from ugc_bot.bot.telegram.order_work_results import work_url

            url = work_url(
                config.webhook.webhook_base_url, order_id, user.user_id, "link"
            )
            keyboard.rows.insert(-1, [Button("Сдать ссылку", web_app_url=url)])
    await messenger.answer_callback(callback_id=incoming.callback_id)
    if action == "entry":
        # The original offer may be a photo or carry publication actions.
        await messenger.send_text(
            chat_id=incoming.chat_id, text=text, keyboard=keyboard
        )
    else:
        await messenger.edit_text(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            text=text,
            keyboard=keyboard,
        )
