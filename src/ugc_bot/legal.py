"""Compatibility rules for the explicit registration flow."""

from datetime import datetime, timezone
from uuid import UUID

from ugc_bot.config import AppConfig
from ugc_bot.infrastructure.db.legal_evidence import (
    OFFER_VERSION,
    REGISTRATION_VERSION,
    LegalEvidence,
)

ACCEPT_OFFER_LABEL = "Принять оферту и перейти к оплате"


def explicit_for(
    config: AppConfig | None, country: str | None, platform: str = "telegram"
) -> bool:
    # Checkout still uses Telegram's offer and payment flow.
    return platform == "telegram" and explicit_registration_for(
        config, country, platform
    )


def explicit_registration_for(
    config: AppConfig | None, country: str | None, platform: str
) -> bool:
    docs = getattr(config, "docs", None)
    starts_at = getattr(docs, "explicit_consent_from", None)
    return (
        getattr(docs, "explicit_consent", False) is True
        and platform in ("telegram", "max")
        and (country is None or country.lower() == "ru")
        and (starts_at is None or datetime.now(timezone.utc) >= starts_at)
    )


def registration_links(config: AppConfig) -> tuple[str, str]:
    _, privacy, consent = config.docs.get_urls_for_country("ru")
    return (
        privacy or "https://usemycontent.ru/privacy",
        consent or "https://usemycontent.ru/consent",
    )


def offer_link(config: AppConfig) -> str:
    return config.docs.docs_offer_url or "https://usemycontent.ru/offer"


async def offer_required(config, evidence, user_id, country) -> bool:
    return (
        explicit_for(config, country)
        and evidence is not None
        and await evidence.has_registration_record(user_id)
        and not await evidence.has(user_id, "offer", OFFER_VERSION)
    )


async def registration_allowed(
    evidence: LegalEvidence,
    user_id: UUID,
    manager_applications=None,
) -> bool:
    if await evidence.has(user_id, "registration", REGISTRATION_VERSION):
        return True
    if await evidence.has_registration_record(user_id):
        return False
    if await evidence.legacy_confirmed(user_id):
        return True
    return bool(
        manager_applications and await manager_applications.approved(user_id)
    )
