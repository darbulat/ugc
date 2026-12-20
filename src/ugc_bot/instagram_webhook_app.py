"""FastAPI application for Instagram webhook endpoint."""

import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from functools import partial
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ugc_bot.application.legacy_link_ports import validated_max_chat_id
from ugc_bot.application.messenger.dto import Button
from ugc_bot.application.services.instagram_verification_service import (
    InstagramVerificationService,
    VerificationApiUnavailable,
    VerificationLinkConflict,
    VerificationLinkSuccess,
    VerificationLinkUnavailable,
    VerificationMismatch,
    VerificationSuccess,
    VerificationUnavailable,
)
from ugc_bot.bot.max.miniapp import max_bot_name
from ugc_bot.config import AppConfig, load_config
from ugc_bot.container import Container
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.db.repositories.manager_applications import (
    ManagerApplications,
)
from ugc_bot.infrastructure.messenger.max.client import MaxAPIError
from ugc_bot.logging_setup import configure_logging
from ugc_bot.manager_application_delivery import ManagerApplicationDelivery
from ugc_bot.metrics.traffic import initialize, observe_http, signal
from ugc_bot.readiness import readiness_response
from ugc_bot.startup_logging import log_startup_info

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _create_messenger(config: AppConfig):
    """Create a TelegramMessengerClient and close its session on exit."""
    from aiogram import Bot

    from ugc_bot.infrastructure.messenger.telegram.client import (
        TelegramMessengerClient,
    )

    bot = Bot(token=config.bot.bot_token)
    try:
        yield TelegramMessengerClient(bot)
    finally:
        await bot.session.close()


@asynccontextmanager
async def _create_max_messenger(config: AppConfig):
    """Create a MaxMessengerClient and close its session on exit."""
    import aiohttp

    from ugc_bot.infrastructure.messenger.max.client import (
        MaxMessengerClient,
    )

    if config.max_bot is None:
        raise ValueError(
            "MAX_BOT_TOKEN is required for Max messenger notifications."
        )
    session = aiohttp.ClientSession()
    try:
        yield MaxMessengerClient(token=config.max_bot.token, session=session)
    finally:
        await session.close()


def _get_chat_id_and_messenger_factory(user, config: AppConfig):
    """Return (chat_id, messenger_context_manager) for the user."""
    from ugc_bot.domain.enums import MessengerType

    if user.messenger_type == MessengerType.MAX and user.max_chat_id:
        if not config.max_bot:
            return None, None
        return user.max_chat_id, _create_max_messenger(config)
    if user.telegram_id:
        return user.telegram_id, _create_messenger(config)
    return None, None


def _resolve_locale(user, config: AppConfig) -> str:
    """Resolve user locale with fallback to config default."""
    from ugc_bot.bot.texts.defaults import DEFAULT_TEXTS

    default_locale = config.market.default_locale or "ru"
    locale = (user.language if user.language else None) or default_locale
    return locale if locale in DEFAULT_TEXTS else default_locale


def _get_locale_texts(locale: str) -> dict:
    """Get texts dict for locale with ru fallback."""
    from ugc_bot.bot.texts.defaults import DEFAULT_TEXTS

    return DEFAULT_TEXTS.get(locale) or DEFAULT_TEXTS["ru"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan event handler for FastAPI application.

    Logs version and sanitized config on server startup. Builds and stores
    Container once for reuse across requests (avoids per-request DB engine).
    """
    config = load_config()
    app.state.config = config
    app.state.container = Container(config)
    log_startup_info(
        logger=logger, service_name="instagram-webhook", config=config
    )
    yield
    await app.state.container.dispose()


initialize("instagram")
app = FastAPI(title="Instagram Webhook", lifespan=lifespan)


@app.middleware("http")
async def _http_metrics_middleware(request: Request, call_next):
    return await observe_http(request, call_next, "instagram")


@app.exception_handler(Exception)
async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Log unhandled exceptions and return 500 (or 200 for webhooks)."""
    logger.exception(
        "Unhandled exception",
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"service": "instagram-webhook", "path": request.url.path},
    )
    if request.url.path.startswith("/webhook/"):
        return JSONResponse(
            content={"status": "error", "message": "Internal error"},
            status_code=200,
        )
    return JSONResponse(
        content={"detail": "Internal server error"},
        status_code=500,
    )


