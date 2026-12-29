"""First account entry. Never persist free-form payloads or link identities."""

from ugc_bot.domain.creator_invites import invite_id
from ugc_bot.domain.enums import MessengerType

START_DESTINATIONS = frozenset({"business", "blogger", "manager", "partner"})
# Public tags already used by the entry bots, plus direct campaign links.
CAMPAIGNS = frozenset(
    [
        "src_bloggers_ru",
        "src_creator_jobs",
        "src_ugc_creators",
        "src_blogger_ads",
        "src_find_bloggers_ru",
        "src_content_factory",
        "src_community_ru",
        "src_brand_selection",
        "src_bloggers_cis",
        "src_umc_general",
        "src_ugc_content",
        "src_creator_orders",
        "src_site",
        "src_instagram",
        "src_telegram",
        "src_max",
        "src_vk",
        "src_youtube",
    ]
)
_LABELS = {
    "bot": "Бот без метки",
    "miniapp": "Mini App без метки",
    "blogger": "Ссылка для креаторов",
    "business": "Ссылка для заказчиков",
    "manager": "Ссылка для менеджеров",
    "partner": "Партнёрская ссылка",
    "referral": "Реферальная ссылка",
    "invite": "Приглашение в заказ",
    "offer": "Ссылка на заказ",
    "author": "Персональная ссылка на заказ",
    "other": "Прочая ссылка",
}


def start_source(text: str | None, *, referral: bool) -> str:
    """Classify a start link, independently of eligibility or role selection."""
    if referral:
        return "referral"
    parts = (text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        return "bot"
    arg = parts[1]
    if arg in CAMPAIGNS or arg in START_DESTINATIONS:
        return arg
    if arg.startswith("oi_"):
        try:
            invite_id(arg)
        except ValueError:
            return "other"
        return "invite"
    return "other"


def source_key(platform: MessengerType, source: str) -> str:
    if source not in CAMPAIGNS and source not in _LABELS:
        source = "other"
    return f"{platform.value}:{source}"


def source_label(key: str | None) -> str:
    platform, _, source = (key or "").partition(":")
    name = {"telegram": "Telegram", "max": "MAX", "whatsapp": "WhatsApp"}.get(
        platform
    )
    if not name:
        return "Источник неизвестен"
    label = (
        source if source in CAMPAIGNS else _LABELS.get(source, "Прочая ссылка")
    )
    return f"{name} · {label}"
