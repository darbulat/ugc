"""Read-only creator workspace shared by both bots and Mini Apps."""

from dataclasses import dataclass
from uuid import UUID

from ugc_bot.application.creator_offer_cards import (
    creator_offer_fields,
    https_link,
    offer_contact,
    reward,
    telegram_contact_url,
)
from ugc_bot.application.ports import OfferDispatchRepository
from ugc_bot.application.services.offer_response_service import (
    OfferResponseService,
)
from ugc_bot.application.services.order_service import OrderService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.domain.entities import OfferDispatch, Order, User
from ugc_bot.domain.enums import OrderType, UserStatus


async def accessible_creator_orders(
    repo: OfferDispatchRepository,
    creator_id: UUID,
    responses: list[OfferDispatch],
) -> set[UUID]:
    """Keep selection separate from a confirmed, non-billable introduction."""
    selected = {r.order_id for r in responses if r.accepted and r.in_offer}
    reserve = {r.order_id for r in responses if r.accepted and not r.in_offer}
    if reserve:
        selected.update(await repo.sent_reserve_order_ids(creator_id, reserve))
    return selected


async def creator_order_pairs(
    creator_id: UUID, responses: OfferResponseService, orders: OrderService
) -> list[tuple[Order, OfferDispatch]]:
    rows = await responses.list_by_blogger(creator_id)
    if not rows:
        return []
    visible = await accessible_creator_orders(
        responses.dispatch_repo, creator_id, rows
    )
    pairs = []
    for row in sorted(
        rows,
        key=lambda r: (r.updated_at or r.created_at, r.created_at),
        reverse=True,
    ):
        if not row.accepted or row.order_id not in visible:
            continue
        visible.remove(row.order_id)
        order = await orders.get_order(row.order_id)
        if order is not None:
            pairs.append((order, row))
    return pairs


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
    if not response or order_id not in await accessible_creator_orders(
        responses.dispatch_repo, viewer.user_id, [response]
    ):
        return None
    order = await orders.get_order(order_id)
    if order is None:
        return None
    ru = locale.lower().startswith("ru")
    card = creator_offer_fields(order, ru=ru)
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
