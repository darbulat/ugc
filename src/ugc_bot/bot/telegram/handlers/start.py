"""Start and role selection handlers."""

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InaccessibleMessage, Message

from ugc_bot.application.errors import UserNotFoundError
from ugc_bot.application.messenger.dto import (
    IncomingCallback,
    IncomingMessage,
    Keyboard,
)
from ugc_bot.application.messenger.ports import (
    MessengerClient,
    MessengerEventAdapter,
)
from ugc_bot.application.messenger.state import StateStore
from ugc_bot.application.ports import CountryRepository, LanguageRepository
from ugc_bot.application.services.bot_texts_service import BotTextsService
from ugc_bot.application.services.profile_service import ProfileService
from ugc_bot.application.services.referral_service import ReferralService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot.partner_entry import CALLBACK_PARTNER_OPEN
from ugc_bot.bot.telegram.filters import TextEqualsKey
from ugc_bot.bot.telegram.handlers.advertiser_registration import (
    _choose_advertiser_role_impl,
)
from ugc_bot.bot.telegram.handlers.blogger_registration import (
    BloggerRegistrationStates,
    _choose_creator_role_impl,
)
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_CHANGE_COUNTRY_PREFIX,
    CALLBACK_CHANGE_ROLE,
    CALLBACK_COUNTRY_PREFIX,
    CALLBACK_LANG_PREFIX,
    CALLBACK_SUPPORT,
    advertiser_menu_inline_keyboard,
    build_support_telegram_url,
    country_change_inline_keyboard,
    country_inline_keyboard,
    language_inline_keyboard,
    main_menu_inline_keyboard,
    miniapp_open_inline_keyboard,
    role_inline_keyboard,
)
from ugc_bot.bot.telegram.handlers.manager_application import show_manager_entry
from ugc_bot.bot.telegram.handlers.navigation import confirm_exit
from ugc_bot.bot.telegram.handlers.utils import (
    parse_user_id_from_state,
    resolve_messenger_dependencies,
)
from ugc_bot.bot.telegram.navigation import NavigationClient
from ugc_bot.bot.telegram.partner_entry import send_telegram_partner_entry
from ugc_bot.config import AppConfig
from ugc_bot.domain.entities import User
from ugc_bot.domain.enums import UserStatus
from ugc_bot.domain.registration_source import (
    CAMPAIGNS,
    START_DESTINATIONS,
    start_source,
)
from ugc_bot.infrastructure.messenger.telegram.state import AiogramStateStore
from ugc_bot.metrics.traffic import signal

router = Router()


@router.message(Command("partner"))
async def partner_command(
    message: Message,
    config: AppConfig,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    user_role_service: UserRoleService | None = None,
    partner_view_service=None,
    transaction_manager=None,
    bot_texts_service: BotTextsService | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    await send_telegram_partner_entry(
        incoming,
        messenger_client,
        config,
        user_locale,
        user_role_service,
        partner_view_service,
        transaction_manager,
        bot_texts_service,
    )


@router.callback_query(F.data == CALLBACK_PARTNER_OPEN)
async def partner_callback(
    callback: CallbackQuery,
    config: AppConfig,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    user_role_service: UserRoleService | None = None,
    partner_view_service=None,
    transaction_manager=None,
    bot_texts_service: BotTextsService | None = None,
) -> None:
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    await send_telegram_partner_entry(
        incoming,
        messenger_client,
        config,
        user_locale,
        user_role_service,
        partner_view_service,
        transaction_manager,
        bot_texts_service,
    )


@router.message(Command("app"))
async def app_miniapp_command(
    message: Message,
    config: AppConfig,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Send a message with button to open Mini App (registration and orders)."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    subscriptions = (incoming.text or "").split()[1:] == ["subscriptions"]
    if subscriptions and message.chat.type != "private":
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text="Отправьте /app subscriptions в личном чате с ботом.",
        )
        return
    base_url = getattr(config.webhook, "webhook_base_url", None) or ""
    if not base_url:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text="Mini App временно недоступен.",
        )
        return
    keyboard = miniapp_open_inline_keyboard(
        base_url, subscriptions=subscriptions
    )
    if not keyboard.rows:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text="Mini App временно недоступен.",
        )
        return
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=(
            "Откройте настройки подписки."
            if subscriptions
            else "Откройте приложение для регистрации и создания заказов."
        ),
        keyboard=keyboard,
    )


