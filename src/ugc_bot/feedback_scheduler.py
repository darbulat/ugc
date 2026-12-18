"""Compatibility entry point for the weekly campaign digest."""

import asyncio
import logging

from aiogram import Bot

from ugc_bot.campaign_digest_scheduler import run_enabled as run_digest
from ugc_bot.config import load_config
from ugc_bot.container import Container
from ugc_bot.container.campaign_digest_factory import enabled as digest_enabled
from ugc_bot.exception_hooks import install_exception_hooks
from ugc_bot.logging_setup import configure_logging
from ugc_bot.startup_logging import log_startup_info

logger = logging.getLogger(__name__)


def main() -> None:
    """Run weekly summaries when both delivery switches are enabled."""

    config = load_config()
    configure_logging(
        config.log.log_level,
        json_format=config.log.log_format.lower() == "json",
    )
    install_exception_hooks("feedback-scheduler")
    log_startup_info(
        logger=logger, service_name="Feedback scheduler", config=config
    )

    if not digest_enabled(config):
        logger.info(
            "Campaign summaries disabled; legacy rating cascade retired"
        )
        return

    if not config.db.database_url:
        logger.error("DATABASE_URL is required for feedback scheduler")
        return

    logger.info(
        "Initializing feedback scheduler",
        extra={
            "poll_interval_seconds": (
                config.feedback.feedback_poll_interval_seconds
            ),
        },
    )
    container = Container(config)
    bot = Bot(token=config.bot.bot_token)
    try:
        asyncio.run(run_digest(config, container, bot))
    finally:
        session = getattr(bot, "session", None)
        if session is not None:
            asyncio.run(session.close())
        asyncio.run(container.dispose())


if __name__ == "__main__":  # pragma: no cover
    main()
