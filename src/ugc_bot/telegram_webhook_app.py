"""FastAPI application for Telegram webhook endpoint.

Enables scalable bot deployment: multiple app replicas behind nginx
can receive updates via webhook (no polling conflict).
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ugc_bot.app import build_dispatcher, create_storage
from ugc_bot.application.services.checkout_paid_receipts import native_receipt
from ugc_bot.bot.telegram.start_logging import install_start_logging
from ugc_bot.checkout_runtime import (
    start_checkout_runtime,
    stop_checkout_runtime,
)
from ugc_bot.config import load_config
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.db.repositories.bot_availability import (
    record_bot_availability,
    record_telegram_send_block,
)
from ugc_bot.infrastructure.messenger.telegram.adapter import (
    TelegramEventAdapter,
)
from ugc_bot.infrastructure.messenger.telegram.client import (
    TelegramMessengerClient,
)
from ugc_bot.infrastructure.messenger.telegram.messenger_linking import (
    intercept_reserved_link,
)
from ugc_bot.infrastructure.messenger.telegram.payments import (
    TelegramPaymentProvider,
)
from ugc_bot.logging_setup import configure_logging
from ugc_bot.metrics.collector import (
    record_http_request,
    record_telegram_webhook_invalid,
    record_telegram_webhook_received,
)
from ugc_bot.miniapp.api import router as miniapp_api_router
from ugc_bot.miniapp.website_legal_api import router as website_legal_router
from ugc_bot.readiness import readiness_response
from ugc_bot.startup_logging import log_startup_info

logger = logging.getLogger(__name__)

_MAX_WEBHOOK_RETRIES = 5
_MAX_CONCURRENT_WEBHOOK_UPDATES = 100


async def _set_webhook_with_retry(
    bot: Bot, webhook_url: str, secret_token: str | None
) -> None:
    """Register webhook with retry on Telegram flood control (429)."""
    for attempt in range(_MAX_WEBHOOK_RETRIES):
        try:
            await bot.set_webhook(webhook_url, secret_token=secret_token)
            return
        except TelegramRetryAfter as exc:
            if attempt == _MAX_WEBHOOK_RETRIES - 1:
                logger.error(
                    "set_webhook failed after %d retries (flood control)",
                    _MAX_WEBHOOK_RETRIES,
                    extra={"retry_after": exc.retry_after},
                )
                raise
            wait_sec = exc.retry_after + 1
            logger.warning(
                "Telegram flood control on set_webhook, retrying in %ds",
                wait_sec,
                extra={"retry_after": exc.retry_after, "attempt": attempt + 1},
            )
            await asyncio.sleep(wait_sec)


def _init_browser_checkout(app, dispatcher, config) -> None:
    app.state.browser_checkout = (
        dispatcher["container"].build_browser_checkout()
        if config.financial.yookassa_browser_shop_id
        else None
    )
    app.state.consultation_checkout = (
        dispatcher["container"].build_consultation_checkout()
        if config.financial.yookassa_browser_shop_id
        else None
    )


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Initialize bot, dispatcher, storage and register webhook on startup."""
    config = load_config()
    configure_logging(
        config.log.log_level,
        json_format=config.log.log_format.lower() == "json",
    )
    log_startup_info(logger=logger, service_name="ugc-bot", config=config)

    base_url = config.webhook.webhook_base_url
    if not base_url:
        raise ValueError(
            "WEBHOOK_BASE_URL is required for webhook mode. "
            "Set it to your public HTTPS URL (e.g. https://bot.example.com)"
        )

    secret = config.webhook.webhook_secret.strip()
    if not secret:
        raise ValueError(
            "WEBHOOK_SECRET is required for production webhook mode. "
            "Set a secure random token for X-Telegram-Bot-Api-Secret-Token."
        )

    storage = None
    bot = None
    dispatcher = None
    max_http_session = None
    try:
        storage = await create_storage(config)
        dispatcher = build_dispatcher(config, storage=storage)
        await dispatcher["bot_texts_service"].load_from_db()
        bot = Bot(token=config.bot.bot_token)
        install_start_logging(dispatcher, bot)
        recorder = dispatcher.get("transaction_manager")
        messenger_client = TelegramMessengerClient(
            bot,
            on_confirmed_block=(
                partial(record_telegram_send_block, recorder)
                if recorder is not None
                else None
            ),
        )
        event_adapter = TelegramEventAdapter()
        payment_provider = TelegramPaymentProvider(bot)

        webhook_url = f"{base_url}/webhook/telegram"
        await _set_webhook_with_retry(bot, webhook_url, secret)
        logger.info("Webhook registered", extra={"url": webhook_url})

        dispatcher["messenger_client"] = messenger_client
        dispatcher["event_adapter"] = event_adapter
        dispatcher["payment_provider"] = payment_provider

        # Max messenger client for cross-messenger support replies
        max_http_session = None
        max_messenger_client = None
        if config.max_bot and config.max_bot.token:
            import aiohttp

            from ugc_bot.infrastructure.messenger.max.client import (
                MaxMessengerClient,
            )

            max_http_session = aiohttp.ClientSession()
            max_messenger_client = MaxMessengerClient(
                token=config.max_bot.token, session=max_http_session
            )
        dispatcher["max_messenger_client"] = max_messenger_client

        app.state.config = config
        app.state.dispatcher = dispatcher
        _init_browser_checkout(app, dispatcher, config)
        app.state.bot = bot
        app.state.storage = storage
        app.state.webhook_semaphore = asyncio.Semaphore(
            _MAX_CONCURRENT_WEBHOOK_UPDATES
        )

        start_checkout_runtime(dispatcher, bot, config)
        from ugc_bot.bot.offer_links import resume_scope

        async with resume_scope(config, dispatcher, messenger_client):
            yield
    finally:
        if dispatcher is not None:
            await stop_checkout_runtime(dispatcher)
        if max_http_session is not None:
            with suppress(Exception):
                await max_http_session.close()
        if bot is not None:
            # The webhook registration is shared by all replicas of this bot.
            await bot.session.close()
        exchange_svc = (
            dispatcher.get("exchange_rate_service") if dispatcher else None
        )
        if exchange_svc is not None:
            with suppress(Exception):
                await exchange_svc.close()
        container = dispatcher.get("container") if dispatcher else None
        if container is not None:
            with suppress(Exception):
                await container.dispose()
        if storage is not None and hasattr(storage, "close"):
            await storage.close()