async def _can_resume_creator(
    incoming: IncomingMessage,
    state: FSMContext,
    roles: UserRoleService,
    profiles: ProfileService,
) -> bool:
    """Only resume the current account's unsaved chat form."""
    data = await state.get_data()
    owner = await roles.get_user(
        incoming.user.external_id, incoming.user.messenger_type
    )
    return (
        owner is not None
        and owner.status == UserStatus.ACTIVE
        and parse_user_id_from_state(data) == owner.user_id
        and data.get("user_country") == owner.country
        and await profiles.get_blogger_profile(owner.user_id) is None
    )


@router.message(CommandStart())
async def start_command(
    message: Message,
    state: FSMContext,
    user_role_service: UserRoleService,
    referral_service: ReferralService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    country_repo: CountryRepository | None = None,
    language_repo: LanguageRepository | None = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    creator_invite_service=None,
    offer_dispatch_service=None,
    manager_applications=None,
    profile_service: ProfileService | None = None,
    partner_view_service=None,
    transaction_manager=None,
    raw_state: str | None = None,
) -> None:
    """Open a website destination or the standard /start menu."""
    signal("telegram", "bot", "entry")
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)

    # Detect Telegram UI language for new users (language not yet set).
    # Use language_code directly without filtering by supported_codes so that
    # kk, be, uz etc. are picked up even if not yet seeded in the languages
    # table.
    tg_lang: str | None = None
    if message.from_user and message.from_user.language_code:
        tg_lang = message.from_user.language_code.split("-")[0].lower()

    # Use detected locale for text generation if user has no language set yet
    locale = (
        tg_lang
        if tg_lang and user_locale == config.market.default_locale
        else user_locale
    )

    start_text = (
        (await bot_texts_service.get("start_message", locale)).strip()
        or (config.market.start_text or "").strip()
        or ""
    )
    if not start_text:
        start_text = (
            "UMC — сервис для UGC.\n"
            "Бизнесу — подбор креаторов, креаторам — заказы."
        )
    texts = await bot_texts_service.get_many(
        ["btn_creator", "btn_advertiser", "btn_support", "btn_partner_program"],
        locale,
    )
    country_prompt = (
        await bot_texts_service.get("country_prompt", locale)
    ).strip() or "Выберите вашу страну:"
    countries = await country_repo.list_enabled() if country_repo else []
    payload = (message.text or "").split(maxsplit=1)
    argument = payload[1] if len(payload) == 2 else ""
    invite = argument if argument.startswith("oi_") else None
    destination = argument if argument in START_DESTINATIONS else None
    if argument.startswith(("offer_", "author_")):
        from ugc_bot.bot.offer_links import open_link

        if not message.from_user or message.chat.id != message.from_user.id:
            return
        if not await open_link(
            argument,
            incoming,
            user_role_service,
            offer_dispatch_service,
            messenger_client,
            config.bot.bot_token,
        ):
            return
        destination = "blogger"
    if (invite or destination) and (
        message.from_user is None or message.chat.id != message.from_user.id
    ):
        return
    # Register offer visits first. Keep other destinations on their own path.
    if (
        (not argument or destination == "blogger" or argument in CAMPAIGNS)
        and raw_state in BloggerRegistrationStates
        and raw_state != BloggerRegistrationStates.agreements.state
        and incoming.chat_id == incoming.user.external_id
        and profile_service is not None
        and await _can_resume_creator(
            incoming, state, user_role_service, profile_service
        )
    ):
        await confirm_exit(
            incoming,
            state,
            messenger_client,
            bot_texts_service,
            locale,
            prompt="msg_resume_creator_form",
        )
        return
    role_kb = role_inline_keyboard(
        texts, include_manager=manager_applications is not None
    )
    user = await _start_command(
        incoming=incoming,
        state_store=AiogramStateStore(state),
        messenger_client=messenger_client,
        user_role_service=user_role_service,
        referral_service=referral_service,
        start_text=start_text,
        role_kb=role_kb,
        country_prompt=country_prompt,
        country_kb=country_inline_keyboard(countries),
        tg_language_code=tg_lang,
        destination=destination,
    )
    if user is not None and not await _open_start_destination(
        destination,
        user,
        incoming,
        message,
        state,
        config,
        bot_texts_service,
        locale,
        messenger_client,
        user_role_service,
        profile_service,
        manager_applications,
        partner_view_service,
        transaction_manager,
    ):
        await messenger_client.send_text(
            chat_id=incoming.chat_id, text=start_text, keyboard=role_kb
        )

    if invite and creator_invite_service is not None:
        from ugc_bot.bot.telegram.handlers.creator_invites import show_invite

        await show_invite(
            message, user_role_service, creator_invite_service, invite
        )