def _verify_signature(payload: bytes, signature: str, app_secret: str) -> bool:
    """Verify webhook signature using SHA256."""
    if not signature.startswith("sha256="):
        return False
    expected_signature = signature[7:]  # Remove "sha256=" prefix
    computed = hmac.new(
        app_secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(computed, expected_signature)


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
async def health() -> dict[str, str]:
    """Lightweight health check for webhook app."""

    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    container = getattr(request.app.state, "container", None)
    return await readiness_response(
        container.session_factory if container is not None else None
    )


def _get_config(request: Request) -> AppConfig:
    """Get config from app state (set in lifespan) or load fresh."""
    return getattr(request.app.state, "config", None) or load_config()


@app.get("/webhook/instagram")
async def verify_webhook(request: Request) -> Response:
    """Handle webhook verification request from Meta."""
    config = _get_config(request)

    # FastAPI: query params with dots; use request.query_params
    hub_mode = request.query_params.get("hub.mode")
    hub_challenge = request.query_params.get("hub.challenge")
    hub_verify_token = request.query_params.get("hub.verify_token")

    if hub_mode != "subscribe":
        logger.warning("Invalid hub.mode in verification request")
        raise HTTPException(status_code=400, detail="Invalid mode")

    expected_token = config.instagram.instagram_webhook_verify_token or ""
    received_token = hub_verify_token or ""
    if not hmac.compare_digest(received_token, expected_token):
        logger.warning("Invalid verify token in verification request")
        raise HTTPException(status_code=403, detail="Invalid verify token")

    if not hub_challenge:
        logger.warning("Missing hub.challenge in verification request")
        raise HTTPException(status_code=400, detail="Missing challenge")

    logger.info("Webhook verification successful")
    return PlainTextResponse(content=hub_challenge)


@app.post("/webhook/instagram")
async def handle_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
) -> dict[str, str]:
    """Handle webhook event notifications from Instagram."""
    config = _get_config(request)

    # Read raw payload for signature verification
    payload_bytes = await request.body()

    # Verify signature if app secret is configured
    if config.instagram.instagram_app_secret:
        if not x_hub_signature_256:
            logger.warning("Missing X-Hub-Signature-256 header")
            raise HTTPException(
                status_code=400, detail="Missing signature header"
            )

        if not _verify_signature(
            payload_bytes,
            x_hub_signature_256,
            config.instagram.instagram_app_secret,
        ):
            logger.warning("Invalid webhook signature")
            raise HTTPException(status_code=403, detail="Invalid signature")

    # Parse JSON payload
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except json.JSONDecodeError as exc:
        logger.warning("Invalid JSON payload", exc_info=exc)
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc

    obj = payload.get("object")
    entries = payload.get("entry", [])
    logger.info(
        "Received Instagram webhook",
        extra={"object": obj, "entry_count": len(entries)},
    )

    # Process webhook events (reuse container from lifespan)
    container = getattr(request.app.state, "container", None)
    if container is None:
        container = Container(config)
    verification_service = container.build_instagram_verification_service()
    manager_verifier = None
    # Some deployments retain the Meta secret under its old variable name.
    # Manager verification still requires a signed event in that case.
    manager_secret = config.instagram.instagram_app_secret or (
        config.instagram.instagram_legacy_app_secret.get_secret_value()
    )
    manager_signature_verified = bool(
        manager_secret
        and x_hub_signature_256
        and _verify_signature(
            payload_bytes, x_hub_signature_256, manager_secret
        )
    )
    transactions = container.transaction_manager
    if (
        config.db.database_url.startswith("postgresql")
        and transactions is not None
    ):
        manager_verifier = ManagerApplications(
            transactions,
            container.build_instagram_api_client(),
            deliver_verification_notices=partial(
                ManagerApplicationDelivery(config).deliver_verification_notices,
                transactions,
            ),
        )
    try:
        await _process_webhook_events(
            payload,
            verification_service,
            config,
            manager_verifier,
            manager_signature_verified=manager_signature_verified,
        )
    except Exception as exc:
        signal("instagram", "webhook", "dispatch", "error")
        logger.exception("Error processing webhook events", exc_info=exc)
        # Return 200 with generic message to prevent Meta retries
        return {"status": "error", "message": "Internal error"}

    return {"status": "ok"}


