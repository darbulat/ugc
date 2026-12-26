"""Telegram consent before registration and resumption of drafts."""

import secrets
from html import escape
from uuid import UUID

from aiogram import BaseMiddleware, F, Router
from aiogram.types import CallbackQuery, Message, Update

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_ADV_AGREE,
    CALLBACK_BLOGGER_AGREE,
    CALLBACK_BLOGGER_RESUME,
    CALLBACK_ORDER_AGREE,
    CALLBACK_PROFILE_AGREE,
)
from ugc_bot.bot.telegram.handlers.utils import resolve_messenger_dependencies
from ugc_bot.domain.enums import MessengerType, UserStatus
from ugc_bot.infrastructure.db.legal_evidence import REGISTRATION_VERSION
from ugc_bot.legal import explicit_for, registration_allowed, registration_links
from ugc_bot.metrics.traffic import signal

PREFIX = "legal_reg:"
CHOICE = "Даю согласие на обработку персональных данных"
PENDING = "pending_registration_consent"
FORM_STATES = (
    "AdvertiserRegistrationStates:",
    "BloggerRegistrationStates:",
    "ManagerForm:",
)
AGREEMENT_ACTIONS = {
    CALLBACK_ADV_AGREE: "finish_advertiser",
    CALLBACK_BLOGGER_AGREE: "finish_blogger",
    CALLBACK_ORDER_AGREE: "finish_order",
    CALLBACK_PROFILE_AGREE: "finish_profile",
}


async def _resume_action(raw_state, callback, state):
    if callback and callback.data == CALLBACK_BLOGGER_RESUME:
        return "resume_blogger"
    if not raw_state.endswith(":agreements"):
        return "resume"
    if callback:
        return AGREEMENT_ACTIONS.get(callback.data or "", "resume")
    saved = await state.get_data()
    if saved.get("flow_type") == "order_creation":
        return "finish_order"
    if "profile_view_role" in saved:
        return "finish_profile"
    return (
        "finish_advertiser"
        if raw_state.startswith(FORM_STATES[0])
        else "finish_blogger"
    )


async def prompt_for_consent(
    chat_id,
    state,
    user,
    config,
    evidence,
    messenger,
    action,
    manager_applications=None,
) -> bool:
    if not explicit_for(config, getattr(user, "country", None)):
        return False
    user_id = getattr(user, "user_id", None)
    if not isinstance(user_id, UUID):
        return False
    if evidence is not None and await registration_allowed(
        evidence, user_id, manager_applications
    ):
        return False
    if evidence is None:
        await messenger.send_text(
            chat_id=chat_id,
            text="Пока не удалось открыть анкету. Попробуйте позже.",
        )
        return True
    button = f"{PREFIX}{REGISTRATION_VERSION}:{secrets.token_urlsafe(8)}"
    await state.update_data(**{PENDING: {"button": button, "action": action}})
    privacy, consent = registration_links(config)
    await messenger.send_text(
        chat_id=chat_id,
        text=(
            "Перед заполнением анкеты доступны документы:\n"
            f'<a href="{escape(privacy, quote=True)}">'
            "Политика конфиденциальности</a>\n"
            f'<a href="{escape(consent, quote=True)}">'
            "Согласие на обработку персональных данных</a>"
        ),
        keyboard=Keyboard(
            KeyboardKind.INLINE,
            [[Button(text=CHOICE, callback_data=button)]],
        ),
        parse_mode="HTML",
    )
    return True


class RegistrationConsentMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not isinstance(event, Update):
            return await handler(event, data)
        state = data.get("state")
        raw_state = data.get("raw_state")
        callback = event.callback_query
        resume_creator = callback and callback.data == CALLBACK_BLOGGER_RESUME
        if not state or not (
            resume_creator or (raw_state and raw_state.startswith(FORM_STATES))
        ):
            return await handler(event, data)
        message = event.message
        if message and (message.text or "").startswith("/"):
            return await handler(event, data)
        if callback and (callback.data or "").startswith(PREFIX):
            return await handler(event, data)
        current = message or getattr(callback, "message", None)
        actor = (
            message.from_user
            if message
            else getattr(callback, "from_user", None)
        )
        config = data["config"]
        if (
            not explicit_for(config, None)
            or not current
            or not actor
            or current.chat.id != actor.id
        ):
            return await handler(event, data)
        user = await data["user_role_service"].get_user(
            str(actor.id), MessengerType.TELEGRAM
        )
        if user is None:
            return await handler(event, data)
        action = await _resume_action(raw_state, callback, state)
        messenger_client, _ = resolve_messenger_dependencies(
            current, data.get("messenger_client"), data.get("event_adapter")
        )
        if not await prompt_for_consent(
            str(current.chat.id),
            state,
            user,
            config,
            data.get("legal_evidence"),
            messenger_client,
            action,
            data.get("manager_applications"),
        ):
            return await handler(event, data)
        if callback:
            await callback.answer()
        return None


async def _continuation(action, state):
    # Older prompts stored only "resume" even at the creator agreement step.
    if action != "resume" or (
        await state.get_state() != "BloggerRegistrationStates:agreements"
    ):
        return action
    saved = await state.get_data()
    if (
        "profile_view_role" in saved
        or saved.get("flow_type") == "order_creation"
    ):
        return action
    return "resume_blogger"


