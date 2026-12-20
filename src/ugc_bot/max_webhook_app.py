"""Max messenger webhook application.

Entry point for Max bot. Runs as a separate process on port 8003.
Usage: uvicorn ugc_bot.max_webhook_app:app --host 0.0.0.0 --port 8003
"""

import hmac
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import aiohttp
from aiogram import Bot
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from ugc_bot.bot.max.handlers.advertiser_registration import (
    router as adv_reg_router,
)
from ugc_bot.bot.max.handlers.blogger_rating import router as rating_router
from ugc_bot.bot.max.handlers.blogger_registration import (
    router as blog_reg_router,
)
from ugc_bot.bot.max.handlers.complaints import router as complaints_router
from ugc_bot.bot.max.handlers.feedback import router as feedback_router
from ugc_bot.bot.max.handlers.instagram_verification import (
    router as ig_verify_router,
)
from ugc_bot.bot.max.handlers.my_orders import router as my_orders_router
from ugc_bot.bot.max.handlers.offer_responses import (
    router as offer_resp_router,
)
from ugc_bot.bot.max.handlers.order_creation import (
    router as order_create_router,
)
from ugc_bot.bot.max.handlers.profile import router as profile_router
from ugc_bot.bot.max.handlers.referral import router as referral_router
from ugc_bot.bot.max.handlers.start import router as start_router
from ugc_bot.bot.max.handlers.support_chat import router as support_chat_router
from ugc_bot.bot.max.middleware import resolve_locale
from ugc_bot.bot.max.router import MaxRouter
from ugc_bot.bot.max.work_results import router as work_router
from ugc_bot.config import load_config
from ugc_bot.container import Container
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.db.repositories.bot_availability import (
    record_bot_availability,
    record_telegram_send_block,
)
from ugc_bot.infrastructure.messenger.max.adapter import MaxEventAdapter
from ugc_bot.infrastructure.messenger.max.client import (
    MAX_API_BASE_URL,
    MaxMessengerClient,
)
from ugc_bot.infrastructure.messenger.max.state import MaxRedisStateStore
from ugc_bot.infrastructure.messenger.telegram.client import (
    TelegramMessengerClient,
)
from ugc_bot.metrics.traffic import initialize, observe_http, signal
from ugc_bot.miniapp.api import router as miniapp_api_router
from ugc_bot.readiness import readiness_response

logger = logging.getLogger(__name__)

max_router = MaxRouter()
max_router.include(work_router)
max_router.include(start_router)
max_router.include(support_chat_router)
max_router.include(adv_reg_router)
max_router.include(blog_reg_router)
max_router.include(rating_router)
max_router.include(order_create_router)
max_router.include(profile_router)
max_router.include(my_orders_router)
max_router.include(offer_resp_router)
max_router.include(referral_router)
max_router.include(complaints_router)
max_router.include(feedback_router)
max_router.include(ig_verify_router)


async def _register_max_commands(messenger_client: MaxMessengerClient) -> None:
    """Sync command suggestions without making them a startup dependency."""
    commands = [
        {"name": "creator", "description": "Меню блогера"},
        {"name": "advertiser", "description": "Меню рекламодателя"},
        {"name": "profile", "description": "Мой профиль"},
        {"name": "support", "description": "Поддержка"},
    ]
    try:
        await messenger_client.set_my_commands(commands)
    except Exception as exc:
        logger.warning(
            "Failed to register Max bot commands", extra={"error": str(exc)}
        )
    else:
        logger.info("Max bot commands registered")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    config = load_config()

    if not config.max_bot:
        raise ValueError(
            "MAX_BOT_TOKEN is required for Max webhook app. "
            "Set MAX_BOT_TOKEN environment variable."
        )

    redis = Redis.from_url(config.redis.redis_url, decode_responses=True)
    http_session = aiohttp.ClientSession()

    container = Container(config)
    bot_services: dict = dict(container.build_bot_services())
    transactions = bot_services.get("transaction_manager")
    if transactions is not None:
        from ugc_bot.bot.telegram.order_work_results import build_work_results

        work = build_work_results(config, transactions)
        if work is not None:
            bot_services["order_work_results_service"] = work
        from ugc_bot.infrastructure.db.legal_evidence import (
            LegalEvidence,
        )
        from ugc_bot.infrastructure.db.repositories import manager_applications

        bot_services["legal_evidence"] = LegalEvidence(transactions)
        if config.db.database_url.startswith("postgresql"):
            bot_services["manager_applications"] = (
                manager_applications.ManagerApplications(transactions, None)
            )

    messenger_client = MaxMessengerClient(
        token=config.max_bot.token, session=http_session
    )
    event_adapter = MaxEventAdapter()

    telegram_bot = Bot(token=config.bot.bot_token)
    recorder = bot_services.get("transaction_manager")
    telegram_messenger_client = TelegramMessengerClient(
        telegram_bot,
        on_confirmed_block=(
            partial(record_telegram_send_block, recorder)
            if recorder is not None
            else None
        ),
    )

    app.state.config = config
    app.state.redis = redis
    app.state.bot_services = bot_services
    # Alias: miniapp/api.py reads request.app.state.dispatcher
    app.state.dispatcher = bot_services
    app.state.messenger_client = messenger_client
    app.state.telegram_messenger_client = telegram_messenger_client
    app.state.event_adapter = event_adapter
    app.state.container = container
    app.state.max_router = max_router
    app.state.webhook_secret = config.max_bot.webhook_secret or None

    # Register webhook with Max API
    webhook_url = config.max_bot.webhook_url
    subscription_body: dict = {
        "url": webhook_url,
        "update_types": [
            "message_created",
            "message_callback",
            "bot_started",
            "bot_stopped",
        ],
    }
    if config.max_bot.webhook_secret:
        subscription_body["secret"] = config.max_bot.webhook_secret
    async with http_session.post(
        f"{MAX_API_BASE_URL}/subscriptions",
        json=subscription_body,
        headers={"Authorization": config.max_bot.token},
    ) as resp:
        if resp.status < 300:
            logger.info("Max webhook registered: %s", webhook_url)
        else:
            body = await resp.text()
            raise RuntimeError(
                f"Failed to register Max webhook (HTTP {resp.status}): {body}"
            )

    await _register_max_commands(messenger_client)

    logger.info("Max webhook app started")

    yield

    await telegram_bot.session.close()
    await http_session.close()
    await redis.aclose()
    await container.dispose()


