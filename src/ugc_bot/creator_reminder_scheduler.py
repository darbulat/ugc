"""Daily registration reminders. Running this module directly only previews."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Bot
from sqlalchemy import text

from ugc_bot.application.bot_texts_defaults import DEFAULT_TEXTS
from ugc_bot.application.notice_delivery_ports import (
    CreatorReminderCard,
    DeliveryFailure,
    NoticeReceiptTransport,
    ReceiptCallback,
)
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_BLOGGER_RESUME,
    CALLBACK_PROFILE_CONFIRM_INSTAGRAM,
    CALLBACK_ROLE_CREATOR,
    CALLBACK_SUPPORT,
    build_support_telegram_url,
)
from ugc_bot.config import AppConfig, load_config
from ugc_bot.container import Container
from ugc_bot.infrastructure.db.reminder_coordination import MOSCOW
from ugc_bot.infrastructure.db.repositories import creator_reminders as repo
from ugc_bot.infrastructure.db.session import SessionTransactionManager
from ugc_bot.infrastructure.messenger.notice_receipts import (
    MaxNoticeReceipts,
    RoutedNoticeReceipts,
    TelegramNoticeReceipts,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReminderMessage:
    channel: str
    address: str
    text: str
    card: CreatorReminderCard
    action_url: str | None = None
    action_label: str | None = None
    address_kind: str = "chat_id"


def message_for(item: repo.Reservation, config: AppConfig) -> ReminderMessage:
    texts = DEFAULT_TEXTS.get(item.locale) or DEFAULT_TEXTS["ru"]
    heading = texts[
        "msg_creator_reminder_last"
        if item.second
        else "msg_creator_reminder_first"
    ]
    if item.start_profile:
        heading = texts["msg_creator_reminder_last"] if item.second else ""
        body = texts["msg_creator_reminder_start"]
        primary = ReceiptCallback(
            texts["btn_create_profile"], CALLBACK_ROLE_CREATOR
        )
    elif item.instagram:
        body = texts["msg_creator_reminder_instagram"]
        primary = ReceiptCallback(
            texts["btn_confirm_instagram"], CALLBACK_PROFILE_CONFIRM_INSTAGRAM
        )
    else:
        body = texts["msg_creator_reminder_terms"]
        primary = ReceiptCallback(
            texts["btn_creator_review_terms"], CALLBACK_BLOGGER_RESUME
        )

    title = " ".join((item.title or "").split())[:100]
    if title:
        heading = f"«{title}»\n{heading}".strip()
    callbacks: tuple[ReceiptCallback, ...] = (primary,)
    support_url = None
    support = texts.get("btn_support_write", texts["btn_support"])
    if item.channel == "telegram":
        support_url = build_support_telegram_url(
            config.market.support_contact.strip() or "@usemycontent"
        )
    else:
        chat = bool(config.market.support_chat_id.strip())
        callbacks += (
            ReceiptCallback(
                support if chat else texts["btn_support"],
                "support:chat" if chat else CALLBACK_SUPPORT,
            ),
        )
    return ReminderMessage(
        item.channel,
        item.address,
        f"{heading}\n\n{body}".strip(),
        CreatorReminderCard(callbacks=callbacks),
        support_url,
        support if support_url else None,
    )


def _max_enabled(config: AppConfig) -> bool:
    return bool(config.max_bot and config.max_bot.token.strip())


async def deliver(
    item: repo.Reservation,
    config: AppConfig,
    transport: NoticeReceiptTransport,
) -> tuple[str, int]:
    try:
        receipt = await transport.send(message_for(item, config))
    except DeliveryFailure as exc:
        return (
            "unknown" if exc.uncertain else "rejected"
        ), exc.retry_after_seconds or 0
    except Exception:
        return "unknown", 0
    if receipt.channel != item.channel or not receipt.reference.strip():
        return "unknown", 0
    return "accepted", 0


async def run_once(
    config: AppConfig,
    transactions: SessionTransactionManager,
    transport: NoticeReceiptTransport,
) -> None:
    if not config.role_reminder.creator_registration_reminders_enabled:
        return
    enabled_max = _max_enabled(config)
    async with transactions.transaction() as db:
        rows = await repo.candidates(
            db,
            datetime.now(timezone.utc),
            enabled_max,
            config.role_reminder.creator_registration_reminders_pilot,
        )
    for row in rows:
        now = datetime.now(timezone.utc)
        if not 10 <= now.astimezone(MOSCOW).hour < 20:
            break
        async with transactions.transaction() as db:
            item = await repo.reserve(db, row.user_id, now, enabled_max)
        if item is None:
            continue
        # A crash or uncertain receipt consumes this slot. Never replay it.
        outcome, delay = await deliver(item, config, transport)
        async with transactions.transaction() as db:
            await repo.finish(db, item, outcome)
        if outcome != "accepted":
            logger.warning("Creator reminder %s: %s", item.channel, outcome)
        await asyncio.sleep(max(0.4, delay))


async def run_enabled(
    config: AppConfig, container: Container, bot: Bot
) -> None:
    transactions = container.transaction_manager
    if transactions is None:
        return
    async with aiohttp.ClientSession() as session:
        transports: dict[str, NoticeReceiptTransport] = {
            "telegram": TelegramNoticeReceipts(bot, use_web_app=False)
        }
        if _max_enabled(config) and config.max_bot:
            transports["max"] = MaxNoticeReceipts(session, config.max_bot.token)
        transport = RoutedNoticeReceipts(transports)
        while True:
            now = datetime.now(MOSCOW)
            if 10 <= now.hour < 20:
                try:
                    await run_once(config, transactions, transport)
                except Exception as exc:
                    logger.error(
                        "Creator reminder batch failed: %s", type(exc).__name__
                    )
            now = datetime.now(MOSCOW)
            next_run = now.replace(hour=10, minute=0, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)
            await asyncio.sleep((next_run - now).total_seconds())


async def preview(config: AppConfig) -> dict[str, int]:
    container = Container(config)
    try:
        transactions = container.transaction_manager
        if transactions is None:
            raise RuntimeError("Database unavailable")
        async with transactions.transaction() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            rows = await repo.candidates(
                db,
                datetime.now(timezone.utc),
                _max_enabled(config),
                config.role_reminder.creator_registration_reminders_pilot,
            )
            return {
                "eligible": len(rows),
                "instagram": sum(row.instagram for row in rows),
                "terms": sum(not row.instagram for row in rows),
                "second": sum(row.second for row in rows),
                "max": sum(row.channel == "max" for row in rows),
            }
    finally:
        await container.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(preview(load_config()))))
