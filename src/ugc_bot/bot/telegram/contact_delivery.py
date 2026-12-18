"""Bounded retries and duty alerts for contact checks only."""

import asyncio
import logging
from datetime import timedelta
from urllib.parse import urlsplit

from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import func, select, update

from ugc_bot.application.services.business_order_card import order_card_url
from ugc_bot.domain.order_display import public_order_number
from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS
from ugc_bot.infrastructure.db.models import UserModel
from ugc_bot.infrastructure.db.repositories.invite_handoff import (
    public_telegram,
)

logger = logging.getLogger(__name__)


async def _send(bot, chat, text, markup, config=None):
    try:
        if isinstance(chat, tuple):
            from ugc_bot.bot.max.work_results import send_contact

            await send_contact(config, chat[1], text, markup)
            return None, None
        sent = await asyncio.wait_for(
            bot.send_message(
                chat_id=chat, text=text, reply_markup=markup, parse_mode=None
            ),
            timeout=45,
        )
        if sent.chat.id != chat:
            return "UnexpectedChat", None
    except Exception as exc:
        # Never persist provider response bodies, chat addresses or tokens.
        reason = type(exc).__name__[:64]
        logger.warning("Contact notice unconfirmed: %s", reason)
        if isinstance(exc, TelegramRetryAfter):
            return reason, exc.retry_after
        if isinstance(
            exc,
            (
                TelegramNetworkError,
                TelegramServerError,
                TimeoutError,
                ConnectionError,
            ),
        ):
            return reason, 0
        return reason, None
    return None, None


async def send_attempt(
    service, bot, case_id, kind, attempt, chat, text, markup
):
    error, delay = await _send(
        bot, chat, text, markup, getattr(service, "config", None)
    )
    async with service.transactions.transaction() as db:
        now = service.clock.now()
        values = dict(sending=False, retry_at=None)
        if error is None:
            values["sent_at"] = now
        else:
            values["errors"] = func.coalesce(JOBS.c.errors, "") + error + " "
            if delay is not None and attempt < 3:
                values["retry_at"] = now + timedelta(
                    seconds=max(delay, 60 if attempt == 1 else 300)
                )
            else:
                values["alert_at"] = now
        await db.execute(
            update(JOBS)
            .where(
                JOBS.c.case_id == case_id,
                JOBS.c.kind == kind,
                JOBS.c.attempts == attempt,
                JOBS.c.sending.is_(True),
            )
            .values(**values)
        )


async def _claim_alert(service, duty_id, admin_url):
    async with service.transactions.transaction() as db:
        now = service.clock.now()
        job = (
            (
                await db.execute(
                    select(
                        JOBS,
                        CASES.c.order_id,
                        CASES.c.creator_id,
                        CASES.c.outcome,
                        CASES.c.creator_answer,
                        CASES.c.early_no_at,
                    )
                    .join(CASES, CASES.c.id == JOBS.c.case_id)
                    .where(
                        JOBS.c.alert_at <= now,
                        JOBS.c.alert_sent_at.is_(None),
                        JOBS.c.sent_at.is_(None),
                    )
                    .order_by(JOBS.c.alert_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .first()
        )
        if not job:
            return None
        kind = job["kind"]
        target = update(JOBS).where(
            JOBS.c.case_id == job["case_id"], JOBS.c.kind == kind
        )
        if (
            (job["outcome"] and kind != "refused")
            or (kind == "warn" and job["creator_answer"])
            or (kind == "early" and job["early_no_at"])
        ):
            await db.execute(target.values(alert_at=None))
            return ()
        user = await db.get(UserModel, duty_id)
        if (
            not user
            or not user.admin
            or user.status != "active"
            or not (user.telegram_id or "").isdigit()
        ):
            logger.error("Contact check duty recipient unavailable")
            await db.execute(
                target.values(alert_at=now + timedelta(minutes=30))
            )
            return ()
        attempt = job["alert_attempts"] + 1
        await db.execute(
            target.values(
                alert_attempts=attempt,
                alert_at=now + timedelta(minutes=5) if attempt < 3 else None,
            )
        )
        creator = await db.get(UserModel, job["creator_id"])
        handle = public_telegram(creator.telegram) if creator else None
        topic = {
            "warn": "предупреждение блогеру",
            "early": "первый вопрос заказчику",
            "final": "повторный вопрос заказчику",
            "refused": "отказ блогера",
        }[kind]
        text = (
            f"⚠️ «Не отвечает» · {public_order_number(job['order_id'])} "
            f"{handle or ''}\n"
            f"Telegram не подтвердил отправку ({topic}). "
            f"Попыток — {job['attempts']}. "
            f"Причина — {job['errors'].split()[-1]}. Проверьте связь вручную."
        )
        base = order_card_url(admin_url.strip().rstrip("/"))
        if base and urlsplit(base).scheme == "https":
            if not urlsplit(base).path:
                base += "/admin"
            text += f"\n{base}/orders/{job['order_id']}"
        return job["case_id"], kind, attempt, int(user.telegram_id), text


async def send_alerts(service, bot, duty_id, admin_url):
    for _ in range(10):
        alert = await _claim_alert(service, duty_id, admin_url)
        if alert is None:
            break
        if not alert:
            continue
        case_id, kind, attempt, chat, text = alert
        error, delay = await _send(bot, chat, text, None)
        async with service.transactions.transaction() as db:
            now = service.clock.now()
            if error is None:
                values = dict(alert_at=None, alert_sent_at=now)
            elif attempt < 3 and delay is not None:
                values = dict(alert_at=now + timedelta(seconds=max(300, delay)))
            else:
                logger.error("Contact check duty alert unconfirmed: %s", error)
                values = dict(alert_at=None)
            await db.execute(
                update(JOBS)
                .where(
                    JOBS.c.case_id == case_id,
                    JOBS.c.kind == kind,
                    JOBS.c.alert_attempts == attempt,
                )
                .values(**values)
            )