async def _invitation_resume_button(
    user, chat_id, verification_service, config
):
    if (
        not user.telegram_id
        or str(user.telegram_id) != str(chat_id)
        or (user.messenger_type == MessengerType.MAX and user.max_chat_id)
        or not config.db.database_url.startswith("postgresql")
    ):
        return None
    from datetime import datetime, timezone

    from ugc_bot.infrastructure.db.repositories.invite_handoff import (
        recent_invitation,
    )

    try:
        invite = await recent_invitation(
            verification_service.transaction_manager,
            user.user_id,
            datetime.now(timezone.utc),
        )
    except Exception:
        logger.warning("Could not load the creator's pending invitation")
        return None
    bot = config.bot.bot_username.strip().lstrip("@")
    if not invite or not bot:
        return None
    return Button(
        "Вернуться к приглашению",
        url=f"https://t.me/{bot}?start=oi_{invite.hex}",
    )


def _max_app_not_found(exc: MaxAPIError) -> bool:
    if exc.status != 404:
        return False
    try:
        error = json.loads(exc.body)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(error, dict)
        and error.get("code") == "not.found"
        and "miniapp" in str(error.get("message", "")).lower()
    )


async def _notify_user_verification_success(
    user_id: UUID,
    verification_service: InstagramVerificationService,
    config: AppConfig,
    *,
    registration_completed: bool = False,
) -> None:
    """Send notification to user about successful verification."""
    try:
        from ugc_bot.bot.telegram.handlers.keyboards import (
            CALLBACK_SUPPORT,
            blogger_menu_inline_keyboard,
        )

        (
            user,
            blogger_profile,
        ) = await verification_service.get_notification_recipient(user_id)
        if user is None:
            logger.warning(
                "User not found for verification notification",
                extra={"user_id": user_id},
            )
            return

        chat_id, messenger_cm = _get_chat_id_and_messenger_factory(user, config)
        if not chat_id or messenger_cm is None:
            logger.warning(
                "User has no chat_id for notification",
                extra={"user_id": user_id},
            )
            return

        confirmed = blogger_profile.confirmed if blogger_profile else False
        locale = _resolve_locale(user, config)
        locale_texts = _get_locale_texts(locale)
        keys = [
            "btn_confirm_instagram",
            "btn_my_profile",
            "msg_instagram_confirmed",
        ]
        texts = {k: locale_texts.get(k, "") for k in keys}
        message = locale_texts.get(
            "msg_instagram_confirmed",
            "Instagram подтверждён ✅. Бренды могут отправлять предложения.",
        )
        keyboard = blogger_menu_inline_keyboard(
            texts, confirmed=confirmed, verification_started=False
        )
        max_app_added = False
        if registration_completed:
            message = locale_texts["msg_creator_registration_complete"]
            max_route = user.messenger_type == MessengerType.MAX and bool(
                user.max_chat_id
            )
            if max_route:
                # MAX opens the bot by name, with a separate screen payload.
                target = max_bot_name(config)
            else:
                base = config.webhook.webhook_base_url.rstrip("/")
                target = f"{base}/miniapp/app.html?view=socials" if base else ""
            if target:
                max_app_added = max_route
                keyboard.rows.insert(
                    0,
                    [
                        Button(
                            text=locale_texts["btn_creator_add_socials"],
                            web_app_url=target,
                            max_app_payload="socials" if max_route else None,
                        )
                    ],
                )
            keyboard.rows.append(
                [
                    Button(
                        text=locale_texts["btn_support"],
                        callback_data=CALLBACK_SUPPORT,
                    )
                ]
            )
        resume = await _invitation_resume_button(
            user, chat_id, verification_service, config
        )
        if resume is not None:
            keyboard.rows.insert(0, [resume])
        async with messenger_cm as messenger_client:
            try:
                await messenger_client.send_text(
                    chat_id=chat_id, text=message, keyboard=keyboard
                )
            except MaxAPIError as exc:
                # Never resend on timeout, missing chat or uncertain delivery.
                if not max_app_added or not _max_app_not_found(exc):
                    raise
                logger.warning("MAX rejected the registration Mini App button")
                await messenger_client.send_text(chat_id=chat_id, text=message)
    except Exception:
        logger.warning(
            "Error sending verification notification to user",
            extra={"user_id": user_id},
        )


