"""Order creation flow handlers."""

import logging
from typing import Any
from uuid import UUID

from aiogram import Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ugc_bot.application.messenger.dto import Button, IncomingCallback
from ugc_bot.application.messenger.ports import (
    MessengerClient,
    MessengerEventAdapter,
)
from ugc_bot.application.ports import CountryRepository
from ugc_bot.application.services.admin_notification_service import (
    notify_admins_about_order_created,
)
from ugc_bot.application.services.advertiser_registration_service import (
    AdvertiserRegistrationService,
)
from ugc_bot.application.services.bot_texts_service import BotTextsService
from ugc_bot.application.services.contact_pricing_service import (
    ContactPricingService,
)
from ugc_bot.application.services.content_moderation_service import (
    ContentModerationService,
)
from ugc_bot.application.services.order_service import OrderService
from ugc_bot.application.services.payment_service import PaymentService
from ugc_bot.application.services.profile_service import ProfileService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot import customer_actions
from ugc_bot.bot.customer_intake import (
    ACCOMPANIMENT_CALLBACK_PREFIX,
    CONSULTATION_CALLBACK_PREFIX,
    ask_platforms,
    begin_intake,
    choose_platforms,
    complete_intake,
    format_rubles,
    record_activity,
    upload_telegram_image,
)
from ugc_bot.bot.telegram.filters import TextEqualsKey
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_ORDER_AGREE,
    CALLBACK_PROFILE_MENU_CREATE_ORDER,
    PAY_ORDER_CALLBACK_PREFIX,
    confirm_agreement_inline_keyboard,
    flow_inline_keyboard,
    flow_keyboard_remove,
)
from ugc_bot.bot.telegram.handlers.order_controls import (
    cancel_order_button,
    payment_help_button,
    payment_help_keyboard,
)
from ugc_bot.bot.telegram.handlers.order_creation_states import (
    CALLBACK_ORDER_BLOGGERS_PREFIX,
    CALLBACK_ORDER_CONTENT_ADS,
    CALLBACK_ORDER_CONTENT_BOTH,
    CALLBACK_ORDER_CONTENT_SOCIAL,
    CALLBACK_ORDER_COOP_BARTER,
    CALLBACK_ORDER_COOP_BOTH,
    CALLBACK_ORDER_COOP_PAYMENT,
    CALLBACK_ORDER_DEADLINES_PREFIX,
    CALLBACK_ORDER_PHOTO_ADD,
    CALLBACK_ORDER_PHOTO_SKIP,
    CALLBACK_ORDER_TYPE_PLACEMENT,
    CALLBACK_ORDER_TYPE_STORIES,
    CALLBACK_ORDER_TYPE_UGC,
    CONTENT_USAGE_ADS,
    CONTENT_USAGE_BOTH,
    CONTENT_USAGE_SOCIAL,
    CONTENT_USAGE_TO_OFFER,
    COOP_BARTER,
    COOP_BOTH,
    COOP_PAYMENT,
    DEADLINES_3,
    DEADLINES_7,
    DEADLINES_14,
    DEADLINES_TO_OFFER,
    ORDER_PHOTO_ADD,
    ORDER_PHOTO_SKIP,
    ORDER_TYPE_STORIES,
    ORDER_TYPE_UGC_ONLY,
    ORDER_TYPE_UGC_PLUS_PLACEMENT,
    OrderCreationStates,
    bloggers_needed_keyboard,
    content_usage_keyboard,
    cooperation_format_keyboard,
    deadlines_keyboard,
    order_photo_keyboard,
    order_type_keyboard,
)
from ugc_bot.bot.telegram.handlers.payments import send_order_invoice
from ugc_bot.bot.telegram.handlers.profile import _ADVERTISER_AGREEMENTS_STATE
from ugc_bot.bot.telegram.handlers.security_warnings import (
    ORDER_CREATED_MESSAGE,
)
from ugc_bot.bot.telegram.handlers.utils import (
    format_agreements_message,
    get_user_and_ensure_allowed,
    get_user_and_ensure_allowed_callback,
    parse_user_id_from_state,
    resolve_currency_symbol,
    resolve_messenger_dependencies,
)
from ugc_bot.bot.telegram.navigation import NavigationMiddleware
from ugc_bot.bot.telegram.validators import (
    VALIDATOR_ERR_KEYS,
    normalize_url,
    validate_barter_description,
    validate_geography,
    validate_offer_text,
    validate_price,
    validate_product_link,
)
from ugc_bot.bot.texts.defaults.customer import customer_text
from ugc_bot.config import AppConfig
from ugc_bot.domain.enums import MessengerType, OrderType
from ugc_bot.infrastructure.messenger.telegram.state import AiogramStateStore

router = Router()
_navigation = NavigationMiddleware("advertiser")
router.message.middleware(_navigation)
router.callback_query.middleware(_navigation)
logger = logging.getLogger(__name__)