@router.callback_query(lambda c: c.data.startswith(CALLBACK_COUNTRY_PREFIX))
async def country_selected(
    callback: CallbackQuery,
    state: FSMContext,
    user_role_service: UserRoleService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    country_repo: CountryRepository | None = None,
    user_locale: str = "ru",
    manager_applications=None,
    profile_service: ProfileService | None = None,
    partner_view_service=None,
    transaction_manager=None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Save the country and resume the pending website destination."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    existing_user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    if existing_user and existing_user.country is not None:
        return
    country_code = (callback.data or "").removeprefix(CALLBACK_COUNTRY_PREFIX)
    if not country_code:
        return
    if country_repo:
        country = await country_repo.get_by_code(country_code)
        if country is None:
            return
    user = await user_role_service.set_country(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
        country_code=country_code,
    )
    if incoming.message_id:
        await messenger_client.edit_reply_markup(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            keyboard=None,
        )
    destination = (await state.get_data()).get("start_destination")
    await state.clear()
    locale = user_locale
    if await _open_start_destination(
        destination,
        user,
        incoming,
        callback.message,
        state,
        config,
        bot_texts_service,
        locale,
        messenger_client,
        user_role_service,
        profile_service,
        manager_applications,
        partner_view_service,
        transaction_manager,
    ):
        return
    start_text = (
        (await bot_texts_service.get("start_message", locale)).strip()
        or (config.market.start_text or "").strip()
        or ""
    )
    if not start_text:
        start_text = (
            "UMC — сервис для UGC.\n"
            "Бизнесу — подбор креаторов, креаторам — заказы."
        )
    texts = await bot_texts_service.get_many(
        ["btn_creator", "btn_advertiser", "btn_support", "btn_partner_program"],
        locale,
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=start_text,
        keyboard=role_inline_keyboard(
            texts, include_manager=manager_applications is not None
        ),
    )


async def _open_start_destination(
    destination: str | None,
    user: User,
    incoming: IncomingMessage | IncomingCallback,
    message: Message | InaccessibleMessage | None,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    locale: str,
    messenger_client: MessengerClient,
    user_role_service: UserRoleService,
    profile_service: ProfileService | None,
    manager_applications,
    partner_view_service,
    transaction_manager,
) -> bool:
    if (
        destination is None
        or user.status != UserStatus.ACTIVE
        or incoming.chat_id != incoming.user.external_id
    ):
        return False
    if destination == "manager":
        if message is None or isinstance(message, InaccessibleMessage):
            return False
        return await show_manager_entry(
            message, state, user, config, manager_applications, messenger_client
        )
    if destination == "partner":
        await send_telegram_partner_entry(
            incoming,
            messenger_client,
            config,
            locale,
            user_role_service,
            partner_view_service,
            transaction_manager,
            bot_texts_service,
        )
        return True
    if profile_service is None or destination not in {"business", "blogger"}:
        return False

    client = NavigationClient(
        messenger_client,
        incoming.chat_id,
        {"btn_main_menu": await bot_texts_service.get("btn_main_menu", locale)},
        "advertiser" if destination == "business" else "blogger",
    )
    role_args = (
        incoming,
        state,
        user_role_service,
        profile_service,
        bot_texts_service,
        client,
        locale,
    )
    miniapp_base_url = config.webhook.webhook_base_url or ""
    if destination == "business":
        await _choose_advertiser_role_impl(
            *role_args, miniapp_base_url=miniapp_base_url
        )
    else:
        await _choose_creator_role_impl(
            *role_args,
            miniapp_base_url=miniapp_base_url,
            support_url=build_support_telegram_url(
                config.market.support_contact or ""
            ),
        )
    return True


@router.callback_query(lambda c: c.data.startswith(CALLBACK_LANG_PREFIX))
async def language_selected(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    country_repo: CountryRepository | None = None,
    language_repo: LanguageRepository | None = None,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    manager_applications=None,
) -> None:
    """Handle language selection — save language, proceed to country or role."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    language_code = (callback.data or "").removeprefix(CALLBACK_LANG_PREFIX)
    if not language_code:
        return
    if language_repo is not None:
        valid_language = await language_repo.get_by_code(language_code)
        if valid_language is None:
            return
    try:
        user = await user_role_service.set_language(
            external_id=incoming.user.external_id,
            messenger_type=incoming.user.messenger_type,
            language_code=language_code,
        )
    except UserNotFoundError:
        return
    new_locale = language_code
    if incoming.message_id:
        await messenger_client.edit_reply_markup(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            keyboard=None,
        )
    if user and user.country is None and country_repo:
        countries = await country_repo.list_enabled()
        country_prompt = (
            await bot_texts_service.get("country_prompt", new_locale)
        ).strip() or "Выберите вашу страну:"
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=country_prompt,
            keyboard=country_inline_keyboard(countries),
        )
        return
    start_text = (
        await bot_texts_service.get("start_message", new_locale)
    ).strip() or "UGC — сервис для UGC."
    texts = await bot_texts_service.get_many(
        ["btn_creator", "btn_advertiser", "btn_support", "btn_partner_program"],
        new_locale,
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=start_text,
        keyboard=role_inline_keyboard(
            texts, include_manager=manager_applications is not None
        ),
    )


@router.message(Command("language"))
async def language_command(
    message: Message,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    language_repo: LanguageRepository | None = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle /language — show language selection keyboard."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    languages = await language_repo.list_enabled() if language_repo else []
    language_prompt = (
        await bot_texts_service.get("language_prompt", user_locale)
    ).strip() or "Выберите язык / Choose language:"
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=language_prompt,
        keyboard=language_inline_keyboard(languages),
    )


@router.message(Command("country"))
async def country_command(
    message: Message,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    country_repo: CountryRepository | None = None,
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle /country — show country selection keyboard."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    countries = await country_repo.list_enabled() if country_repo else []
    country_prompt = (
        await bot_texts_service.get("country_prompt", user_locale)
    ).strip() or "Выберите вашу страну:"
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=country_prompt,
        keyboard=country_change_inline_keyboard(countries),
    )


@router.callback_query(
    lambda c: c.data.startswith(CALLBACK_CHANGE_COUNTRY_PREFIX)
)
async def country_change_selected(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    bot_texts_service: BotTextsService,
    country_repo: CountryRepository | None = None,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle country change from /country command — save country."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    country_code = (callback.data or "").removeprefix(
        CALLBACK_CHANGE_COUNTRY_PREFIX
    )
    if not country_code:
        return
    if country_repo:
        country = await country_repo.get_by_code(country_code)
        if country is None:
            return
    try:
        await user_role_service.set_country(
            external_id=incoming.user.external_id,
            messenger_type=incoming.user.messenger_type,
            country_code=country_code,
        )
    except UserNotFoundError:
        return
    if incoming.message_id:
        await messenger_client.edit_reply_markup(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            keyboard=None,
        )
    country_changed_text = (
        await bot_texts_service.get("country_changed", user_locale)
    ).strip() or "Страна изменена."
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=country_changed_text,
    )


@router.callback_query(lambda c: c.data == CALLBACK_CHANGE_ROLE)
async def change_role_callback(
    callback: CallbackQuery,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    manager_applications=None,
) -> None:
    """Handle Change role inline button — show start screen again."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    locale = user_locale
    start_text = (
        (await bot_texts_service.get("start_message", locale)).strip()
        or (config.market.start_text or "").strip()
        or ""
    )
    if not start_text:
        start_text = (
            "UMC — сервис для UGC.\n"
            "Бизнесу — подбор креаторов, креаторам — заказы."
        )
    texts = await bot_texts_service.get_many(
        ["btn_creator", "btn_advertiser", "btn_support", "btn_partner_program"],
        locale,
    )
    await _change_role_button(
        incoming=incoming,
        state_store=AiogramStateStore(state),
        messenger_client=messenger_client,
        start_text=start_text,
        role_kb=role_inline_keyboard(
            texts, include_manager=manager_applications is not None
        ),
    )


@router.message(Command("role"))
@router.message(TextEqualsKey("btn_change_role"))
async def change_role_button(
    message: Message,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
    manager_applications=None,
) -> None:
    """Handle /role and 'Смена роли' — show start screen again."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    locale = user_locale
    start_text = (
        (await bot_texts_service.get("start_message", locale)).strip()
        or (config.market.start_text or "").strip()
        or ""
    )
    if not start_text:
        start_text = (
            "UMC — сервис для UGC.\n"
            "Бизнесу — подбор креаторов, креаторам — заказы."
        )
    texts = await bot_texts_service.get_many(
        ["btn_creator", "btn_advertiser", "btn_support", "btn_partner_program"],
        locale,
    )
    await _change_role_button(
        incoming=incoming,
        state_store=AiogramStateStore(state),
        messenger_client=messenger_client,
        start_text=start_text,
        role_kb=role_inline_keyboard(
            texts, include_manager=manager_applications is not None
        ),
    )


@router.callback_query(lambda c: c.data == CALLBACK_SUPPORT)
async def support_callback(
    callback: CallbackQuery,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle Support inline button — clear FSM, send support text."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    incoming = event_adapter.from_callback(callback)
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    locale = user_locale
    support_text = (
        await bot_texts_service.get("support_response", locale)
    ).strip()
    if not support_text:
        support_text = (config.market.support_response_text or "").strip()
    if not support_text and (config.market.support_contact or "").strip():
        support_text = (
            f"Служба поддержки: {config.market.support_contact.strip()}\n"
            "Обращайтесь по любым вопросам!"
        )
    if not support_text:
        support_text = (
            "Служба поддержки: @usemycontent\nОбращайтесь по любым вопросам!"
        )
    menu_texts = await bot_texts_service.get_many(
        [
            "btn_support",
            "btn_change_role",
            "btn_create_order",
            "btn_my_orders",
            "btn_rate_creators",
            "btn_my_profile",
            "btn_edit_profile",
            "btn_partner_program",
        ],
        locale,
    )
    support_url = build_support_telegram_url(
        config.market.support_contact or ""
    )
    await _support_button(
        incoming=incoming,
        user_role_service=user_role_service,
        profile_service=profile_service,
        state_store=AiogramStateStore(state),
        messenger_client=messenger_client,
        support_text=support_text,
        menu_texts=menu_texts,
        support_url=support_url,
    )


@router.message(Command("support"))
@router.message(TextEqualsKey("btn_support"))
async def support_button(
    message: Message,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    state: FSMContext,
    config: AppConfig,
    bot_texts_service: BotTextsService,
    user_locale: str = "ru",
    messenger_client: MessengerClient | None = None,
    event_adapter: MessengerEventAdapter | None = None,
) -> None:
    """Handle Support: clear FSM, send support text."""
    messenger_client, event_adapter = resolve_messenger_dependencies(
        message, messenger_client, event_adapter
    )
    incoming = event_adapter.from_message(message)
    locale = user_locale
    support_text = (
        await bot_texts_service.get("support_response", locale)
    ).strip()
    if not support_text:
        support_text = (config.market.support_response_text or "").strip()
    if not support_text and (config.market.support_contact or "").strip():
        support_text = (
            f"Служба поддержки: {config.market.support_contact.strip()}\n"
            "Обращайтесь по любым вопросам!"
        )
    if not support_text:
        support_text = (
            "Служба поддержки: @usemycontent\nОбращайтесь по любым вопросам!"
        )
    menu_texts = await bot_texts_service.get_many(
        [
            "btn_support",
            "btn_change_role",
            "btn_create_order",
            "btn_my_orders",
            "btn_rate_creators",
            "btn_my_profile",
            "btn_edit_profile",
            "btn_partner_program",
        ],
        locale,
    )
    support_url = build_support_telegram_url(
        config.market.support_contact or ""
    )
    await _support_button(
        incoming=incoming,
        user_role_service=user_role_service,
        profile_service=profile_service,
        state_store=AiogramStateStore(state),
        messenger_client=messenger_client,
        support_text=support_text,
        menu_texts=menu_texts,
        support_url=support_url,
    )


async def _start_command(
    *,
    incoming: IncomingMessage,
    state_store: StateStore,
    messenger_client: MessengerClient,
    user_role_service: UserRoleService,
    referral_service: ReferralService,
    start_text: str,
    role_kb: Keyboard,
    country_prompt: str = "Выберите вашу страну:",
    country_kb: Keyboard | None = None,
    tg_language_code: str | None = None,
    max_chat_id: str | None = None,
    destination: str | None = None,
) -> User | None:
    """Prepare the account and return it when a website destination can open."""
    if not incoming.user.external_id:
        return None
    await state_store.clear()
    user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    username = user.username if user else ""

    referral_code = referral_service.parse_referral_code(incoming.text)
    user = await user_role_service.set_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
        username=username,
        role_chosen=False,
        telegram_username=incoming.user.username,
        max_chat_id=max_chat_id,
        registration_source=start_source(
            incoming.text, referral=bool(referral_code)
        ),
    )
    # Restore user who previously blocked and re-opened the bot
    if user.status == UserStatus.BOT_BLOCKED:
        user = await user_role_service.update_status(
            user.user_id, UserStatus.ACTIVE
        )
    if referral_code:
        await referral_service.save_pending_referral(
            user.user_id, referral_code
        )
    # Auto-set language from Telegram for new users who haven't chosen one yet.
    # Language can only be changed explicitly via the /language command.
    if user.language is None and tg_language_code:
        user = await user_role_service.set_language(
            external_id=incoming.user.external_id,
            messenger_type=incoming.user.messenger_type,
            language_code=tg_language_code,
        )
    if user.country is None and country_kb is not None and country_kb.rows:
        if destination is not None:
            await state_store.update_data(start_destination=destination)
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=country_prompt,
            keyboard=country_kb,
        )
        return None
    if destination is not None:
        return user
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=start_text,
        keyboard=role_kb,
    )

    return None


async def _change_role_button(
    *,
    incoming: IncomingMessage | IncomingCallback,
    state_store: StateStore,
    messenger_client: MessengerClient,
    start_text: str,
    role_kb: Keyboard,
) -> None:
    """Handle /role and change-role button — show start screen again."""
    await state_store.clear()
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=start_text,
        keyboard=role_kb,
    )


async def _support_button(
    *,
    incoming: IncomingMessage | IncomingCallback,
    user_role_service: UserRoleService,
    profile_service: ProfileService,
    state_store: StateStore,
    messenger_client: MessengerClient,
    support_text: str,
    menu_texts: dict[str, str],
    support_url: str | None = None,
) -> None:
    """Handle Support: clear FSM, send support text."""
    if not incoming.user.external_id:
        return
    await state_store.clear()

    user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    username = user.username if user else ""

    await user_role_service.set_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
        username=username,
        role_chosen=True,
        telegram_username=incoming.user.username,
    )

    advertiser = (
        await profile_service.get_advertiser_profile(user.user_id)
        if user
        else None
    )
    reply_markup = (
        advertiser_menu_inline_keyboard(menu_texts)
        if advertiser is not None
        else main_menu_inline_keyboard(menu_texts, support_url=support_url)
    )
    await messenger_client.send_text(
        chat_id=incoming.chat_id,
        text=support_text,
        keyboard=reply_markup,
    )
