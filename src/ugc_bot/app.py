"""Application entrypoint.

Shared components (build_dispatcher, create_storage) are used by
telegram_webhook_app for webhook-based deployment. The bot runs via:
  uvicorn ugc_bot.telegram_webhook_app:app --host 0.0.0.0 --port 9999
"""

import logging

from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from ugc_bot.bot.telegram.handlers.admin_message_to_user import (
    router as admin_message_to_user_router,
)
from ugc_bot.bot.telegram.handlers.admin_moderation import (
    router as admin_moderation_router,
)
from ugc_bot.bot.telegram.handlers.advertiser_registration import (
    router as advertiser_router,
)
from ugc_bot.bot.telegram.handlers.blogger_rating import (
    router as blogger_rating_router,
)
from ugc_bot.bot.telegram.handlers.blogger_registration import (
    router as blogger_router,
)
from ugc_bot.bot.telegram.handlers.complaints import router as complaints_router
from ugc_bot.bot.telegram.handlers.creator_invites import (
    router as creator_invites_router,
)
from ugc_bot.bot.telegram.handlers.feedback import router as feedback_router
from ugc_bot.bot.telegram.handlers.instagram_verification import (
    router as instagram_router,
)
from ugc_bot.bot.telegram.handlers.manager_application import (
    router as manager_application_router,
)
from ugc_bot.bot.telegram.handlers.manual_payout import (
    router as manual_payout_router,
)
from ugc_bot.bot.telegram.handlers.messenger_linking import (
    router as messenger_linking_router,
)
from ugc_bot.bot.telegram.handlers.my_orders import router as my_orders_router
from ugc_bot.bot.telegram.handlers.navigation import router as navigation_router
from ugc_bot.bot.telegram.handlers.offer_preview import (
    router as offer_preview_router,
)
from ugc_bot.bot.telegram.handlers.offer_responses import (
    router as offer_response_router,
)
from ugc_bot.bot.telegram.handlers.order_creation import router as order_router
from ugc_bot.bot.telegram.handlers.order_summary import (
    router as order_summary_router,
)
from ugc_bot.bot.telegram.handlers.payments import router as payments_router
from ugc_bot.bot.telegram.handlers.profile import router as profile_router
from ugc_bot.bot.telegram.handlers.referral import router as referral_router

# Services are built via Container.build_bot_services()
from ugc_bot.bot.telegram.handlers.start import router as start_router
from ugc_bot.bot.telegram.handlers.support_chat import (
    router as support_chat_router,
)
from ugc_bot.bot.telegram.handlers.survey_messenger import (
    router as survey_messenger_router,
)
from ugc_bot.bot.telegram.middleware.error_handler import ErrorHandlerMiddleware
from ugc_bot.bot.telegram.middleware.locale import LocaleMiddleware
from ugc_bot.bot.telegram.middleware.messenger_linking import (
    ReservedLinkMiddleware,
)
from ugc_bot.checkout_runtime import register_checkout_lifecycle
from ugc_bot.config import AppConfig
from ugc_bot.container import Container
from ugc_bot.infrastructure.db.repositories.manager_applications import (
    ManagerApplications,
)
from ugc_bot.infrastructure.fsm_json import fsm_json_dumps, fsm_json_loads


async def create_storage(config: AppConfig):
    """Create FSM storage based on configuration."""
    if config.redis.use_redis_storage:
        try:
            from aiogram.fsm.storage.redis import RedisStorage
            from redis.asyncio import Redis

            redis = Redis.from_url(
                config.redis.redis_url, decode_responses=True
            )
            return RedisStorage(
                redis=redis,
                json_dumps=fsm_json_dumps,
                json_loads=fsm_json_loads,
            )
        except ImportError:
            logging.getLogger(__name__).warning(
                "Redis not available, falling back to MemoryStorage"
            )
            return MemoryStorage()
    return MemoryStorage()


def _install_legal_evidence(dispatcher, config, transactions, include_routers):
    if transactions is not None:
        from ugc_bot.infrastructure.db.legal_evidence import LegalEvidence

        dispatcher["legal_evidence"] = LegalEvidence(transactions)
    if include_routers and config.docs.explicit_consent:
        from ugc_bot.bot.telegram.handlers.legal_consent import (
            RegistrationConsentMiddleware,
            build_legal_consent_router,
        )

        dispatcher.update.outer_middleware(RegistrationConsentMiddleware())
        dispatcher.include_router(build_legal_consent_router())