@router.message(Command("stop_reminders"))
async def handle_stop_reminders(
    message: Message,
    user_role_service: UserRoleService,
    client_followup_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await customer_actions.stop_reminders(
        event_adapter.from_message(message),
        messenger_client,
        user_role_service,
        client_followup_service,
    )


@router.message(Command("support_order"))
async def handle_customer_help(
    message: Message,
    user_role_service: UserRoleService,
    order_service: OrderService,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await customer_actions.show_help(
        event_adapter.from_message(message),
        messenger_client,
        user_role_service,
        order_service,
    )


@router.message(Command("services"))
async def handle_customer_services(
    message: Message,
    config: AppConfig,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await customer_actions.show_services(
        event_adapter.from_message(message),
        messenger_client,
        config,
        user_locale,
    )


async def _remove_inline_keyboard_from_callback(
    incoming: IncomingCallback,
    messenger_client: MessengerClient,
    selected_label: str | None = None,
) -> None:
    """Remove inline keyboard; if selected_label given, show it in message."""
    if not incoming.message_id:
        return
    if selected_label and incoming.message_text:
        await messenger_client.edit_text(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            text=f"{incoming.message_text}: {selected_label}",
        )
    else:
        await messenger_client.edit_reply_markup(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            keyboard=None,
        )


@router.message(Command("create_order"))
@router.message(TextEqualsKey("btn_create_order"))
async def start_order_creation(
    message: Message,
    state: FSMContext,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    order_service: OrderService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
) -> None:
    """Start order creation flow."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    locale = user_locale
    allow_msgs = await bot_texts_service.get_many(
        [
            "msg_profile_not_found_role",
            "msg_order_creation_blocked",
            "msg_order_creation_pause",
        ],
        locale,
    )
    user = await get_user_and_ensure_allowed(
        incoming,
        messenger_client,
        user_role_service,
        user_not_found_msg=allow_msgs.get("msg_profile_not_found_role", ""),
        blocked_msg=allow_msgs.get("msg_order_creation_blocked", ""),
        pause_msg=allow_msgs.get("msg_order_creation_pause", ""),
    )
    if user is None:
        return
    advertiser = await profile_service.get_advertiser_profile(user.user_id)
    if advertiser is None:
        msg_fill = await bot_texts_service.get(
            "msg_advertiser_profile_fill", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_fill,
        )
        return

    agreement_confirmed_at = getattr(advertiser, "agreement_confirmed_at", None)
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
        msg_confirm_intro = agree_texts.get("msg_confirm_agreement", "")
        agreements_text = format_agreements_message(
            config,
            intro=msg_confirm_intro,
            texts=agree_texts,
            country_code=user.country,
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=agreements_text,
            keyboard=confirm_agreement_inline_keyboard(
                CALLBACK_ORDER_AGREE, agree_texts
            ),
            parse_mode="HTML",
        )
        await state_store.update_data(
            user_id=user.user_id, flow_type="order_creation"
        )
        await state_store.set_state(_ADVERTISER_AGREEMENTS_STATE)
        return

    if order_intake_service is not None:
        await state_store.clear()
        await state_store.update_data(canonical_intake=True)
    await state_store.update_data(user_id=str(user.user_id), locale=user_locale)
    await begin_intake(
        incoming, user.user_id, state_store, client_followup_service
    )
    order_type_texts = await bot_texts_service.get_many(
        [
            "order_type_ugc_only",
            "order_type_ugc_placement",
            "order_type_stories",
        ],
        locale,
    )
    msg_what_need = await bot_texts_service.get("msg_what_do_you_need", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_what_need,
        keyboard=flow_inline_keyboard(
            rows=order_type_keyboard(order_type_texts)
        ),
    )
    await state_store.set_state(OrderCreationStates.order_type.state)


@router.callback_query(lambda c: c.data == CALLBACK_PROFILE_MENU_CREATE_ORDER)
async def start_order_creation_from_profile_callback(
    callback: CallbackQuery,
    state: FSMContext,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    order_service: OrderService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
) -> None:
    """Start order creation from profile inline menu."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(incoming, messenger_client)
    state_store = AiogramStateStore(state)
    locale = user_locale
    allow_msgs = await bot_texts_service.get_many(
        [
            "msg_profile_not_found_role",
            "msg_order_creation_blocked",
            "msg_order_creation_pause",
        ],
        locale,
    )
    user = await get_user_and_ensure_allowed_callback(
        incoming,
        messenger_client,
        user_role_service,
        user_not_found_msg=allow_msgs.get("msg_profile_not_found_role", ""),
        blocked_msg=allow_msgs.get("msg_order_creation_blocked", ""),
        pause_msg=allow_msgs.get("msg_order_creation_pause", ""),
    )
    if user is None:
        return
    advertiser = await profile_service.get_advertiser_profile(user.user_id)
    if advertiser is None:
        msg_fill = await bot_texts_service.get(
            "msg_advertiser_profile_fill", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_fill,
        )
        return
    agreement_confirmed_at = getattr(advertiser, "agreement_confirmed_at", None)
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
        msg_confirm_intro = agree_texts.get("msg_confirm_agreement", "")
        agreements_text = format_agreements_message(
            config,
            intro=msg_confirm_intro,
            texts=agree_texts,
            country_code=user.country,
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=agreements_text,
            keyboard=confirm_agreement_inline_keyboard(
                CALLBACK_ORDER_AGREE, agree_texts
            ),
            parse_mode="HTML",
        )
        await state_store.update_data(
            user_id=user.user_id, flow_type="order_creation"
        )
        await state_store.set_state(_ADVERTISER_AGREEMENTS_STATE)
        return
    if order_intake_service is not None:
        await state_store.clear()
        await state_store.update_data(canonical_intake=True)
    await state_store.update_data(user_id=str(user.user_id), locale=user_locale)
    await begin_intake(
        incoming, user.user_id, state_store, client_followup_service
    )
    order_type_texts = await bot_texts_service.get_many(
        [
            "order_type_ugc_only",
            "order_type_ugc_placement",
            "order_type_stories",
        ],
        locale,
    )
    msg_what_need = await bot_texts_service.get("msg_what_do_you_need", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_what_need,
        keyboard=flow_inline_keyboard(
            rows=order_type_keyboard(order_type_texts)
        ),
    )
    await state_store.set_state(OrderCreationStates.order_type.state)


@router.callback_query(lambda c: c.data == CALLBACK_ORDER_AGREE)
async def handle_order_agree_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    advertiser_registration_service: AdvertiserRegistrationService,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Confirm agreement in order creation flow and show order type."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != _ADVERTISER_AGREEMENTS_STATE:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    data = await state_store.get_data()
    if data.get("flow_type") != "order_creation":
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    user_id = parse_user_id_from_state(data, key="user_id")
    if user_id is None:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        locale = user_locale
        msg_expired = await bot_texts_service.get(
            "msg_session_expired_orders", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_expired,
        )
        await state_store.clear()
        return
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(incoming, messenger_client)
    await advertiser_registration_service.confirm_advertiser_agreement(
        user_id=user_id,
    )
    if order_intake_service is not None:
        await state_store.clear()
        await state_store.update_data(
            user_id=str(user_id), locale=user_locale, canonical_intake=True
        )
    await state_store.update_data(flow_type=None)
    await begin_intake(incoming, user_id, state_store, client_followup_service)
    locale = user_locale
    order_type_texts = await bot_texts_service.get_many(
        [
            "order_type_ugc_only",
            "order_type_ugc_placement",
            "order_type_stories",
        ],
        locale,
    )
    msg_what = await bot_texts_service.get("msg_what_do_you_need", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_what,
        keyboard=flow_inline_keyboard(
            rows=order_type_keyboard(order_type_texts)
        ),
    )
    await state_store.set_state(OrderCreationStates.order_type.state)


@router.callback_query(
    lambda c: (
        c.data
        in (
            CALLBACK_ORDER_TYPE_UGC,
            CALLBACK_ORDER_TYPE_PLACEMENT,
            CALLBACK_ORDER_TYPE_STORIES,
        )
    )
)
async def handle_order_type_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store order type from inline and ask offer text."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != OrderCreationStates.order_type.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    data = incoming.data or ""
    if data == CALLBACK_ORDER_TYPE_UGC:
        order_type = OrderType.UGC_ONLY
    elif data == CALLBACK_ORDER_TYPE_STORIES:
        order_type = OrderType.STORIES
    elif data == CALLBACK_ORDER_TYPE_PLACEMENT:
        order_type = OrderType.UGC_PLUS_PLACEMENT
    else:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    locale = user_locale
    order_type_texts = await bot_texts_service.get_many(
        [
            "order_type_ugc_only",
            "order_type_ugc_placement",
            "order_type_stories",
        ],
        locale,
    )
    label = (
        order_type_texts.get("order_type_ugc_only", ORDER_TYPE_UGC_ONLY)
        if data == CALLBACK_ORDER_TYPE_UGC
        else order_type_texts.get(
            "order_type_ugc_placement", ORDER_TYPE_UGC_PLUS_PLACEMENT
        )
    )
    if data == CALLBACK_ORDER_TYPE_STORIES:
        label = order_type_texts.get("order_type_stories", ORDER_TYPE_STORIES)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=label
    )
    await state_store.update_data(order_type=order_type.value)
    msg_task = await bot_texts_service.get("msg_order_task_description", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_task,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.offer_text.state)


@router.message(OrderCreationStates.order_type)
async def handle_order_type(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store order type and ask for offer text."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    text = (incoming.text or "").strip()
    if text == ORDER_TYPE_UGC_ONLY:
        order_type = OrderType.UGC_ONLY
    elif text == ORDER_TYPE_STORIES:
        order_type = OrderType.STORIES
    elif text == ORDER_TYPE_UGC_PLUS_PLACEMENT:
        order_type = OrderType.UGC_PLUS_PLACEMENT
    else:
        locale = user_locale
        order_type_texts = await bot_texts_service.get_many(
            [
                "order_type_ugc_only",
                "order_type_ugc_placement",
                "order_type_stories",
            ],
            locale,
        )
        msg_choose = await bot_texts_service.get(
            "msg_choose_from_keyboard", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_choose,
            keyboard=flow_inline_keyboard(
                rows=order_type_keyboard(order_type_texts)
            ),
        )
        return

    await state_store.update_data(order_type=order_type.value)
    locale = user_locale
    msg_task = await bot_texts_service.get("msg_order_task_description", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_task,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.offer_text.state)


@router.message(OrderCreationStates.offer_text)
async def handle_offer_text(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle offer text and ask cooperation format."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    locale = user_locale
    validator_texts = await bot_texts_service.get_many(
        list(VALIDATOR_ERR_KEYS), locale
    )
    offer_text = (incoming.text or "").strip()
    err = validate_offer_text(offer_text, texts=validator_texts)
    if err is not None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=err,
            keyboard=flow_keyboard_remove(),
        )
        return

    await state_store.update_data(offer_text=offer_text)
    coop_texts = await bot_texts_service.get_many(
        ["coop_barter", "coop_payment", "coop_both"], locale
    )
    msg_coop = await bot_texts_service.get("msg_coop_format", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_coop,
        keyboard=flow_inline_keyboard(
            rows=cooperation_format_keyboard(coop_texts)
        ),
    )
    await state_store.set_state(OrderCreationStates.cooperation_format.state)


@router.callback_query(
    lambda c: (
        c.data
        in (
            CALLBACK_ORDER_COOP_BARTER,
            CALLBACK_ORDER_COOP_PAYMENT,
            CALLBACK_ORDER_COOP_BOTH,
        )
    )
)
async def handle_cooperation_format_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    currency_symbol: str = "",
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store cooperation format from inline and ask price/barter."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != OrderCreationStates.cooperation_format.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    data = incoming.data or ""
    coop_map = {
        CALLBACK_ORDER_COOP_BARTER: COOP_BARTER,
        CALLBACK_ORDER_COOP_PAYMENT: COOP_PAYMENT,
        CALLBACK_ORDER_COOP_BOTH: COOP_BOTH,
    }
    if data not in coop_map:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    canonical = coop_map[data]
    locale = user_locale
    coop_label_key = {
        CALLBACK_ORDER_COOP_BARTER: "coop_barter",
        CALLBACK_ORDER_COOP_PAYMENT: "coop_payment",
        CALLBACK_ORDER_COOP_BOTH: "coop_both",
    }[data]
    coop_texts = await bot_texts_service.get_many(
        ["coop_barter", "coop_payment", "coop_both"], locale
    )
    label = coop_texts.get(coop_label_key, canonical)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=label
    )
    await state_store.update_data(cooperation_format=canonical)
    msg_budget = (
        await bot_texts_service.get("msg_order_budget", locale)
    ).format(currency=currency_symbol)
    msg_barter = await bot_texts_service.get("msg_order_barter_ask", locale)
    if canonical == COOP_PAYMENT:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_budget,
            keyboard=flow_keyboard_remove(),
        )
        await state_store.set_state(OrderCreationStates.price.state)
        return
    if canonical == COOP_BARTER:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_barter,
            keyboard=flow_keyboard_remove(),
        )
        await state_store.set_state(
            OrderCreationStates.barter_description.state
        )
        return
    # Бартер + оплата
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_budget,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.price.state)