async def _notify_user_verification_mismatch(
    user_id: UUID,
    verification_service: InstagramVerificationService,
    config: AppConfig,
) -> None:
    """Notify user that profile Instagram does not match sender account."""
    try:
        from ugc_bot.bot.telegram.handlers.keyboards import (
            blogger_profile_view_inline_keyboard,
        )

        (
            user,
            _blogger_profile,
        ) = await verification_service.get_notification_recipient(user_id)
        if user is None:
            logger.warning(
                "User not found for mismatch notification",
                extra={"user_id": user_id},
            )
            return

        chat_id, messenger_cm = _get_chat_id_and_messenger_factory(user, config)
        if not chat_id or messenger_cm is None:
            logger.warning(
                "User has no chat_id for notification",
                extra={"user_id": user_id},
            )
            return

        locale = _resolve_locale(user, config)
        locale_texts = _get_locale_texts(locale)
        keys = [
            "btn_edit_profile",
            "btn_confirm_instagram",
            "btn_my_profile",
            "msg_instagram_mismatch",
        ]
        texts = {k: locale_texts.get(k, "") for k in keys}
        async with messenger_cm as messenger_client:
            default_mismatch = (
                "Указанный в профиле Instagram не совпадает с аккаунтом, "
                "с которого вы отправили код. Откройте «Мой профиль», "
                "отредактируйте профиль блогера и укажите корректный Instagram."
            )
            msg_mismatch = locale_texts.get(
                "msg_instagram_mismatch", default_mismatch
            )
            await messenger_client.send_text(
                chat_id=chat_id,
                text=msg_mismatch,
                keyboard=blogger_profile_view_inline_keyboard(
                    texts, confirmed=False
                ),
            )
    except Exception:
        logger.warning(
            "Error sending verification mismatch notification to user",
            extra={"user_id": user_id},
        )


async def _notify_user_verification_api_unavailable(
    user_id: UUID,
    verification_service: InstagramVerificationService,
    config: AppConfig,
) -> None:
    """Notify user that verification failed due to Instagram API error."""
    try:
        (
            user,
            _blogger_profile,
        ) = await verification_service.get_notification_recipient(user_id)
        if user is None:
            return

        chat_id, messenger_cm = _get_chat_id_and_messenger_factory(user, config)
        if not chat_id or messenger_cm is None:
            return

        locale = _resolve_locale(user, config)
        locale_texts = _get_locale_texts(locale)
        msg = locale_texts.get(
            "msg_instagram_verification_api_unavailable",
            "Не удалось проверить ваш Instagram-аккаунт. "
            "Попробуйте пройти верификацию позже или напишите "
            "в чат поддержки.",
        )
        async with messenger_cm as messenger_client:
            await messenger_client.send_text(
                chat_id=chat_id,
                text=msg,
            )
    except Exception:
        logger.warning(
            "Error sending verification API unavailable notification",
            extra={"user_id": user_id},
        )


async def _notify_max_user_mismatch(
    result: VerificationMismatch,
    config: AppConfig,
) -> None:
    """Send mismatch notification to the Max user who initiated linking."""
    try:
        if not config.max_bot or not result.link_max_chat_id:
            return
        locale = config.market.default_locale or "ru"
        locale_texts = _get_locale_texts(locale)
        default_msg = (
            "Instagram не подтверждён.\n"
            "Ожидаемый аккаунт: {expected}\n"
            "Код отправлен с: {actual}\n"
            "Отправьте код с правильного аккаунта "
            "или введите другой Instagram URL."
        )
        template = locale_texts.get("msg_instagram_mismatch_max", default_msg)
        msg = template.format(
            expected=result.profile_username or "?",
            actual=result.api_username or "?",
        )

        from ugc_bot.application.messenger.dto import (
            Button,
            Keyboard,
            KeyboardKind,
        )
        from ugc_bot.bot.telegram.handlers.keyboards import (
            CALLBACK_BLOGGER_RETRY_INSTAGRAM,
        )

        retry_label = locale_texts.get(
            "btn_retry_instagram",
            "Указать другой инстаграм",
        )
        keyboard = Keyboard(
            kind=KeyboardKind.INLINE,
            rows=[
                [
                    Button(
                        text=retry_label,
                        callback_data=CALLBACK_BLOGGER_RETRY_INSTAGRAM,
                    )
                ]
            ],
        )
        async with _create_max_messenger(config) as messenger_client:
            await messenger_client.send_text(
                chat_id=result.link_max_chat_id,
                text=msg,
                keyboard=keyboard,
            )
    except Exception:
        logger.warning(
            "Error sending mismatch notification to Max user",
            extra={"chat_id": result.link_max_chat_id},
        )


