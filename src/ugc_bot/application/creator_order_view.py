"""Read-only workspace shared by Telegram and the Telegram Mini App."""

from dataclasses import dataclass
from uuid import UUID

from ugc_bot.application.creator_offer_cards import (
    https_link,
    offer_contact,
    reward,
    telegram_contact_url,
)
from ugc_bot.application.services.offer_response_service import (
    OfferResponseService,
)
from ugc_bot.application.services.order_service import OrderService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.domain.entities import Order, User
from ugc_bot.domain.enums import OrderType, UserStatus


def creator_order_title(order: Order) -> str:
    fields = order.creator_offer_card or {}
    title = fields.get("title") or fields.get("task") or order.offer_text or ""
    title = " ".join(title.split())
    return title[:80] or f"№ {order.order_id.hex[:8].upper()}"


@dataclass(frozen=True)
class CreatorOrderView:
    title: str
    summary: str
    brief: str
    document: str | None
    product: str | None
    contact: str | None
    contact_label: str
    support: str
    has_work_result: bool = False


async def read_creator_order(
    order_id: UUID,
    viewer: User,
    responses: OfferResponseService,
    orders: OrderService,
    users: UserRoleService,
    locale: str,
    support_contact: str,
) -> CreatorOrderView | None:
    if viewer.status != UserStatus.ACTIVE:
        return None
    response = await responses.dispatch_repo.get_by_order_and_blogger(
        order_id, viewer.user_id
    )
    if not response or not (response.accepted and response.in_offer):
        return None
    order = await orders.get_order(order_id)
    if order is None:
        return None
    card = order.creator_offer_card or {}
    contact = telegram_contact_url(offer_contact(card))
    role = card.get("communication_role")
    # Old direct offers shared this recipient when the response was accepted.
    # A configured card and a queued paid handoff have their own contact policy.
    if order.creator_offer_card is None and (
        order.financial_version is None or order.complimentary
    ):
        recipient = await users.get_user_by_id(
            response.manager_id or order.advertiser_id
        )
        role = "manager" if response.manager_id else "client"
        if recipient:
            contact = telegram_contact_url(recipient.telegram)
            if (
                not contact
                and recipient.telegram_id
                and recipient.telegram_id.isdecimal()
            ):
                contact = f"tg://user?id={recipient.telegram_id}"

    ru = locale.lower().startswith("ru")
    label = {
        "client": ("Написать заказчику", "Message client"),
        "manager": ("Написать менеджеру", "Message manager"),
    }.get(role or "", ("Написать по заказу", "Message about the order"))[not ru]
    format_label = {
        OrderType.STORIES: ("Сторис", "Stories"),
        OrderType.UGC_PLUS_PLACEMENT: ("UGC + размещение", "UGC + placement"),
        OrderType.UGC_ONLY: ("UGC-видео", "UGC video"),
    }[order.order_type][not ru]
    summary = [
        "Отклик принят в подборку" if ru else "Response selected",
        f"{format_label} · {reward(order, ru)}",
    ]
    for name, value in (
        ("Задача" if ru else "Task", card.get("task")),
        (
            "Бартер" if ru else "Barter",
            order.barter_description or card.get("barter"),
        ),
        ("За сторис" if ru else "For a story", card.get("barter_story")),
        ("За рилс" if ru else "For a reel", card.get("barter_reel")),
        ("Срок" if ru else "Deadline", card.get("deadline") or order.deadlines),
        (
            "Использование" if ru else "Usage",
            card.get("usage") or order.content_usage,
        ),
    ):
        if value:
            summary.append(f"{name} · {value}")
    if not contact:
        summary.append(
            "Контакт по заказу пока не указан. Напишите в поддержку UMC."
            if ru
            else "No work contact is listed. Contact UMC support."
        )
    return CreatorOrderView(
        title=creator_order_title(order),
        summary="\n\n".join(summary),
        brief=card.get("brief") or order.offer_text or card.get("task") or "",
        document=https_link(order.brief_link),
        product=https_link(order.product_link),
        contact=contact,
        contact_label=label,
        support=telegram_contact_url(support_contact)
        or "https://t.me/usemycontent",
    )