@router.message(OrderCreationStates.cooperation_format)
async def handle_cooperation_format(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    currency_symbol: str = "",
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store cooperation format from message text (e.g. tests)."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    text = (incoming.text or "").strip()
    if text not in (COOP_BARTER, COOP_PAYMENT, COOP_BOTH):
        locale = user_locale
        coop_texts = await bot_texts_service.get_many(
            ["coop_barter", "coop_payment", "coop_both"], locale
        )
        msg_choose = await bot_texts_service.get(
            "msg_choose_from_keyboard", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_choose,
            keyboard=flow_inline_keyboard(
                rows=cooperation_format_keyboard(coop_texts)
            ),
        )
        return
    await state_store.update_data(cooperation_format=text)
    locale = user_locale
    msg_budget = (
        await bot_texts_service.get("msg_order_budget", locale)
    ).format(currency=currency_symbol)
    msg_barter = await bot_texts_service.get("msg_order_barter_ask", locale)
    if text == COOP_PAYMENT:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_budget,
            keyboard=flow_keyboard_remove(),
        )
        await state_store.set_state(OrderCreationStates.price.state)
        return
    if text == COOP_BARTER:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_barter,
            keyboard=flow_keyboard_remove(),
        )
        await state_store.set_state(
            OrderCreationStates.barter_description.state
        )
        return
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_budget,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.price.state)


