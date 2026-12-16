"""Public offer and response cards for newly created orders."""

import re
from dataclasses import dataclass
from decimal import Decimal
from html import escape, unescape
from urllib.parse import urlsplit

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind
from ugc_bot.domain.entities import Order
from ugc_bot.domain.enums import OrderType, RejectionReason
from ugc_bot.domain.offer_intake import reserve_notice
from ugc_bot.domain.publication_results import creator_result_deadline

CALLBACK_PREFIX = "offer_card:"
NEUTRAL_COVER = "ugc:neutral-offer-cover"
CAPTION_LIMIT = 1024
PUBLIC_FIELDS = {
    "sender_name": 64,
    "title": 64,
    "task": 200,
    "eligibility": 100,
    "brief": 620,
    "deadline": 106,
    "usage": 106,
    "barter": 100,
    "barter_story": 55,
    "barter_reel": 55,
    "brand": 64,
}
CONTACT_FIELDS = ("contact", "client_contact", "manager_contact")
COMMUNICATION_ROLES = {"client", "manager"}


def offer_contact(card: dict[str, str]) -> str | None:
    """Resolve only the selected role; never expose the other party."""
    role = card.get("communication_role")
    if role:
        return (
            card.get(f"{role}_contact") if role in COMMUNICATION_ROLES else None
        )
    return card.get("contact")


_IDENTIFYING_LINK = re.compile(
    r"@|://|www\.|(?<!\w)[\w-]+\.(?:app|com|net|org|ru|рф|me|io)\b"
    r"|(?<!\d)\+?\d[\d ()-]{8,}\d",
    re.IGNORECASE,
)
_TELEGRAM_HANDLE = re.compile(r"@?([a-zA-Z][a-zA-Z0-9_]{4,31})\Z")


@dataclass(frozen=True)
class OfferCard:
    text: str
    keyboard: Keyboard | None
    callback_feedback: str | None = None
    saved_offer: bool = False


def telegram_contact_url(handle: str | None) -> str | None:
    match = _TELEGRAM_HANDLE.fullmatch((handle or "").strip())
    return f"https://t.me/{match[1]}" if match else None