async def _notify_user_account_linked(
    user_id: UUID,
    verification_service: InstagramVerificationService,
    config: AppConfig,
    max_chat_id: str | None = None,
) -> None:
    """Notify user that their account was linked.

    Sends to Telegram (via user lookup) and, if *max_chat_id* is provided,
    also directly to the Max chat.
    """
    try:
        (
            user,
            _blogger_profile,
        ) = await verification_service.get_notification_recipient(user_id)
        if user is None:
            return

        locale = _resolve_locale(user, config)
        locale_texts = _get_locale_texts(locale)
        msg = locale_texts.get(
            "msg_account_linked",
            "Ваш аккаунт успешно привязан!",
        )

        # Send to Telegram
        chat_id, messenger_cm = _get_chat_id_and_messenger_factory(user, config)
        if chat_id and messenger_cm is not None:
            async with messenger_cm as messenger_client:
                await messenger_client.send_text(
                    chat_id=chat_id,
                    text=msg,
                )

        # Send to Max
        if max_chat_id and config.max_bot:
            async with _create_max_messenger(config) as max_client:
                await max_client.send_text(
                    chat_id=max_chat_id,
                    text=msg,
                )
    except Exception:
        logger.warning(
            "Error sending account linked notification",
            extra={"user_id": user_id},
        )


async def _notify_max_user_link_outcome(
    result: VerificationLinkConflict | VerificationLinkUnavailable,
    config: AppConfig,
) -> None:
    """Notify only the recorded initiator of an unsuccessful attachment."""
    try:
        chat_id = validated_max_chat_id(result.max_chat_id)
        if not config.max_bot or chat_id is None:
            return

        locale_texts = _get_locale_texts(result.locale)
        key = (
            "msg_instagram_link_conflict"
            if isinstance(result, VerificationLinkConflict)
            else "msg_instagram_link_unavailable"
        )
        async with _create_max_messenger(config) as messenger_client:
            await messenger_client.send_text(
                chat_id=chat_id,
                text=locale_texts[key],
            )
    except Exception:
        logger.warning(
            "Error sending account attachment notification",
            extra={"user_id": result.user_id},
        )


async def _dispatch_verification_result(
    result: object,
    verification_service: InstagramVerificationService,
    config: AppConfig,
) -> None:
    """Send appropriate notification based on verification result."""
    if isinstance(
        result, VerificationLinkConflict | VerificationLinkUnavailable
    ):
        await _notify_max_user_link_outcome(result, config)
    elif isinstance(result, VerificationUnavailable):
        return
    elif isinstance(result, VerificationSuccess | VerificationLinkSuccess):
        await _notify_user_verification_success(
            result.user_id,
            verification_service,
            config,
            registration_completed=result.registration_completed,
        )
        if isinstance(result, VerificationLinkSuccess):
            await _notify_user_account_linked(
                result.linked_user_id,
                verification_service,
                config,
                max_chat_id=result.max_chat_id,
            )
    elif isinstance(result, VerificationMismatch):
        if result.link_max_chat_id:
            await _notify_max_user_mismatch(result, config)
        else:
            await _notify_user_verification_mismatch(
                result.user_id, verification_service, config
            )
    elif isinstance(result, VerificationApiUnavailable):
        await _notify_user_verification_api_unavailable(
            result.user_id, verification_service, config
        )


async def _verify_manager_message(
    verifier, signed: bool, message_id, code: str, sender: str, inbox: str
) -> None:
    if verifier is None:
        return
    try:
        if signed:
            verified = await verifier.verify_instagram(code, sender)
        elif isinstance(message_id, str) and message_id:
            verified = await verifier.verify_instagram_from_direct(
                code, sender, message_id, inbox
            )
        else:
            verified = False
        signal(
            "instagram",
            "webhook",
            "manager_verify",
            "verified" if verified else "unconfirmed",
        )
        logger.info(
            "Manager Instagram verification checked",
            extra={"signature_verified": signed, "verified": verified},
        )
    except Exception as exc:
        signal("instagram", "webhook", "manager_verify", "error")
        logger.warning(
            "Manager Instagram verification unavailable (%s)",
            type(exc).__name__,
        )