@router.message(OrderCreationStates.price)
async def handle_price(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    max_order_price: float,
    currency_symbol: str,
    allowed_blogger_counts: frozenset[int],
    user_locale: str = "ru",
    user_role_service: UserRoleService | None = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    country_repo: CountryRepository | None = None,
) -> None:
    """Handle price and optionally ask barter description."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    if (await state_store.get_data()).get("canonical_intake"):
        allowed_blogger_counts = frozenset(range(10, 201))
    if incoming.user and user_role_service:
        user_obj = await user_role_service.get_user(
            external_id=incoming.user.external_id,
            messenger_type=MessengerType.TELEGRAM,
        )
        currency_symbol = await resolve_currency_symbol(
            user_obj, country_repo, currency_symbol
        )
    raw = (incoming.text or "").replace(",", ".").strip()
    try:
        price = float(raw)
    except ValueError:
        locale = user_locale
        msg_enter = await bot_texts_service.get("msg_enter_number", locale)
        await messenger_client.send_text(
            chat_id=incoming.chat_id, text=msg_enter
        )
        return

    locale = user_locale
    validator_texts = await bot_texts_service.get_many(
        list(VALIDATOR_ERR_KEYS), locale
    )
    err = validate_price(
        price, max_order_price, currency_symbol, texts=validator_texts
    )
    if err is not None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=err,
            keyboard=flow_keyboard_remove(),
        )
        return

    await state_store.update_data(price=price)
    data = await state_store.get_data()
    msg_barter = await bot_texts_service.get("msg_order_barter_ask", locale)
    msg_how_many = await bot_texts_service.get("msg_how_many_creators", locale)
    if data.get("cooperation_format") == COOP_BOTH:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_barter,
            keyboard=flow_keyboard_remove(),
        )
        await state_store.set_state(
            OrderCreationStates.barter_description.state
        )
        return
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_how_many,
        keyboard=flow_inline_keyboard(
            rows=bloggers_needed_keyboard(allowed_blogger_counts)
        ),
    )
    await state_store.set_state(OrderCreationStates.bloggers_needed.state)


@router.message(OrderCreationStates.barter_description)
async def handle_barter_description(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    allowed_blogger_counts: frozenset[int],
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle barter description and ask bloggers needed."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    if (await state_store.get_data()).get("canonical_intake"):
        allowed_blogger_counts = frozenset(range(10, 201))
    locale = user_locale
    validator_texts = await bot_texts_service.get_many(
        list(VALIDATOR_ERR_KEYS), locale
    )
    barter_description = (incoming.text or "").strip()
    coop = (await state_store.get_data()).get("cooperation_format")
    required = coop == COOP_BOTH
    err = validate_barter_description(
        barter_description, required=required, texts=validator_texts
    )
    if err is not None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=err,
            keyboard=flow_keyboard_remove(),
        )
        return
    await state_store.update_data(barter_description=barter_description or None)
    msg_how_many = await bot_texts_service.get("msg_how_many_creators", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_how_many,
        keyboard=flow_inline_keyboard(
            rows=bloggers_needed_keyboard(allowed_blogger_counts)
        ),
    )
    await state_store.set_state(OrderCreationStates.bloggers_needed.state)


def _parse_bloggers_callback_data(data: str) -> int | None:
    """Parse bloggers count from callback_data order:bloggers:N."""
    if not data or not data.startswith(CALLBACK_ORDER_BLOGGERS_PREFIX):
        return None
    try:
        return int(data[len(CALLBACK_ORDER_BLOGGERS_PREFIX) :])
    except ValueError:
        return None


@router.callback_query(
    lambda c: c.data and c.data.startswith(CALLBACK_ORDER_BLOGGERS_PREFIX)
)
async def handle_bloggers_needed_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    allowed_blogger_counts: frozenset[int],
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store bloggers needed from inline and ask product link."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    if (await state_store.get_data()).get("canonical_intake"):
        allowed_blogger_counts = frozenset(range(10, 201))
    current = await state.get_state()
    if current != OrderCreationStates.bloggers_needed.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    bloggers_needed = _parse_bloggers_callback_data(incoming.data or "")
    if bloggers_needed is None or bloggers_needed not in allowed_blogger_counts:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=str(bloggers_needed)
    )
    await state_store.update_data(bloggers_needed=bloggers_needed)
    locale = user_locale
    msg_product = await bot_texts_service.get("msg_product_link", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_product,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.product_link.state)


@router.message(OrderCreationStates.bloggers_needed)
async def handle_bloggers_needed(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    allowed_blogger_counts: frozenset[int],
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store bloggers needed from allowed counts and ask product link."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    if (await state_store.get_data()).get("canonical_intake"):
        allowed_blogger_counts = frozenset(range(10, 201))
    raw = (incoming.text or "").strip()
    valid_strs = {str(c) for c in allowed_blogger_counts}
    if raw not in valid_strs:
        locale = user_locale
        counts_str = ", ".join(str(c) for c in sorted(allowed_blogger_counts))
        msg_choose = await bot_texts_service.get("msg_choose_count", locale)
        text = msg_choose.format(counts=counts_str)
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=text,
            keyboard=flow_inline_keyboard(
                rows=bloggers_needed_keyboard(allowed_blogger_counts)
            ),
        )
        return

    bloggers_needed = int(raw)
    await state_store.update_data(bloggers_needed=bloggers_needed)
    locale = user_locale
    msg_product = await bot_texts_service.get("msg_product_link", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_product,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.product_link.state)


@router.message(OrderCreationStates.product_link)
async def handle_product_link(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store product link and ask content usage."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    locale = user_locale
    validator_texts = await bot_texts_service.get_many(
        list(VALIDATOR_ERR_KEYS), locale
    )
    product_link = (incoming.text or "").strip()
    err = validate_product_link(product_link, texts=validator_texts)
    if err is not None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=err,
            keyboard=flow_keyboard_remove(),
        )
        return

    await state_store.update_data(product_link=normalize_url(product_link))
    photo_texts = await bot_texts_service.get_many(
        ["order_photo_add", "order_photo_skip"], locale
    )
    msg_photo_intro = await bot_texts_service.get(
        "msg_order_photo_intro", locale
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_photo_intro
        + "\n"
        + customer_text(user_locale, "customer_image_hint"),
        keyboard=flow_inline_keyboard(rows=order_photo_keyboard(photo_texts)),
    )
    await state_store.set_state(OrderCreationStates.order_photo.state)


@router.callback_query(
    lambda c: c.data in (CALLBACK_ORDER_PHOTO_ADD, CALLBACK_ORDER_PHOTO_SKIP)
)
async def handle_order_photo_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle order photo skip/add from inline."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != OrderCreationStates.order_photo.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    data = incoming.data or ""
    locale = user_locale
    photo_texts = await bot_texts_service.get_many(
        ["order_photo_add", "order_photo_skip"], locale
    )
    _photo_label_keys = {
        CALLBACK_ORDER_PHOTO_SKIP: "order_photo_skip",
        CALLBACK_ORDER_PHOTO_ADD: "order_photo_add",
    }
    label = photo_texts.get(
        _photo_label_keys.get(data, ""), _PHOTO_CALLBACK_TO_LABEL.get(data)
    )
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=label
    )
    content_texts = await bot_texts_service.get_many(
        ["content_social", "content_ads", "content_both"], locale
    )
    msg_where = await bot_texts_service.get("msg_where_use_ugc", locale)
    msg_send_photo = await bot_texts_service.get("msg_send_photo", locale)
    if data == CALLBACK_ORDER_PHOTO_SKIP:
        await state_store.update_data(
            product_photo_file_id=None, image_token=None
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_where,
            keyboard=flow_inline_keyboard(
                rows=content_usage_keyboard(content_texts)
            ),
        )
        await state_store.set_state(OrderCreationStates.content_usage.state)
        return
    if data == CALLBACK_ORDER_PHOTO_ADD:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_send_photo
            + "\n"
            + customer_text(user_locale, "customer_image_hint"),
            keyboard=flow_inline_keyboard(
                rows=order_photo_keyboard(photo_texts)
            ),
        )


@router.message(OrderCreationStates.order_photo)
async def handle_order_photo(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_intake_service: Any = None,
    order_image_service: Any = None,
) -> None:
    """Handle optional order photo: skip, add, or receive photo."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    text = (incoming.text or "").strip()
    locale = user_locale
    photo_texts = await bot_texts_service.get_many(
        ["order_photo_add", "order_photo_skip"], locale
    )
    content_texts = await bot_texts_service.get_many(
        ["content_social", "content_ads", "content_both"], locale
    )
    msg_where = await bot_texts_service.get("msg_where_use_ugc", locale)
    msg_send_photo = await bot_texts_service.get("msg_send_photo", locale)
    msg_photo_choose = await bot_texts_service.get(
        "msg_order_photo_choose", locale
    )
    if text == ORDER_PHOTO_SKIP:
        await state_store.update_data(
            product_photo_file_id=None, image_token=None
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_where,
            keyboard=flow_inline_keyboard(
                rows=content_usage_keyboard(content_texts)
            ),
        )
        await state_store.set_state(OrderCreationStates.content_usage.state)
        return
    if text == ORDER_PHOTO_ADD:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_send_photo
            + "\n"
            + customer_text(user_locale, "customer_image_hint"),
            keyboard=flow_inline_keyboard(
                rows=order_photo_keyboard(photo_texts)
            ),
        )
        return

    if order_intake_service is not None and (
        getattr(message, "document", None) or getattr(message, "photo", None)
    ):
        if await upload_telegram_image(
            message,
            incoming,
            state_store,
            messenger_client,
            order_image_service,
        ):
            await messenger_client.send_text(
                chat_id=incoming.chat_id,
                text=msg_where,
                keyboard=flow_inline_keyboard(
                    rows=content_usage_keyboard(content_texts)
                ),
            )
            await state_store.set_state(OrderCreationStates.content_usage.state)
        return

    if incoming.photo_file_ids:
        file_id = incoming.photo_file_ids[-1]
        await state_store.update_data(product_photo_file_id=file_id)
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_where,
            keyboard=flow_inline_keyboard(
                rows=content_usage_keyboard(content_texts)
            ),
        )
        await state_store.set_state(OrderCreationStates.content_usage.state)
        return

    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_photo_choose,
        keyboard=flow_inline_keyboard(rows=order_photo_keyboard(photo_texts)),
    )