def https_link(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text or any(char.isspace() for char in text):
        return None
    try:
        url = urlsplit(text if "://" in text else f"https://{text}")
        if (
            url.scheme in ("https", "http")
            and url.hostname
            and "." in url.hostname
            and url.username is None
            and url.port in (None, 80, 443)
        ):
            return url.geturl()
    except ValueError:
        pass
    return None


def validate_public_offer(
    card: dict[str, str], *, ready: bool = False, barter: bool = False
) -> dict[str, str]:
    """Validate only the fields explicitly supplied for publication."""
    result = {}
    for key, limit in PUBLIC_FIELDS.items():
        value = (card.get(key) or "").strip()
        if len(value.encode("utf-16-le")) // 2 > limit:
            raise ValueError(
                f"Поле карточки «{key}» слишком длинное ({limit})."
            )
        if _IDENTIFYING_LINK.search(value):
            raise ValueError("Уберите ссылки и контакты из публичной карточки.")
        if value:
            result[key] = value
    result.update(_validated_contacts(card, ready=ready))
    if card.get("photo") == "approved":
        result["photo"] = "approved"
    required = {"title", "task", "deadline", "usage"}
    if barter and not {"barter_story", "barter_reel"} & result.keys():
        required.add("barter")
    if ready and not required <= result.keys():
        raise ValueError(
            "Заполните заголовок, задачу, срок и использование в карточке "
            "креатора. Для бартера укажите его условия."
        )
    return result


def _validated_contacts(card: dict[str, str], *, ready: bool) -> dict[str, str]:
    result = {}
    for key in CONTACT_FIELDS:
        contact = (card.get(key) or "").strip()
        if contact:
            if telegram_contact_url(contact) is None:
                raise ValueError(
                    "Укажите рабочий Telegram в формате @username."
                )
            result[key] = contact
    role = (card.get("communication_role") or "").strip()
    if role:
        if role not in COMMUNICATION_ROLES:
            raise ValueError("Выберите, кто общается: заказчик или менеджер.")
        result["communication_role"] = role
        selected_contact = offer_contact(result)
        if ready and not selected_contact:
            raise ValueError("Укажите Telegram выбранного ответственного.")
        # Keep older app replicas on the same contact during a rolling release.
        result.pop("contact", None)
        if selected_contact:
            result["contact"] = selected_contact
    return result


_FORMAT = {
    OrderType.UGC_ONLY: ("UGC-видео", "UGC video"),
    OrderType.UGC_PLUS_PLACEMENT: ("Видео + публикация", "Video + placement"),
    OrderType.STORIES: ("Сторис", "Stories"),
}
_REASONS = {
    "price": (
        RejectionReason.LOW_PRICE,
        "💰 Предложить свою цену",
        "💰 Suggest a fee",
    ),
    "format": (
        RejectionReason.WRONG_FORMAT,
        "Формат не подходит",
        "Wrong format",
    ),
    "time": (RejectionReason.NO_TIME, "Нет времени", "No time"),
    "product": (
        RejectionReason.UNINTERESTING_PRODUCT,
        "Не мой продукт",
        "Not a fit",
    ),
    "brand": (
        RejectionReason.ALREADY_WORKING_WITH_BRAND,
        "Уже работаю с брендом",
        "Already working with the brand",
    ),
}
SKIP_REASONS = {code: reason[0] for code, reason in _REASONS.items()}
VIEWS = {"open", "brief", "safe", "confirm", "skip"}
OFFER_CARD_ACTIONS = (
    VIEWS
    | {"done", "full", "s_none"}
    | {f"s_{reason}" for reason in SKIP_REASONS}
)


def _ru(locale: str) -> bool:
    return locale.lower().replace("_", "-").split("-", 1)[0] == "ru"


def reward(order: Order, ru: bool) -> str:
    if order.price <= 0:
        return "Бартер" if ru else "Barter"
    amount = Decimal(str(order.price))
    precision = 0 if amount == amount.to_integral_value() else 2
    number = f"{amount:,.{precision}f}".replace(",", "\u202f")
    if ru:
        number = number.replace(".", ",")
    currency = "₽" if order.currency == "RUB" else order.currency
    return f"{number} {currency}"


def _reward_lines(order: Order, card: dict[str, str], ru: bool) -> str:
    icon = "💰" if order.price > 0 else "🎁"
    extra = ""
    if order.price > 0 and card.get("barter"):
        extra = " + бартер" if ru else " + barter"
    lines = [f"{icon} <b>{escape(reward(order, ru))}{extra}</b>"]
    labels = (
        ("barter_story", "за сторис" if ru else "for a story"),
        ("barter_reel", "за рилс" if ru else "for a reel"),
    )
    breakdown = [
        f"<b>{escape(card[key])}</b> {label}"
        for key, label in labels
        if card.get(key)
    ]
    if order.price > 0 or not breakdown:
        lines[0] += (
            " · "
            + _FORMAT.get(order.order_type, _FORMAT[OrderType.UGC_ONLY])[not ru]
        )
    if breakdown:
        lines.extend(breakdown)
    if card.get("barter"):
        lines.append(escape(card["barter"]))
    return "\n".join(lines)


def _price_prompt(order: Order, ru: bool) -> list[str]:
    currency = "рублях" if order.currency == "RUB" else escape(order.currency)
    if ru:
        hint = (
            f"Укажи больше {escape(reward(order, ru))}."
            if order.price > 0
            else "Например, 1000."
        )
        return [
            f"<b>Напиши сумму в {currency}.</b> {hint}",
            "",
            "Если отправишь цену, ты откажешься от исходных условий. "
            "Если предложение подойдёт, с тобой свяжутся.",
        ]
    hint = (
        f"Enter more than {escape(reward(order, ru))}."
        if order.price > 0
        else "For example, 1000."
    )
    return [
        f"Enter your fee in {escape(order.currency)}. {hint}",
        "",
        "Submitting a fee declines the original terms. "
        "We'll contact you if your proposal works.",
    ]


def _state_content(
    order: Order, card: dict[str, str], view: str, ru: bool
) -> tuple[str, list[str]]:
    title = card["title"]
    if view == "open":
        lines = [
            _reward_lines(order, card, ru),
            "",
            "<b>Что снять</b>" if ru else "<b>What to create</b>",
            escape(card["task"]),
            "",
        ]
        for field, label in (
            ("eligibility", "Кому подойдёт" if ru else "Eligibility"),
            ("deadline", "Срок" if ru else "Deadline"),
            ("usage", "Где используют" if ru else "Use"),
            ("sender_name", "Заказчик" if ru else "Client"),
            ("brand", "Бренд" if ru else "Brand"),
        ):
            if card.get(field):
                lines.append(f"<b>{label}</b> · {escape(card[field])}")
        return title, lines
    if view == "brief":
        return ("Что нужно сделать" if ru else "Brief"), [
            escape(card.get("brief") or card["task"])
        ]
    if view == "s_price":
        return (
            "За какую сумму ты готов выполнить заказ?"
            if ru
            else "What fee would you accept?",
            _price_prompt(order, ru),
        )
    if view == "safe":
        return (
            "Безопасная работа" if ru else "Work safely",
            [_work_rules(order, ru)],
        )
    variants = {
        "confirm": (
            "Подтверди отклик",
            "Подтверждая отклик, ты соглашаешься с условиями. "
            "Заказчик получит твой профиль и доступный контакт.",
            "Confirm your response",
            "Confirm to accept the terms and share your profile and contact.",
        ),
        "skip": (
            "Почему не подходит заказ?",
            "Если дело в оплате, предложи свою цену. "
            "Остальные варианты сразу пропустят заказ.",
            "Why skip?",
            "Suggest a fee or choose another reason to skip this order.",
        ),
        "skipped": ("Оффер пропущен", "", "Offer skipped", ""),
        "reserve": (
            "Ты в листе ожидания",
            "Подборка уже заполнена.",
            "You’re on the waitlist",
            "The current selection is full.",
        ),
        "closed": (
            "Набор завершён",
            "Отклики больше не принимаются.",
            "Applications closed",
            "This order is no longer accepting responses.",
        ),
    }
    headline, detail = variants[view][0:2] if ru else variants[view][2:4]
    if view == "confirm":
        if order.price <= 0:
            headline = (
                "Подтверди отклик на бартер"
                if ru
                else "Confirm barter response"
            )
            detail = (
                "Без денежной оплаты. " if ru else "No cash fee. "
            ) + detail
        if order.offer_reserve_until is not None:
            detail = (
                "Заявка попадёт в резерв. Если потребуется замена, "
                "с тобой свяжутся."
                if ru
                else "Your application will join the reserve. "
                "You may be contacted if a replacement is needed."
            )
        return headline, [_reward_lines(order, card, ru), "", detail]
    return headline, [detail] if detail else []


def _keyboard(order: Order, view: str, ru: bool) -> Keyboard | None:
    def action(label: str, code: str) -> Button:
        return _action(order, label, code)

    apply = action("Откликнуться" if ru else "Respond", "confirm")
    if order.offer_reserve_until is not None:
        apply = action("Встать в резерв" if ru else "Join reserve", "confirm")
    back = action("← К заказу" if ru else "← Back to order", "open")
    brief = action("Подробнее" if ru else "Details", "brief")
    rows = {
        "open": [
            [apply],
            [brief, action("Пропустить" if ru else "Skip", "skip")],
        ],
        "brief": [[apply], [back]],
        "s_price": [[action("← Назад" if ru else "← Back", "skip"), back]],
        "safe": [[back]],
        "confirm": [
            [
                action(
                    "Подтвердить отклик" if ru else "Confirm response", "done"
                )
            ],
            [brief, back],
        ],
        "skip": [
            *[
                [action(labels[1 if ru else 2], f"s_{code}")]
                for code, labels in _REASONS.items()
            ],
            [
                action(
                    "Пропустить без причины" if ru else "Skip without a reason",
                    "s_none",
                )
            ],
            [back],
        ],
    }.get(view)
    return Keyboard(KeyboardKind.INLINE, rows) if rows else None


def creator_offer_fields(order: Order, *, ru: bool) -> dict[str, str]:
    card = order.creator_offer_card or {}
    deadline = creator_result_deadline(order.order_type, order.deadlines, ru=ru)
    return {**card, "deadline": deadline} if deadline else card


def _caption(heading: str, lines: list[str]) -> str:
    return "\n".join([f"<b>{escape(heading)}</b>", "", *lines]).rstrip()


def _fits_caption(text: str) -> bool:
    visible = unescape(text.replace("<b>", "").replace("</b>", ""))
    return len(visible.encode("utf-16-le")) // 2 <= CAPTION_LIMIT


def render_public_offer(
    order: Order, locale: str, view: str = "open"
) -> OfferCard:
    ru = _ru(locale)
    card = validate_public_offer(
        creator_offer_fields(order, ru=ru), ready=True, barter=order.price <= 0
    )
    heading, lines = _state_content(order, card, view, ru)
    notice = ""
    if order.offer_reserve_until is not None and view not in {
        "closed",
        "skipped",
    }:
        notice = "\n\n" + escape(
            reserve_notice(order.offer_reserve_until, locale)
        )
        # A previously valid caption can overflow when the window opens.
        # Move trailing fields intact to Details, keeping reward and task.
        if view in {"open", "brief"}:
            title, overview = (
                (heading, lines)
                if view == "open"
                else _state_content(order, card, "open", ru)
            )
            extra: list[str] = []
            while (
                overview
                and overview[-1]
                and not _fits_caption(_caption(title, overview) + notice)
            ):
                extra.insert(0, overview.pop())
            if view == "brief" and extra:
                lines.extend(["", *extra])
    text = _caption(heading, lines) + notice
    if not _fits_caption(text):
        raise ValueError("Карточка не помещается в одно сообщение Telegram.")
    feedback = heading if view in {"closed", "reserve", "skipped"} else None
    return OfferCard(text, _keyboard(order, view, ru), feedback)


def validate_creator_card_activation(order: Order) -> None:
    """Require a work contact at activation while keeping history readable."""
    render_public_offer(order, "ru")
    if not telegram_contact_url(offer_contact(order.creator_offer_card or {})):
        raise ValueError(
            "Укажите рабочий Telegram ответственного в карточке креатора."
        )


def _action(order: Order, label: str, code: str) -> Button:
    return Button(
        label,
        callback_data=f"{CALLBACK_PREFIX}{code}:{order.order_id}",
        style="primary" if code in {"confirm", "done", "full"} else None,
    )


def render_saved_offer(
    order: Order, locale: str, *, participating: bool = False
) -> OfferCard:
    ru = _ru(locale)
    card = order.creator_offer_card or {}
    contact = telegram_contact_url(offer_contact(card))
    title = "Отклик отправлен" if ru else "Response submitted"
    if participating:
        title = "Вы участвуете" if ru else "Participation confirmed"
    role = card.get("communication_role")
    label = {
        "manager": ("Написать менеджеру", "Message manager"),
        "client": ("Написать заказчику", "Message client"),
    }.get(role or "", ("Написать по заказу", "Message about the order"))[not ru]
    next_step = _work_rules(order, ru)
    rows = [
        [
            _action(
                order,
                "Открыть ТЗ и правила" if ru else "Open brief and rules",
                "full",
            )
        ]
    ]
    if contact:
        next_step += "\n" + (
            "Спишитесь сегодня, чтобы согласовать съёмку."
            if ru
            else "Get in touch today to plan the shoot."
        )
        rows.append([Button(label, url=contact)])
    else:
        next_step += (
            " Проверьте запросы в Direct."
            if ru
            else " Check your Direct message requests."
        )
    body = (
        f"<b>{title}</b>\n\n{escape(card['title'])}\n"
        f"{_reward_lines(order, card, ru)}\n\n{next_step}"
    )
    return OfferCard(
        body, Keyboard(KeyboardKind.INLINE, rows), title, saved_offer=True
    )


def _work_rules(order: Order, ru: bool) -> str:
    if order.price <= 0:
        return (
            "Согласуй формат, срок и получение бартера. "
            "Покажи превью, если требуется согласование."
            if ru
            else "Agree on the format, deadline and barter. "
            "Share a preview if approval is required."
        )
    return (
        "Согласуй условия заранее. Покажи превью с водяным знаком. "
        "Передай финал после оплаты."
        if ru
        else "Agree on the terms first. Share a watermarked preview. "
        "Deliver the final after payment."
    )


def render_full_offer_brief(order: Order, locale: str) -> OfferCard:
    ru = _ru(locale)
    card = creator_offer_fields(order, ru=ru)
    heading = "ТЗ и правила работы" if ru else "Brief and working rules"
    deadline = "Срок" if ru else "Deadline"
    how = "Как работаем" if ru else "How we work"
    body = "\n\n".join(
        [
            f"<b>{heading}</b>",
            escape(card.get("brief") or card["task"]),
            f"<b>{deadline}</b> · {escape(card['deadline'])}",
            f"<b>{how}</b>\n{_work_rules(order, ru)}",
        ]
    )
    rows = [
        [Button(label, url=url)]
        for label, url in (
            (
                "Документ с ТЗ" if ru else "Brief document",
                https_link(order.brief_link),
            ),
            (
                "Материалы" if ru else "Materials",
                https_link(order.product_link),
            ),
        )
        if url
    ]
    rows.append(
        [_action(order, "← К отклику" if ru else "← Back to response", "open")]
    )
    return OfferCard(body, Keyboard(KeyboardKind.INLINE, rows))


def client_contact_links(
    *, profile: str, handle: str | None, locale: str
) -> tuple[tuple[str, str], ...]:
    ru = _ru(locale)
    write = telegram_contact_url(handle)
    links = (
        [("Написать в Telegram" if ru else "Message on Telegram", write)]
        if write
        else []
    )
    links.append(("Открыть Instagram" if ru else "Open Instagram", profile))
    return tuple(links)


def client_contact_text(
    *,
    order_title: str,
    name: str,
    phone: str | None,
    locale: str,
    barter: bool = False,
) -> str:
    ru = _ru(locale)
    lines = [
        "Новый отклик" if ru else "New response",
        order_title,
        "",
        name or ("Креатор" if ru else "Creator"),
    ]
    if phone:
        lines.append(("Телефон" if ru else "Phone") + " · " + phone)
    if barter:
        lines.extend(
            [
                "",
                "Напишите креатору, чтобы согласовать съёмку и условия бартера."
                if ru
                else "Agree on the shoot and barter terms with the creator.",
            ]
        )
        return "\n".join(lines)
    lines.extend(
        [
            "",
            "Напишите креатору, чтобы согласовать съёмку."
            if ru
            else "Message the creator to agree on the shoot.",
            "Оплачивайте после просмотра превью с водяным знаком."
            if ru
            else "Pay after reviewing the watermarked preview.",
        ]
    )
    return "\n".join(lines)
