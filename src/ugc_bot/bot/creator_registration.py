"""Registration steps shared by the Telegram and MAX bots."""

import math
import re
from secrets import token_hex

from ugc_bot.application.messenger.dto import (
    Button,
    IncomingCallback,
    IncomingMessage,
)
from ugc_bot.application.messenger.ports import MessengerClient
from ugc_bot.application.messenger.state import StateStore
from ugc_bot.application.services.blogger_registration_service import (
    creator_price_options,
)
from ugc_bot.application.services.bot_texts_service import BotTextsService
from ugc_bot.application.services.profile_service import ProfileService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_BLOGGER_AGREE,
    CALLBACK_BLOGGER_BARTER_N,
    CALLBACK_BLOGGER_BARTER_Y,
    blogger_after_registration_inline_keyboard,
    confirm_agreement_inline_keyboard,
    flow_inline_keyboard,
    flow_keyboard_remove,
)
from ugc_bot.bot.telegram.handlers.utils import format_agreements_message
from ugc_bot.bot.telegram.validators import (
    VALIDATOR_ERR_KEYS,
    validate_audience_geo,
    validate_price,
)
from ugc_bot.config import AppConfig
from ugc_bot.domain.enums import MessengerType, UserStatus

GEO_PICK = "blogger:geo:"
PRICE_PICK = "blogger:price:"


async def ask_audience_geo(
    chat_id: str,
    state: StateStore,
    client: MessengerClient,
    texts: BotTextsService,
    locale: str,
    next_state: str | None,
) -> None:
    city = (await state.get_data()).get("city")
    key = GEO_PICK + token_hex(8)
    await state.update_data(creator_choice=key)
    keyboard = flow_keyboard_remove()
    if city:
        label = city[:1].upper() + city[1:]
        keyboard = flow_inline_keyboard([[Button(label, callback_data=key)]])
    await client.send_text(
        chat_id=chat_id,
        text=await texts.get("msg_step_ask_audience_geo", locale),
        keyboard=keyboard,
    )
    await state.set_state(next_state)


async def _answer(
    incoming: IncomingMessage | IncomingCallback,
    state: StateStore,
    client: MessengerClient,
    options: list[int] | None = None,
) -> str | None:
    """Accept only buttons from this question and within current limits."""
    if not isinstance(incoming, IncomingCallback):
        return (incoming.text or "").strip()
    await client.answer_callback(callback_id=incoming.callback_id)
    data = await state.get_data()
    key = data.get("creator_choice")
    if not key:
        return None
    if options is None:
        if not key.startswith(GEO_PICK) or incoming.data != key:
            return None
        value: str | None = data.get("city")
    else:
        if not key.startswith(PRICE_PICK):
            return None
        value = next(
            (str(n) for n in options if incoming.data == f"{key}:{n}"), None
        )
    if not value:
        return None
    # MAX removes callback buttons in the router.
    if (
        incoming.message_id
        and incoming.user.messenger_type == MessengerType.TELEGRAM
    ):
        await client.edit_reply_markup(
            chat_id=incoming.chat_id,
            message_id=incoming.message_id,
            keyboard=None,
        )
    return value


async def save_audience_geo(
    incoming: IncomingMessage | IncomingCallback,
    state: StateStore,
    client: MessengerClient,
    texts: BotTextsService,
    locale: str,
    currency: str,
    limit: float,
    next_state: str | None,
) -> None:
    geo = await _answer(incoming, state, client)
    if geo is None:
        return
    errors = await texts.get_many(list(VALIDATOR_ERR_KEYS), locale)
    cities = [c.strip() for c in geo.split(",") if c.strip()]
    error = validate_audience_geo(geo if cities else "", texts=errors)
    if not error and len(cities) > 3:
        error = await texts.get("err_geo_max_cities", locale)
    if error is not None:
        await client.send_text(chat_id=incoming.chat_id, text=error)
        return
    key = PRICE_PICK + token_hex(8)
    buttons = [
        Button(f"{n} {currency}".strip(), callback_data=f"{key}:{n}")
        for n in creator_price_options(limit)
    ]
    await state.update_data(audience_geo=geo, creator_choice=key)
    prompt = await texts.get("msg_step_ask_price", locale)
    await client.send_text(
        chat_id=incoming.chat_id,
        text=prompt.format(currency=currency),
        keyboard=flow_inline_keyboard([buttons])
        if buttons
        else flow_keyboard_remove(),
    )
    await state.set_state(next_state)