@router.message(OrderCreationStates.content_usage)
async def handle_content_usage(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_intake_service: Any = None,
) -> None:
    """Store content usage and ask deadlines."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    text = (incoming.text or "").strip()
    locale = user_locale
    content_texts = await bot_texts_service.get_many(
        ["content_social", "content_ads", "content_both"], locale
    )
    if text not in (
        CONTENT_USAGE_SOCIAL,
        CONTENT_USAGE_ADS,
        CONTENT_USAGE_BOTH,
    ):
        msg_choose = await bot_texts_service.get(
            "msg_choose_from_keyboard", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_choose,
            keyboard=flow_inline_keyboard(
                rows=content_usage_keyboard(content_texts)
            ),
        )
        return

    content_usage_offer = CONTENT_USAGE_TO_OFFER.get(text, text)
    await state_store.update_data(content_usage=content_usage_offer)
    await _prepare_publication_deadline(
        config, state_store, order_intake_service
    )
    deadlines_texts = await bot_texts_service.get_many(
        ["deadlines_3", "deadlines_7", "deadlines_14"], locale
    )
    msg_deadline = (
        "За какой срок блогер должен сдать ссылку? "
        "Отсчёт со дня передачи контактов."
        if _publication_deadline_enabled(config, await state_store.get_data())
        else await bot_texts_service.get("msg_order_deadline", locale)
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_deadline,
        keyboard=flow_inline_keyboard(rows=deadlines_keyboard(deadlines_texts)),
    )
    await state_store.set_state(OrderCreationStates.deadlines.state)


_PHOTO_CALLBACK_TO_LABEL = {
    CALLBACK_ORDER_PHOTO_SKIP: ORDER_PHOTO_SKIP,
    CALLBACK_ORDER_PHOTO_ADD: ORDER_PHOTO_ADD,
}


# Button display labels shown in message after selection (emoji + full text).
# Contrast with _content_usage_from_callback() returning shorter offer string.
_CONTENT_USAGE_DISPLAY_LABEL = {
    CALLBACK_ORDER_CONTENT_SOCIAL: CONTENT_USAGE_SOCIAL,
    CALLBACK_ORDER_CONTENT_ADS: CONTENT_USAGE_ADS,
    CALLBACK_ORDER_CONTENT_BOTH: CONTENT_USAGE_BOTH,
}


def _content_usage_from_callback(data: str) -> str | None:
    """Map content usage callback to offer text."""
    m = {
        CALLBACK_ORDER_CONTENT_SOCIAL: CONTENT_USAGE_TO_OFFER[
            CONTENT_USAGE_SOCIAL
        ],
        CALLBACK_ORDER_CONTENT_ADS: CONTENT_USAGE_TO_OFFER[CONTENT_USAGE_ADS],
        CALLBACK_ORDER_CONTENT_BOTH: CONTENT_USAGE_TO_OFFER[CONTENT_USAGE_BOTH],
    }
    return m.get(data)


@router.callback_query(
    lambda c: (
        c.data
        in (
            CALLBACK_ORDER_CONTENT_SOCIAL,
            CALLBACK_ORDER_CONTENT_ADS,
            CALLBACK_ORDER_CONTENT_BOTH,
        )
    )
)
async def handle_content_usage_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    order_intake_service: Any = None,
) -> None:
    """Store content usage from inline and ask deadlines."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != OrderCreationStates.content_usage.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    content_usage_offer = _content_usage_from_callback(incoming.data or "")
    if content_usage_offer is None:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    locale = user_locale
    _content_label_keys = {
        CALLBACK_ORDER_CONTENT_SOCIAL: "content_social",
        CALLBACK_ORDER_CONTENT_ADS: "content_ads",
        CALLBACK_ORDER_CONTENT_BOTH: "content_both",
    }
    content_texts = await bot_texts_service.get_many(
        ["content_social", "content_ads", "content_both"], locale
    )
    display_label = content_texts.get(
        _content_label_keys.get(incoming.data or "", ""),
        _CONTENT_USAGE_DISPLAY_LABEL.get(incoming.data or ""),
    )
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=display_label
    )
    await state_store.update_data(content_usage=content_usage_offer)
    await _prepare_publication_deadline(
        config, state_store, order_intake_service
    )
    deadlines_texts = await bot_texts_service.get_many(
        ["deadlines_3", "deadlines_7", "deadlines_14"], locale
    )
    msg_deadline = (
        "За какой срок блогер должен сдать ссылку? "
        "Отсчёт со дня передачи контактов."
        if _publication_deadline_enabled(config, await state_store.get_data())
        else await bot_texts_service.get("msg_order_deadline", locale)
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_deadline,
        keyboard=flow_inline_keyboard(rows=deadlines_keyboard(deadlines_texts)),
    )
    await state_store.set_state(OrderCreationStates.deadlines.state)