def _verification_outcome(result: object) -> str:
    if isinstance(result, VerificationSuccess | VerificationLinkSuccess):
        return "verified"
    if isinstance(result, VerificationApiUnavailable):
        return "unavailable"
    if isinstance(result, VerificationMismatch):
        return "mismatch"
    if isinstance(
        result,
        VerificationUnavailable
        | VerificationLinkUnavailable
        | VerificationLinkConflict,
    ):
        return "review"
    return "unconfirmed"


async def _process_single_messaging_event(
    event: dict[str, Any],
    verification_service: InstagramVerificationService,
    config: AppConfig,
    manager_verifier=None,
    *,
    manager_signature_verified: bool = True,
) -> bool:
    """Process one messaging event. Returns True if processed."""
    is_echo = event.get("is_echo", False)
    is_self = event.get("is_self", False)
    if is_echo or is_self:
        return False

    sender = event.get("sender", {})
    sender_id = sender.get("id")
    if not sender_id:
        return False

    message = event.get("message", {})
    if not message:
        return False

    text = message.get("text", "").strip()
    if not text:
        return False

    try:
        if text.startswith("UMCM-"):
            await _verify_manager_message(
                manager_verifier,
                manager_signature_verified,
                message.get("mid"),
                text,
                str(sender_id),
                config.instagram.admin_instagram_username,
            )
            return True
        verify = verification_service.verify_code_by_instagram_sender
        result = await verify(
            instagram_sender_id=sender_id,
            code=text,
            admin_instagram_username=config.instagram.admin_instagram_username,
        )
        signal(
            "instagram",
            "webhook",
            "creator_verify",
            _verification_outcome(result),
        )
        await _dispatch_verification_result(
            result, verification_service, config
        )
    except Exception as exc:
        signal("instagram", "webhook", "creator_processing", "error")
        logger.warning(
            "Error verifying code from Instagram webhook",
            extra={"sender_id": sender_id, "error": str(exc)},
        )
    return True


async def _process_webhook_events(
    payload: dict[str, Any],
    verification_service: InstagramVerificationService,
    config: AppConfig,
    manager_verifier=None,
    *,
    manager_signature_verified: bool = True,
) -> None:
    """Process webhook events from Instagram.

    According to Instagram Webhooks documentation:
    https://developers.facebook.com/docs/instagram-platform/webhooks

    Payload structure for messages:
    {
      "object": "instagram",
      "entry": [
        {
          "id": "<PAGE_ID>",
          "time": 1234567890,
          "messaging": [
            {
              "sender": {"id": "<INSTAGRAM_USER_ID>"},
              "recipient": {"id": "<PAGE_ID>"},
              "timestamp": 1234567890,
              "message": {
                "mid": "<MESSAGE_ID>",
                "text": "ABC123XY"
              },
              "is_echo": false,  # True if message sent via API
              "is_self": false   # True if message from page to itself
            }
          ]
        }
      ]
    }
    """
    if payload.get("object") != "instagram":
        logger.debug(
            "Ignoring non-Instagram webhook event",
            extra={"object": payload.get("object")},
        )
        return

    entries = payload.get("entry", [])
    if not entries:
        logger.debug("No entries in webhook payload")
        return

    for entry in entries:
        page_id = entry.get("id")

        # Process messaging events (messages field)
        messaging = entry.get("messaging", [])
        if not messaging:
            logger.debug(
                "No messaging events in entry", extra={"page_id": page_id}
            )
            continue

        for event in messaging:
            await _process_single_messaging_event(
                event,
                verification_service,
                config,
                manager_verifier,
                manager_signature_verified=manager_signature_verified,
            )


def main() -> None:
    """Run the webhook server."""
    config = load_config()
    configure_logging(
        config.log.log_level,
        json_format=config.log.log_format.lower() == "json",
    )
    log_startup_info(
        logger=logger, service_name="instagram-webhook", config=config
    )

    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8002)


if __name__ == "__main__":  # pragma: no cover
    main()