app = FastAPI(title="Telegram Webhook", lifespan=_lifespan)

app.include_router(miniapp_api_router, prefix="/miniapp")

app.include_router(website_legal_router, prefix="/miniapp")

_miniapp_dir = Path(__file__).resolve().parent / "miniapp"
if _miniapp_dir.is_dir():
    app.mount(
        "/miniapp", StaticFiles(directory=str(_miniapp_dir)), name="miniapp"
    )


@app.middleware("http")
async def _http_metrics_middleware(request: Request, call_next):
    """Record HTTP request metrics (RED method)."""
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except HTTPException as exc:
        status_code = exc.status_code
        raise
    except Exception:
        status_code = 500
        raise
    finally:
        duration = time.perf_counter() - start
        path = request.url.path or "/"
        record_http_request(
            method=request.method,
            path=path,
            status_code=status_code,
            duration_seconds=duration,
        )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Log unhandled exceptions and return 500 (or 200 for webhooks)."""
    logger.exception(
        "Unhandled exception",
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"service": "ugc-bot", "path": request.url.path},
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


@app.get("/health")
async def health() -> dict[str, str]:
    """Lightweight health check."""
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    dispatcher = getattr(request.app.state, "dispatcher", {})
    container = dispatcher.get("container")
    storage = getattr(request.app.state, "storage", None)
    return await readiness_response(
        container.session_factory if container is not None else None,
        getattr(storage, "redis", None),
    )


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus metrics."""
    body = generate_latest()
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)


async def _persist_checkout_payment(update, dispatcher):
    processor = dispatcher.get("checkout_paid_processor")
    if (
        processor is None
        or update.message is None
        or update.message.successful_payment is None
    ):
        return False
    try:
        receipt = native_receipt(
            TelegramEventAdapter().from_message(update.message)
        )
    except ValueError:
        # Non-UUID legacy payloads retain the existing legacy handler.
        return False
    try:
        return await processor.accept(receipt)
    except Exception as exc:
        logger.error("Authenticated paid receipt was not durably saved")
        raise HTTPException(
            status_code=503, detail="paid_receipt_not_saved"
        ) from exc


async def _persist_availability_event(
    update: Update, dispatcher: Dispatcher
) -> bool:
    membership = update.my_chat_member
    if membership is None or membership.chat.type != ChatType.PRIVATE:
        return False
    was_blocked = membership.old_chat_member.status == ChatMemberStatus.KICKED
    is_blocked = membership.new_chat_member.status == ChatMemberStatus.KICKED
    if was_blocked == is_blocked:
        return False
    try:
        await record_bot_availability(
            dispatcher["transaction_manager"],
            platform=MessengerType.TELEGRAM,
            external_id=str(membership.chat.id),
            occurred_at=membership.date,
            available=not is_blocked,
            update_id=update.update_id,
        )
    except Exception as exc:
        logger.error("Telegram bot availability event was not saved")
        raise HTTPException(
            status_code=503, detail="blocking_event_not_saved"
        ) from exc
    return True


@app.post("/webhook/telegram")
async def handle_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(
        None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
) -> dict[str, str]:
    """Receive updates from Telegram. Process in background, return 200."""
    config = request.app.state.config
    secret = config.webhook.webhook_secret.strip()
    if not secret or x_telegram_bot_api_secret_token != secret:
        logger.warning("Invalid or missing webhook secret token")
        raise HTTPException(status_code=403, detail="Invalid secret token")

    dispatcher: Dispatcher = request.app.state.dispatcher
    bot: Bot = request.app.state.bot

    try:
        data = await request.json()
    except Exception:
        logger.warning("Invalid JSON in webhook request")
        record_telegram_webhook_invalid()
        raise HTTPException(status_code=400, detail="Invalid JSON") from None

    try:
        update = Update.model_validate(data, context={"bot": bot})
    except Exception:
        logger.warning("Invalid Update payload")
        record_telegram_webhook_invalid()
        raise HTTPException(status_code=400, detail="Invalid update") from None

    record_telegram_webhook_received()

    semaphore = getattr(request.app.state, "webhook_semaphore", None)
    if semaphore is None:
        logger.error("webhook_semaphore not initialised, rejecting update")
        raise HTTPException(status_code=503, detail="Server not ready")

    if await _persist_checkout_payment(update, dispatcher):
        return {"status": "ok"}

    if await _persist_availability_event(update, dispatcher):
        return {"status": "ok"}

    if await intercept_reserved_link(
        update, bot, dispatcher.get("messenger_linking_service")
    ):
        return {"status": "ok"}

    async def _process_update_safely() -> None:
        """Process webhook update with bounded concurrency and error logging."""
        async with semaphore:
            try:
                await dispatcher.feed_update(bot, update)
            except Exception:
                logger.exception(
                    "Error processing webhook update",
                    extra={"update_id": getattr(update, "update_id", None)},
                )

    asyncio.create_task(_process_update_safely())
    return {"status": "ok"}