initialize("max")
app = FastAPI(lifespan=_lifespan)


@app.middleware("http")
async def _http_metrics_middleware(request: Request, call_next):
    return await observe_http(request, call_next, "max")


app.include_router(miniapp_api_router, prefix="/miniapp")

_miniapp_dir = Path(__file__).resolve().parent / "miniapp"
if _miniapp_dir.is_dir():
    app.mount(
        "/miniapp", StaticFiles(directory=str(_miniapp_dir)), name="miniapp"
    )


@app.get("/health")
async def health() -> JSONResponse:
    """Lightweight health check."""
    return JSONResponse({"status": "ok"})


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    container = getattr(request.app.state, "container", None)
    return await readiness_response(
        container.session_factory if container is not None else None,
        getattr(request.app.state, "redis", None),
    )


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus metrics."""
    body = generate_latest()
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)


async def _record_max_availability(
    data: dict, bot_services: dict, *, available: bool = False
) -> JSONResponse:
    user = data.get("user")
    user_id = user.get("user_id") if isinstance(user, dict) else None
    timestamp = data.get("timestamp")
    if type(user_id) is not int or type(timestamp) is not int:
        return JSONResponse({"ok": False}, status_code=400)
    try:
        occurred_at = datetime.fromtimestamp(timestamp / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return JSONResponse({"ok": False}, status_code=400)
    try:
        await record_bot_availability(
            bot_services["transaction_manager"],
            platform=MessengerType.MAX,
            external_id=str(user_id),
            occurred_at=occurred_at,
            available=available,
        )
    except Exception:
        logger.error("MAX bot availability event was not saved")
        return JSONResponse({"ok": False}, status_code=503)
    return JSONResponse({"ok": True})


@app.post("/webhook/max")
async def handle_max_webhook(request: Request) -> JSONResponse:
    state = request.app.state

    # Verify webhook secret if configured
    webhook_secret = getattr(state, "webhook_secret", None)
    if webhook_secret:
        header_secret = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(header_secret, webhook_secret):
            logger.warning("Max webhook rejected: invalid secret")
            return JSONResponse({"ok": False}, status_code=403)

    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        logger.warning("Max webhook received non-JSON body")
        return JSONResponse(
            {"ok": False, "error": "invalid json"}, status_code=400
        )

    update_type = data.get("update_type")
    if update_type == "bot_stopped":
        return await _record_max_availability(data, state.bot_services)

    event_adapter: MaxEventAdapter = state.event_adapter

    deps: dict = {
        **state.bot_services,
        "messenger_client": state.messenger_client,
        "telegram_messenger_client": state.telegram_messenger_client,
        "config": state.config,
    }

    try:
        if update_type in ("message_created", "bot_started"):
            if update_type == "bot_started":
                incoming = event_adapter.from_bot_started(data)
                result = await _record_max_availability(
                    data, state.bot_services, available=True
                )
                if result.status_code == 503:
                    return result
            else:
                incoming = event_adapter.from_message(data)
            state_store = MaxRedisStateStore(
                redis=state.redis,
                chat_id=incoming.chat_id,
                user_id=incoming.user.external_id,
            )
            deps["state_store"] = state_store
            locale = await resolve_locale(
                incoming,
                state.bot_services["user_role_service"],
                state.config.market.default_locale,
            )
            deps["locale"] = locale
            await state.max_router.route_message(incoming, deps)

        elif update_type == "message_callback":
            incoming_cb = event_adapter.from_callback(data)
            state_store = MaxRedisStateStore(
                redis=state.redis,
                chat_id=incoming_cb.chat_id,
                user_id=incoming_cb.user.external_id,
            )
            deps["state_store"] = state_store
            locale = await resolve_locale(
                incoming_cb,
                state.bot_services["user_role_service"],
                state.config.market.default_locale,
            )
            deps["locale"] = locale
            await state.max_router.route_callback(incoming_cb, deps)

        else:
            logger.debug("Unhandled Max update type: %s", update_type)

    except Exception:
        signal("max", "bot", "dispatch", "error")
        logger.exception("Error processing Max update: %s", update_type)
        return JSONResponse({"ok": True})

    return JSONResponse({"ok": True})