async def _prepare_publication_deadline(config, state_store, intake):
    data = await state_store.get_data()
    eligible = False
    if intake is not None and _publication_deadline_enabled(
        config, data, check_available=False
    ):
        eligible = await intake.publication_pilot_available(
            UUID(str(data["user_id"]))
        )
    await state_store.update_data(
        publication_pilot_available=eligible, result_days=None
    )


def _publication_deadline_enabled(config, data, *, check_available=True):
    from ugc_bot.domain.publication_results import uses_publication_results

    pilot = getattr(
        getattr(config, "order", None), "publication_results_client_id", None
    )
    return (
        data.get("canonical_intake")
        and (not check_available or data.get("publication_pilot_available"))
        and uses_publication_results(
            str(pilot) if pilot else None,
            data.get("user_id"),
            data.get("order_type"),
        )
    )


def _deadline_values(config, data, days, preview_text):
    if _publication_deadline_enabled(config, data):
        return {"result_days": days, "deadlines": None}
    return {"deadlines": preview_text}


_DEADLINES_SUFFIX_TO_LABEL = {
    "3": DEADLINES_3,
    "7": DEADLINES_7,
    "14": DEADLINES_14,
}


def _deadlines_label_from_callback(data: str) -> str | None:
    """Return display label for a deadlines callback (e.g. '⏱ До 3 дней')."""
    if not data or not data.startswith(CALLBACK_ORDER_DEADLINES_PREFIX):
        return None
    suffix = data[len(CALLBACK_ORDER_DEADLINES_PREFIX) :]
    return _DEADLINES_SUFFIX_TO_LABEL.get(suffix)


def _deadlines_offer_from_callback(data: str) -> str | None:
    """Map deadlines callback_data to offer text."""
    key = _deadlines_label_from_callback(data)
    return DEADLINES_TO_OFFER.get(key) if key else None


@router.callback_query(
    lambda c: c.data and c.data.startswith(CALLBACK_ORDER_DEADLINES_PREFIX)
)
async def handle_deadlines_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store deadlines from inline and ask geography."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    state_store = AiogramStateStore(state)
    current = await state.get_state()
    if current != OrderCreationStates.deadlines.state:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    deadlines_offer = _deadlines_offer_from_callback(incoming.data or "")
    if deadlines_offer is None:
        await messenger_client.answer_callback(callback_id=incoming.callback_id)
        await _remove_inline_keyboard_from_callback(incoming, messenger_client)
        return
    canonical_label = _deadlines_label_from_callback(incoming.data or "")
    locale = user_locale
    _deadlines_key_map = {
        "3": "deadlines_3",
        "7": "deadlines_7",
        "14": "deadlines_14",
    }
    suffix = (incoming.data or "")[len(CALLBACK_ORDER_DEADLINES_PREFIX) :]
    deadlines_texts = await bot_texts_service.get_many(
        ["deadlines_3", "deadlines_7", "deadlines_14"], locale
    )
    label = deadlines_texts.get(
        _deadlines_key_map.get(suffix, ""), canonical_label
    )
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await _remove_inline_keyboard_from_callback(
        incoming, messenger_client, selected_label=label
    )
    await state_store.update_data(
        **_deadline_values(
            config, await state_store.get_data(), int(suffix), deadlines_offer
        )
    )
    msg_geo = await bot_texts_service.get("msg_order_geo", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_geo,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.geography.state)


@router.message(OrderCreationStates.deadlines)
async def handle_deadlines(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Store deadlines and ask geography."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    text = (incoming.text or "").strip()
    locale = user_locale
    if text not in (DEADLINES_3, DEADLINES_7, DEADLINES_14):
        deadlines_texts = await bot_texts_service.get_many(
            ["deadlines_3", "deadlines_7", "deadlines_14"], locale
        )
        msg_choose = await bot_texts_service.get(
            "msg_choose_from_keyboard", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_choose,
            keyboard=flow_inline_keyboard(
                rows=deadlines_keyboard(deadlines_texts)
            ),
        )
        return

    deadlines_offer = DEADLINES_TO_OFFER.get(text, text)
    days = next(
        int(days)
        for days, label in _DEADLINES_SUFFIX_TO_LABEL.items()
        if label == text
    )
    await state_store.update_data(
        **_deadline_values(
            config, await state_store.get_data(), days, deadlines_offer
        )
    )
    msg_geo = await bot_texts_service.get("msg_order_geo", locale)
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_geo,
        keyboard=flow_keyboard_remove(),
    )
    await state_store.set_state(OrderCreationStates.geography.state)


