"""Combined scheduler: runs feedback, role-reminder, and referral-reconciliation
loops in a single process to reduce memory footprint."""

import asyncio
import logging

from aiogram import Bot

from ugc_bot.accompaniment_lead_scheduler import run_enabled as lead_loop
from ugc_bot.application.messenger.ports import MessengerClient
from ugc_bot.bot.telegram.order_summary_runtime import (
    run_enabled as order_summary_loop,
)
from ugc_bot.campaign_digest_scheduler import run_enabled as feedback_loop
from ugc_bot.campaign_scheduler import run_loop as campaign_loop
from ugc_bot.client_followup_scheduler import (
    run_enabled as customer_workflow_loop,
)
from ugc_bot.collaboration_scheduler import run_loop as collaboration_loop
from ugc_bot.config import load_config
from ugc_bot.container import Container
from ugc_bot.container.campaign_digest_factory import enabled as digest_enabled
from ugc_bot.creator_reminder_scheduler import (
    run_enabled as creator_reminder_loop,
)
from ugc_bot.exception_hooks import (
    install_asyncio_exception_handler,
    install_exception_hooks,
)
from ugc_bot.infrastructure.messenger.telegram.client import (
    TelegramMessengerClient,
)
from ugc_bot.instagram_profile_notice_scheduler import (
    run_enabled as instagram_notice_loop,
)
from ugc_bot.logging_setup import configure_logging
from ugc_bot.manual_grant_scheduler import run_loop as manual_grant_loop
from ugc_bot.notice_delivery_scheduler import run_enabled as notice_loop
from ugc_bot.order_image_cleanup_scheduler import (
    run_enabled as image_cleanup_loop,
)
from ugc_bot.order_notice_scheduler import run_consultation_notices
from ugc_bot.order_notice_scheduler import run_enabled as order_notice_loop
from ugc_bot.order_review_scheduler import run_enabled as order_review_loop
from ugc_bot.paid_selection_delivery_scheduler import (
    run_enabled as selection_loop,
)
from ugc_bot.referral_reconciliation_scheduler import (
    run_loop as referral_loop,
)
from ugc_bot.role_reminder_scheduler import run_loop as role_reminder_loop
from ugc_bot.selection_maturity_scheduler import (
    run_loop as selection_maturity_loop,
)
from ugc_bot.startup_logging import log_startup_info
from ugc_bot.unpaid_reminder_scheduler import (
    run_enabled as unpaid_reminder_loop,
)

logger = logging.getLogger(__name__)


def _customer_tasks(config, container, bot) -> list[asyncio.Task]:
    if getattr(container, "transaction_manager", None) is None:
        return []
    tasks = [
        asyncio.create_task(loop(config, container, bot), name=name)
        for name, loop in (
            ("order-notice-delivery", order_notice_loop),
            ("customer-workflow-delivery", customer_workflow_loop),
            ("order-image-cleanup", image_cleanup_loop),
        )
    ]
    if getattr(
        getattr(config, "admin", None),
        "browser_paid_order_telegram_recipients",
        None,
    ):
        tasks.append(
            asyncio.create_task(
                run_consultation_notices(container, bot),
                name="consultation-notice-delivery",
            )
        )
    if getattr(
        getattr(config, "instagram", None),
        "instagram_profile_maintenance_enabled",
        False,
    ):
        tasks.append(
            asyncio.create_task(
                instagram_notice_loop(config, container, bot),
                name="instagram-profile-notices",
            )
        )
    if getattr(
        getattr(config, "financial", None), "core_enabled", False
    ) and getattr(
        getattr(config, "order", None), "customer_workflows_enabled", False
    ):
        tasks.append(
            asyncio.create_task(
                order_summary_loop(config, container, bot),
                name="telegram-order-summary",
            )
        )
    order_config = getattr(config, "order", None)
    if (
        getattr(
            getattr(config, "role_reminder", None),
            "creator_registration_reminders_enabled",
            False,
        )
        is True
    ):
        tasks.append(
            asyncio.create_task(
                creator_reminder_loop(config, container, bot),
                name="creator-registration-reminders",
            )
        )
    if getattr(getattr(config, "db", None), "database_url", "").startswith(
        "postgresql"
    ):
        from ugc_bot.bot.telegram.contact_checks import contact_loop
        from ugc_bot.bot.telegram.order_work_results import run_work_results

        tasks.append(
            asyncio.create_task(
                contact_loop(config, container, bot), name="contact-checks"
            )
        )

        tasks.append(
            asyncio.create_task(
                run_work_results(config, container, bot),
                name="order-work-results",
            )
        )
    if (
        getattr(order_config, "order_review_alerts_start_at", None) is not None
        and getattr(order_config, "order_review_duty_admin_id", None)
        is not None
    ):
        tasks.append(
            asyncio.create_task(
                order_review_loop(config, container, bot),
                name="order-review-alerts",
            )
        )
    if getattr(order_config, "unpaid_reminders_enabled", False) and getattr(
        order_config, "unpaid_reminders_start_at", None
    ):
        tasks.append(
            asyncio.create_task(
                unpaid_reminder_loop(config, container, bot),
                name="unpaid-order-reminders",
            )
        )
    return tasks