async def save_video_price(
    incoming: IncomingMessage | IncomingCallback,
    state: StateStore,
    client: MessengerClient,
    texts: BotTextsService,
    locale: str,
    currency: str,
    limit: float,
    next_state: str | None,
) -> None:
    raw = await _answer(incoming, state, client, creator_price_options(limit))
    if raw is None:
        return
    raw = raw.replace(",", ".")
    if re.fullmatch(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:\.\d+)?", raw):
        raw = "".join(raw.split())
    try:
        price = float(raw)
    except ValueError:
        price = math.nan
    error: str | None
    if not math.isfinite(price):
        error = await texts.get("err_price_number", locale)
    else:
        errors = await texts.get_many(list(VALIDATOR_ERR_KEYS), locale)
        error = validate_price(price, limit, currency, texts=errors)
    if error is not None:
        await client.send_text(chat_id=incoming.chat_id, text=error)
        return
    choices = await texts.get_many(["btn_barter_yes", "btn_barter_no"], locale)
    await state.update_data(price=price, creator_choice=None)
    await client.send_text(
        chat_id=incoming.chat_id,
        text=await texts.get("msg_step_ask_barter", locale),
        keyboard=flow_inline_keyboard(
            [
                [
                    Button(
                        choices["btn_barter_yes"],
                        callback_data=CALLBACK_BLOGGER_BARTER_Y,
                    )
                ],
                [
                    Button(
                        choices["btn_barter_no"],
                        callback_data=CALLBACK_BLOGGER_BARTER_N,
                    )
                ],
            ]
        ),
    )
    await state.set_state(next_state)


async def show_creator_agreements(
    *,
    chat_id: str,
    messenger_client: MessengerClient,
    bot_texts_service: BotTextsService,
    config: AppConfig,
    locale: str,
    country_code: str | None,
) -> None:
    texts = await bot_texts_service.get_many(
        [
            "btn_confirm_agreement",
            "msg_agreements_intro_creator",
            "msg_agreements_intro_default",
            "msg_label_offer",
            "msg_label_privacy",
            "msg_label_consent",
            "msg_confirm_docs_fallback",
        ],
        locale,
    )
    await messenger_client.send_text(
        chat_id=chat_id,
        text=format_agreements_message(
            config,
            intro=texts.get("msg_agreements_intro_creator", ""),
            texts=texts,
            country_code=country_code,
        ),
        parse_mode="HTML",
        keyboard=confirm_agreement_inline_keyboard(
            CALLBACK_BLOGGER_AGREE, texts
        ),
    )


async def resume_creator_registration(
    incoming: IncomingCallback,
    state_store: StateStore,
    messenger_client: MessengerClient,
    profile_service: ProfileService,
    user_role_service: UserRoleService,
    bot_texts_service: BotTextsService,
    config: AppConfig,
    locale: str,
    agreement_state: str,
) -> None:
    await messenger_client.answer_callback(callback_id=incoming.callback_id)
    user = await user_role_service.get_user(
        external_id=incoming.user.external_id,
        messenger_type=incoming.user.messenger_type,
    )
    if user is None or user.status != UserStatus.ACTIVE:
        return
    profile = await profile_service.get_blogger_profile(user.user_id)
    if profile is None:
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=await bot_texts_service.get(
                "msg_profile_empty_creator", locale
            ),
        )
        return
    if profile.agreement_confirmed_at is not None:
        if profile.confirmed:
            await messenger_client.send_text(
                chat_id=incoming.chat_id,
                text=await bot_texts_service.get(
                    "msg_instagram_already_confirmed", locale
                ),
            )
            return
        await messenger_client.send_text(
            chat_id=incoming.chat_id,
            text=await bot_texts_service.get("msg_profile_created", locale),
            keyboard=blogger_after_registration_inline_keyboard(
                await bot_texts_service.get_many(
                    ["btn_confirm_instagram", "btn_my_profile"], locale
                )
            ),
        )
        return

    await state_store.clear()
    await state_store.update_data(user_id=str(user.user_id))
    await state_store.set_state(agreement_state)
    await show_creator_agreements(
        chat_id=incoming.chat_id,
        messenger_client=messenger_client,
        bot_texts_service=bot_texts_service,
        config=config,
        locale=locale,
        country_code=user.country,
    )