@router.message(OrderCreationStates.geography)
async def handle_geography(
    message: Message,
    state: FSMContext,
    order_service: OrderService,
    profile_service: ProfileService,
    user_role_service: UserRoleService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    contact_pricing_service: ContactPricingService,
    content_moderation_service: ContentModerationService,
    payment_service: PaymentService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    country_repo: CountryRepository | None = None,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
) -> None:
    """Handle geography and create order."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    state_store = AiogramStateStore(state)
    locale = user_locale
    validator_texts = await bot_texts_service.get_many(
        list(VALIDATOR_ERR_KEYS), locale
    )
    geography = (incoming.text or "").strip()
    err = validate_geography(geography, texts=validator_texts)
    if err is not None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=err,
            keyboard=flow_keyboard_remove(),
        )
        return

    data = await state_store.get_data()
    user_id = parse_user_id_from_state(data, key="user_id")
    if user_id is None:
        locale = user_locale
        msg_expired = await bot_texts_service.get(
            "msg_session_expired_orders", locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_expired,
        )
        await state_store.clear()
        return

    if order_intake_service is not None:
        await state_store.update_data(geography=geography)
        await record_activity(
            incoming,
            user_id,
            client_followup_service,
            "brief_changed",
            intent_id=data.get("intake_funnel_id"),
        )
        await ask_platforms(
            incoming, state_store, messenger_client, order_intake_service
        )
        return

    order_type_val = data.get("order_type", OrderType.UGC_ONLY.value)
    try:
        order_type = OrderType(order_type_val)
    except ValueError:
        order_type = OrderType.UGC_ONLY

    offer_text = data["offer_text"]
    cooperation_format = data.get("cooperation_format", COOP_PAYMENT)
    price = data.get("price", 0.0)
    barter_description = data.get("barter_description")
    bloggers_needed = data["bloggers_needed"]
    product_link = data["product_link"]
    product_photo_file_id = data.get("product_photo_file_id")
    content_usage = data.get("content_usage")
    deadlines = data.get("deadlines")

    if cooperation_format == COOP_BARTER:
        price = 0.0

    order = await order_service.create_order(
        advertiser_id=user_id,
        order_type=order_type,
        product_link=product_link,
        offer_text=offer_text,
        barter_description=barter_description,
        price=price,
        bloggers_needed=bloggers_needed,
        content_usage=content_usage,
        deadlines=deadlines,
        geography=geography,
        product_photo_file_id=product_photo_file_id,
    )

    if getattr(order_service, "order_notices", None) is None:
        await notify_admins_about_order_created(
            order=order,
            messenger_client=messenger_client,
            user_role_service=user_role_service,
            content_moderation=content_moderation_service,
            admin_base_url=config.admin.admin_base_url,
            webhook_base_url=config.webhook.webhook_base_url,
            currency_symbol=config.market.currency_symbol,
            country_repo=country_repo,
            advertiser_profile=await profile_service.get_advertiser_profile(
                user_id
            ),
            recipient_ids=config.admin.business_order_telegram_recipients,
        )

    await state_store.clear()
    msg_order_created = await bot_texts_service.get(
        "msg_order_created", user_locale
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=msg_order_created or ORDER_CREATED_MESSAGE,
        parse_mode="Markdown",
    )
    user_obj = await user_role_service.get_user_by_id(user_id)
    user_country = user_obj.country if user_obj else None
    invoice_data = await payment_service.calculate_invoice_data(
        order,
        user_country,
        config,
    )
    if invoice_data is None or invoice_data.total <= 0:
        msg_pricing = await bot_texts_service.get(
            "msg_pricing_not_configured", user_locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_pricing,
            keyboard=payment_help_keyboard(order.order_id, user_locale),
        )
        return
    if not invoice_data.provider_token:
        msg_provider = await bot_texts_service.get(
            "msg_payment_provider_not_configured", user_locale
        )
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=msg_provider,
            keyboard=payment_help_keyboard(order.order_id, user_locale),
        )
        return
    await send_order_invoice(
        incoming_message=incoming,
        messenger_client=messenger_client,
        order_id=order.order_id,
        offer_text=order.offer_text,
        invoice_data=invoice_data,
        bot_texts_service=bot_texts_service,
        user_locale=user_locale,
    )


@router.message(OrderCreationStates.platforms)
async def handle_platforms(
    message: Message,
    state: FSMContext,
    order_intake_service: Any,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await choose_platforms(
        event_adapter.from_message(message),
        AiogramStateStore(state),
        messenger_client,
        order_intake_service,
        accompaniment_buttons=True,
    )


async def _confirm_customer_order(
    incoming,
    state,
    messenger,
    intake,
    followup,
    *,
    selected_count=None,
    expected_key=None,
    consultation_requested=False,
):
    locale = (await state.get_data()).get("locale", "ru")
    result = await complete_intake(
        incoming,
        AiogramStateStore(state),
        messenger,
        intake,
        followup,
        selected_count=selected_count,
        expected_key=expected_key,
        consultation_requested=consultation_requested,
        send_receipt=False,
    )
    if result is None:
        return
    total = format_rubles(result.total_minor)
    accompaniment = result.total_minor - result.selection_base_minor
    manager_line = (
        customer_text(
            locale,
            "customer_confirmation_manager",
            amount=format_rubles(accompaniment),
        )
        if accompaniment
        else ""
    )
    payment_buttons = [
        [
            Button(
                text=customer_text(
                    locale, "customer_confirmation_pay", total=total
                ),
                callback_data=f"{PAY_ORDER_CALLBACK_PREFIX}{result.order_id}",
            )
        ]
    ]
    payment_note = ""
    if result.consultation_minor:
        consultation_amount = format_rubles(result.consultation_minor)
        manager_line += customer_text(
            locale, "customer_consultation_line", amount=consultation_amount
        )
        if not getattr(result, "combined_checkout", False):
            payment_note = "\n\n" + customer_text(
                locale, "customer_consultation_payment_note"
            )
            payment_buttons[0][0] = Button(
                text=customer_text(
                    locale, "customer_consultation_pay_selection", amount=total
                ),
                callback_data=f"{PAY_ORDER_CALLBACK_PREFIX}{result.order_id}",
            )
            if link := intake.consultation_link(result):
                payment_buttons.append(
                    [
                        Button(
                            text=customer_text(
                                locale,
                                "customer_consultation_pay",
                                amount=consultation_amount,
                            ),
                            url=link,
                        )
                    ]
                )
    if getattr(result, "combined_checkout", False):
        link = intake.checkout_link(result)
        payment_buttons = (
            [
                [
                    Button(
                        text=customer_text(
                            locale,
                            "customer_confirmation_pay",
                            total=format_rubles(result.project_total_minor),
                        ),
                        url=link,
                    )
                ]
            ]
            if link
            else []
        )
    await messenger.send_text(
        chat_id=incoming.chat_id,
        text=customer_text(
            locale,
            "customer_confirmation",
            count=len(result.items),
            base=format_rubles(result.selection_base_minor),
            manager_line=manager_line,
            total=format_rubles(result.project_total_minor),
        )
        + payment_note,
        parse_mode="HTML",
        keyboard=flow_inline_keyboard(
            [
                *payment_buttons,
                [cancel_order_button(result.order_id, locale)],
                [payment_help_button(result.order_id, locale)],
            ]
        ),
    )
    # Keep the stored order ID and retry data for the current brief.
    if (
        expected_key is None
        or (await state.get_data()).get("intake_operation_key") == expected_key
    ):
        await state.set_state(None)


@router.message(OrderCreationStates.accompaniment)
async def handle_accompaniment(
    message: Message,
    state: FSMContext,
    order_intake_service: Any,
    client_followup_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Finish briefs whose numeric prompt was sent before the update."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await _confirm_customer_order(
        event_adapter.from_message(message),
        state,
        messenger_client,
        order_intake_service,
        client_followup_service,
    )


@router.callback_query(
    lambda c: (c.data or "").startswith(ACCOMPANIMENT_CALLBACK_PREFIX)
)
async def handle_accompaniment_choice(
    callback: CallbackQuery,
    state: FSMContext,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    choice, _, key = (incoming.data or "")[
        len(ACCOMPANIMENT_CALLBACK_PREFIX) :
    ].partition(":")
    data = await state.get_data()
    if (
        order_intake_service is None
        or choice not in {"yes", "no"}
        or not key
        or key != data.get("intake_operation_key")
        or await state.get_state()
        != OrderCreationStates.accompaniment_choice.state
    ):
        return
    selected_count = data["bloggers_needed"] if choice == "yes" else 0
    consultation_minor = data.get("intake_consultation_minor")
    if consultation_minor:
        total = (
            data["bloggers_needed"] * data["intake_selection_minor"]
            + selected_count * data["intake_accompaniment_minor"]
        )
        locale = data.get("locale", "ru")
        await state.update_data(accompaniment_count=selected_count)
        await state.set_state(OrderCreationStates.consultation_choice.state)
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(
                locale,
                "customer_consultation_offer",
                amount=format_rubles(consultation_minor),
            ),
            keyboard=flow_inline_keyboard(
                [
                    [
                        Button(
                            text=customer_text(
                                locale,
                                "customer_consultation_yes",
                                total=format_rubles(total + consultation_minor),
                            ),
                            callback_data=f"{CONSULTATION_CALLBACK_PREFIX}yes:{key}",
                        )
                    ],
                    [
                        Button(
                            text=customer_text(
                                locale,
                                "customer_consultation_no",
                                total=format_rubles(total),
                            ),
                            callback_data=f"{CONSULTATION_CALLBACK_PREFIX}no:{key}",
                        )
                    ],
                ]
            ),
        )
        return
    await _confirm_customer_order(
        incoming,
        state,
        messenger_client,
        order_intake_service,
        client_followup_service,
        selected_count=selected_count,
        expected_key=key,
    )


@router.callback_query(
    lambda c: (c.data or "").startswith(CONSULTATION_CALLBACK_PREFIX)
)
async def handle_consultation_choice(
    callback: CallbackQuery,
    state: FSMContext,
    order_intake_service: Any = None,
    client_followup_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger, adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = adapter.from_callback(callback)
    await messenger.answer_callback(callback_id=incoming.callback_id)
    choice, _, key = (incoming.data or "")[
        len(CONSULTATION_CALLBACK_PREFIX) :
    ].partition(":")
    data = await state.get_data()
    if (
        order_intake_service is None
        or choice not in {"yes", "no"}
        or not key
        or key != data.get("intake_operation_key")
        or not data.get("intake_consultation_minor")
        or "accompaniment_count" not in data
        or await state.get_state()
        != OrderCreationStates.consultation_choice.state
    ):
        return
    await _confirm_customer_order(
        incoming,
        state,
        messenger,
        order_intake_service,
        client_followup_service,
        selected_count=data["accompaniment_count"],
        expected_key=key,
        consultation_requested=choice == "yes",
    )


@router.callback_query(lambda c: c.data == "customer:help")
async def handle_customer_help_callback(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    order_service: OrderService,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await customer_actions.show_help(
        incoming, messenger_client, user_role_service, order_service
    )


@router.callback_query(
    lambda c: bool(
        c.data
        and c.data.startswith(
            (
                customer_actions.SUPPORT_PREFIX,
                customer_actions.PAYMENT_SUPPORT_PREFIX,
            )
        )
    )
)
async def handle_customer_problem(
    callback: CallbackQuery,
    state: FSMContext,
    user_role_service: UserRoleService,
    order_service: OrderService,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    payment = (incoming.data or "").startswith(
        customer_actions.PAYMENT_SUPPORT_PREFIX
    )
    if payment and incoming.chat_id != incoming.user.external_id:
        return
    await customer_actions.begin_support(
        incoming,
        AiogramStateStore(state),
        messenger_client,
        user_role_service,
        order_service,
        payment=payment,
    )


@router.message(StateFilter(customer_actions.SUPPORT_REASON))
async def handle_customer_problem_reason(
    message: Message,
    state: FSMContext,
    user_role_service: UserRoleService,
    order_support_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    store = AiogramStateStore(state)
    payment_reason = await customer_actions.support_reason(
        incoming, store, messenger_client
    )
    if payment_reason:
        await customer_actions.send_support(
            incoming,
            store,
            messenger_client,
            user_role_service,
            order_support_service,
            payment_reason=payment_reason,
        )


@router.message(StateFilter(customer_actions.SUPPORT_CONTACT))
async def handle_customer_problem_contact(
    message: Message,
    state: FSMContext,
    user_role_service: UserRoleService,
    order_support_service: Any = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    await customer_actions.send_support(
        event_adapter.from_message(message),
        AiogramStateStore(state),
        messenger_client,
        user_role_service,
        order_support_service,
    )


@router.callback_query(lambda c: c.data == "customer:services")
async def handle_customer_services_callback(
    callback: CallbackQuery,
    config: AppConfig,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await customer_actions.show_services(incoming, messenger_client, config)