async def _pending_action(callback, state):
    message = callback.message
    if (
        not isinstance(message, Message)
        or message.chat.id != callback.from_user.id
    ):
        await callback.answer()
        return None
    pending = (await state.get_data()).get(PENDING) or {}
    # Keep new buttons distinct from old workers’ nonce-only prompts.
    expected = pending.get("button")
    if not expected and pending.get("nonce"):
        expected = PREFIX + pending["nonce"]
    if not expected or callback.data != expected or not pending.get("action"):
        await callback.answer("Откройте анкету заново.")
        return None
    return await _continuation(pending["action"], state)


async def _consenting_user(
    callback,
    state,
    config,
    user_role_service,
    legal_evidence,
    messenger_client,
    action,
    manager_applications,
):
    user = await user_role_service.get_user(
        str(callback.from_user.id), MessengerType.TELEGRAM
    )
    if (
        user is None
        or user.status != UserStatus.ACTIVE
        or legal_evidence is None
        or not explicit_for(config, user.country)
    ):
        await callback.answer("Анкета сейчас недоступна.")
        return None
    # A pending nonce from an earlier release only authorizes a fresh prompt.
    if not (callback.data or "").startswith(f"{PREFIX}{REGISTRATION_VERSION}:"):
        await callback.answer("Документы обновились. Откройте новую редакцию.")
        await prompt_for_consent(
            str(callback.from_user.id),
            state,
            user,
            config,
            legal_evidence,
            messenger_client,
            action,
            manager_applications,
        )
        return None
    return user


async def grant_registration_consent(
    callback: CallbackQuery,
    state,
    config,
    user_role_service,
    profile_service,
    bot_texts_service,
    advertiser_registration_service,
    blogger_registration_service,
    messenger_client=None,
    event_adapter=None,
    legal_evidence=None,
    manager_applications=None,
    user_locale: str = "ru",
    currency_symbol: str = "₽",
    order_intake_service=None,
    client_followup_service=None,
):
    signal("telegram", "bot", "consent")
    action = await _pending_action(callback, state)
    if action is None or not isinstance(callback.message, Message):
        return
    message = callback.message
    messenger_client, event_adapter = resolve_messenger_dependencies(
        callback, messenger_client, event_adapter
    )
    user = await _consenting_user(
        callback,
        state,
        config,
        user_role_service,
        legal_evidence,
        messenger_client,
        action,
        manager_applications,
    )
    if user is None:
        return
    await legal_evidence.record(
        user.user_id, "registration", REGISTRATION_VERSION, "telegram"
    )
    await state.update_data(**{PENDING: None})
    if action == "resume_blogger":
        from ugc_bot.bot.telegram.handlers.blogger_registration import (
            resume_registration_callback,
        )

        await resume_registration_callback(
            callback,
            state,
            profile_service,
            user_role_service,
            bot_texts_service,
            config,
            user_locale,
            messenger_client,
            event_adapter,
        )
        return
    if action == "advertiser":
        from ugc_bot.bot.telegram.handlers.advertiser_registration import (
            handle_advertiser_start_callback,
        )

        await handle_advertiser_start_callback(
            callback,
            state,
            user_role_service,
            profile_service,
            config,
            bot_texts_service,
            user_locale,
            messenger_client,
            event_adapter,
            legal_evidence,
            manager_applications,
        )
    elif action == "blogger":
        from ugc_bot.bot.telegram.handlers.blogger_registration import (
            start_registration_inline,
        )

        await start_registration_inline(
            callback,
            state,
            user_role_service,
            config,
            bot_texts_service,
            user_locale,
            messenger_client,
            event_adapter,
            legal_evidence,
            manager_applications,
        )
    elif action in {"finish_advertiser", "finish_blogger"}:
        from ugc_bot.bot.telegram.handlers.advertiser_registration import (
            handle_advertiser_agreements_callback,
        )
        from ugc_bot.bot.telegram.handlers.blogger_registration import (
            handle_agreements_callback,
        )

        finish, registration_service = {
            "finish_advertiser": (
                handle_advertiser_agreements_callback,
                advertiser_registration_service,
            ),
            "finish_blogger": (
                handle_agreements_callback,
                blogger_registration_service,
            ),
        }[action]
        await finish(
            callback,
            state,
            config,
            bot_texts_service,
            registration_service,
            user_locale,
            messenger_client,
            event_adapter,
        )
    elif action == "finish_profile":
        from ugc_bot.bot.telegram.handlers.profile import (
            handle_profile_agree_callback,
        )

        await handle_profile_agree_callback(
            callback,
            state,
            profile_service,
            user_role_service,
            blogger_registration_service,
            advertiser_registration_service,
            config,
            bot_texts_service,
            currency_symbol,
            user_locale,
            messenger_client,
            event_adapter,
        )
    elif action == "finish_order":
        from ugc_bot.bot.telegram.handlers.order_creation import (
            handle_order_agree_callback,
        )

        await handle_order_agree_callback(
            callback,
            state,
            config,
            bot_texts_service,
            advertiser_registration_service,
            order_intake_service,
            client_followup_service,
            user_locale,
            messenger_client,
            event_adapter,
        )
    else:
        await callback.answer()
        await message.edit_reply_markup(reply_markup=None)
        if action == "manager":
            from ugc_bot.bot.telegram.handlers.manager_application import (
                show_manager_entry,
            )

            await show_manager_entry(
                message,
                state,
                user,
                config,
                manager_applications,
                messenger_client,
            )
        else:
            await message.answer(
                "Согласие сохранено. Продолжите заполнение анкеты."
            )


def build_legal_consent_router():
    router = Router(name="explicit_registration_consent")
    router.callback_query.register(
        grant_registration_consent, F.data.startswith(PREFIX)
    )
    return router