async def _run_all(config, container: Container, bot: Bot) -> None:
    """Launch all enabled scheduler loops concurrently."""
    install_asyncio_exception_handler("combined-scheduler")

    messenger_clients: dict[str, MessengerClient] = {
        "telegram": TelegramMessengerClient(bot),
    }
    tasks: list[asyncio.Task] = []

    tasks.extend(_customer_tasks(config, container, bot))
    from ugc_bot.browser_checkout_scheduler import start_reconciliation

    tasks.extend(start_reconciliation(config, container))

    if getattr(getattr(config, "financial", None), "core_enabled", False):
        tasks.append(
            asyncio.create_task(
                collaboration_loop(container.build_collaboration_sweep()),
                name="collaboration-deadline-scheduler",
            )
        )
        logger.info("Collaboration deadline scheduler enabled")
        tasks.append(
            asyncio.create_task(
                manual_grant_loop(container.build_manual_grant_sweep()),
                name="manual-grant-maturity-scheduler",
            )
        )
        tasks.append(
            asyncio.create_task(
                selection_maturity_loop(
                    container.build_selection_maturity_sweep()
                ),
                name="selection-maturity-scheduler",
            )
        )
        tasks.append(
            asyncio.create_task(
                notice_loop(config, container, bot),
                name="collaboration-notice-delivery",
            )
        )
        logger.info("Collaboration notice delivery enabled")
        tasks.append(
            asyncio.create_task(
                lead_loop(config, container, bot),
                name="accompaniment-lead-delivery",
            )
        )
        logger.info("Accompaniment lead delivery enabled")
        tasks.append(
            asyncio.create_task(
                selection_loop(config, container, bot),
                name="paid-selection-contact-delivery",
            )
        )
        logger.info("Paid selection contact delivery enabled")

    if getattr(getattr(config, "campaign", None), "delivery_enabled", False):
        campaign = container.build_campaign_runtime(bot)
        tasks.append(
            asyncio.create_task(
                campaign_loop(
                    campaign["campaign_delivery_service"],
                    interval_seconds=config.campaign.interval_seconds,
                ),
                name="own-network-campaign-delivery",
            )
        )
        logger.info("Own-network campaign delivery enabled")

    if digest_enabled(config):
        tasks.append(
            asyncio.create_task(
                feedback_loop(config, container, bot),
                name="campaign-summary-scheduler",
            )
        )
        logger.info("Weekly campaign summary scheduler enabled")
    else:
        logger.info(
            "Campaign summaries disabled; legacy rating cascade retired"
        )

    if config.role_reminder.role_reminder_enabled:
        user_role_service = container.build_user_role_service()
        tasks.append(
            asyncio.create_task(
                role_reminder_loop(
                    messenger_clients, user_role_service, config
                ),
                name="role-reminder-scheduler",
            )
        )
        logger.info("Role reminder scheduler enabled")
    else:
        logger.info("Role reminder scheduler disabled by config")

    if config.referral.referral_reconciliation_enabled:
        deps = container.build_referral_reconciliation_deps()
        tasks.append(
            asyncio.create_task(
                referral_loop(
                    income_entry_repo=deps["referral_income_entry_repo"],
                    recorder=deps["recorder"],
                    order_repo=deps["order_repo"],
                    transaction_manager=deps["transaction_manager"],
                    interval_seconds=(
                        config.referral.referral_reconciliation_interval_seconds
                    ),
                ),
                name="referral-reconciliation-scheduler",
            )
        )
        logger.info("Referral reconciliation scheduler enabled")
    else:
        logger.info("Referral reconciliation scheduler disabled by config")

    if not tasks:
        logger.warning("No schedulers enabled, exiting")
        return

    done, pending = await asyncio.wait(
        tasks, return_when=asyncio.FIRST_EXCEPTION
    )
    for task in done:
        if task.exception():
            logger.error(
                "Scheduler task failed: %s",
                task.get_name(),
                exc_info=task.exception(),
            )
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def main() -> None:
    """Entry point for combined scheduler."""
    config = load_config()
    configure_logging(
        config.log.log_level,
        json_format=config.log.log_format.lower() == "json",
    )
    install_exception_hooks("combined-scheduler")
    log_startup_info(
        logger=logger, service_name="Combined scheduler", config=config
    )

    if not config.db.database_url:
        logger.error("DATABASE_URL is required for combined scheduler")
        return

    container = Container(config)
    bot = Bot(token=config.bot.bot_token)

    try:
        asyncio.run(_run_all(config, container, bot))
    finally:
        session = getattr(bot, "session", None)
        if session is not None:
            asyncio.run(session.close())
        asyncio.run(container.dispose())


if __name__ == "__main__":
    main()