def _install_work_results(dispatcher, config, transactions, include_routers):
    from ugc_bot.bot.telegram.order_work_results import (
        build_work_results,
    )
    from ugc_bot.bot.telegram.order_work_results import (
        router as order_work_results_router,
    )

    work_results = build_work_results(config, transactions)
    if work_results is not None:
        dispatcher["order_work_results_service"] = work_results
        if include_routers:
            from ugc_bot.bot.telegram.contact_checks import (
                router as contact_router,
            )

            dispatcher.include_router(contact_router)
            dispatcher.include_router(order_work_results_router)


def build_dispatcher(
    config: AppConfig,
    include_routers: bool = True,
    storage=None,
) -> Dispatcher:
    """Build the aiogram dispatcher.

    Args:
        config: Application configuration
        include_routers: Whether to include routers
        storage: FSM storage instance. If None, MemoryStorage will be used.
                 For production, use RedisStorage via create_storage().
    """

    if not config.db.database_url:
        raise ValueError("DATABASE_URL is required for repository setup.")

    if storage is None:
        storage = MemoryStorage()
    # Telegram can deliver a tap and a message to different webhook replicas.
    # Hold the same per-chat lock while reading and advancing their FSM state.
    dispatcher = Dispatcher(
        storage=storage,
        events_isolation=(
            storage.create_isolation()
            if hasattr(storage, "create_isolation")
            else SimpleEventIsolation()
        ),
    )
    dispatcher["config"] = config

    container = Container(config)
    services = container.build_bot_services()
    dispatcher["container"] = container

    # Register error handling middleware for all updates
    error_handler = ErrorHandlerMiddleware(
        metrics_collector=services["metrics_collector"]
    )
    dispatcher.update.outer_middleware(error_handler)
    dispatcher.update.outer_middleware(ReservedLinkMiddleware())
    dispatcher.update.outer_middleware(LocaleMiddleware())

    # Register all services in dispatcher
    for key, service in services.items():
        dispatcher[key] = service
    from ugc_bot.container.order_summary_factory import build_order_summary

    transactions = getattr(container, "transaction_manager", None)
    _install_legal_evidence(dispatcher, config, transactions, include_routers)
    dispatcher["order_summary_service"] = build_order_summary(
        config, transactions
    )
    if dispatcher["order_summary_service"] is not None:
        from ugc_bot.container.creator_invite_factory import (
            build_creator_invites,
        )

        dispatcher["creator_invite_service"] = build_creator_invites(
            transactions
        )
    if transactions is not None and config.db.database_url.startswith(
        "postgresql"
    ):
        dispatcher["manager_applications"] = ManagerApplications(
            transactions, None
        )
    _install_work_results(dispatcher, config, transactions, include_routers)
    register_checkout_lifecycle(dispatcher, config)
    if include_routers:
        dispatcher.include_router(
            payments_router
        )  # before start for /start pay_
        dispatcher.include_router(offer_preview_router)
        dispatcher.include_router(blogger_rating_router)
        dispatcher.include_router(messenger_linking_router)
        dispatcher.include_router(manual_payout_router)
        dispatcher.include_router(support_chat_router)
        dispatcher.include_router(creator_invites_router)
        dispatcher.include_router(navigation_router)
        dispatcher.include_router(manager_application_router)
        dispatcher.include_router(start_router)
        dispatcher.include_router(referral_router)
        dispatcher.include_router(admin_moderation_router)
        dispatcher.include_router(admin_message_to_user_router)
        dispatcher.include_router(blogger_router)
        dispatcher.include_router(advertiser_router)
        dispatcher.include_router(profile_router)
        dispatcher.include_router(instagram_router)
        dispatcher.include_router(my_orders_router)
        dispatcher.include_router(order_summary_router)
        dispatcher.include_router(order_router)
        dispatcher.include_router(feedback_router)
        dispatcher.include_router(offer_response_router)
        dispatcher.include_router(complaints_router)
        dispatcher.include_router(survey_messenger_router)
    return dispatcher
