"""One outbox notice per reservation or confirmed settlement."""

from dataclasses import dataclass
from uuid import UUID

import aiohttp
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ugc_bot.config import AppConfig
from ugc_bot.domain.entities import OutboxEvent
from ugc_bot.infrastructure.db.repositories.notice_delivery import (
    SqlAlchemyNoticeDeliveryRepository,
)
from ugc_bot.infrastructure.db.repositories.payouts import (
    SqlAlchemyPayoutRepository,
)
from ugc_bot.infrastructure.messenger.notice_receipts import (
    MaxNoticeReceipts,
    TelegramNoticeReceipts,
)


def rub(minor: int) -> str:
    return f"{minor // 100},{minor % 100:02d} ₽"


def payout_button(label: str, action: str, ref: UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"payrub:{action}:{ref.hex}"
                )
            ]
        ]
    )


@dataclass(frozen=True)
class _Confirmation:
    channel: str
    address: str
    address_kind: str
    text: str
    action_url: None = None
    action_label: None = None


@dataclass
class PayoutDelivery:
    config: AppConfig

    async def handle(self, event: OutboxEvent, *, session: object) -> None:
        try:
            ref = UUID(event.aggregate_id)
            view = await SqlAlchemyPayoutRepository(None).view(
                ref, session=session
            )
            if view["state"] != event.payload["state"]:
                return
            if view["state"] == "reserved":
                address = self.config.referral.referral_support_chat_id.strip()
                if not address:
                    raise ValueError
                async with Bot(self.config.bot.bot_token) as bot:
                    await bot.send_message(
                        int(address)
                        if address.lstrip("-").isdigit()
                        else address,
                        f"Заявка №{ref.hex[-8:]} · "
                        f"{rub(view['amount_minor'])}\n"
                        "Реквизиты придут администратору в личный чат.",
                        reply_markup=payout_button(
                            "Взять в работу", "take", ref
                        ),
                    )
                return
            if view["state"] != "paid":
                raise ValueError
            contact = await SqlAlchemyNoticeDeliveryRepository().contact(
                UUID(view["recipient_id"]), session=session
            )
            if (
                not contact
                or not contact.address
                or contact.status not in ("active", "pause")
            ):
                raise ValueError
            message = _Confirmation(
                contact.channel,
                contact.address,
                contact.address_kind,
                f"Выплачено {rub(view['net_minor'])} по заявке "
                f"№{ref.hex[-8:]}.",
            )
            if contact.channel == "max" and self.config.max_bot:
                async with aiohttp.ClientSession() as client:
                    await MaxNoticeReceipts(
                        client, self.config.max_bot.token
                    ).send(message)
            elif contact.channel == "telegram":
                async with Bot(self.config.bot.bot_token) as bot:
                    await TelegramNoticeReceipts(bot).send(message)
            else:
                raise ValueError
        except Exception:
            # Never persist provider responses in outbox errors.
            raise RuntimeError("payout_notice_unavailable") from None
