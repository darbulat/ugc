"""Service for recording referral income entries."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID, uuid4

from ugc_bot.application.ports import (
    ContactPricingRepository,
    PaymentRepository,
    ReferralIncomeEntryRepository,
    UserReferralBindingRepository,
    UserRepository,
)
from ugc_bot.application.services.referral_commission import resolve_rate
from ugc_bot.domain.entities import Order, ReferralIncomeEntry
from ugc_bot.domain.enums import OrderStatus, PaymentStatus, ReferralIncomeType

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ReferralIncomeRecorder:
    """Record referral income entries for creators and advertisers."""

    user_referral_binding_repo: UserReferralBindingRepository
    user_repo: UserRepository
    referral_income_entry_repo: ReferralIncomeEntryRepository
    contact_pricing_repo: ContactPricingRepository
    payment_repo: PaymentRepository

    async def record_creator_referral_income(
        self,
        order: Order,
        creator_id: UUID,
        advertiser_country_code: str,
        session: object | None = None,
    ) -> None:
        """Record referral income for a creator's referrer (if any)."""
        await self._record(
            order,
            creator_id,
            ReferralIncomeType.CREATOR,
            advertiser_country_code,
            session=session,
        )

    async def record_advertiser_referral_income(
        self,
        order: Order,
        advertiser_id: UUID,
        advertiser_country_code: str,
        session: object | None = None,
    ) -> None:
        """Record referral income for an advertiser's referrer."""
        await self._record(
            order,
            advertiser_id,
            ReferralIncomeType.ADVERTISER,
            advertiser_country_code,
            session=session,
        )

    async def _record(
        self,
        order: Order,
        referred_id: UUID,
        income_type: ReferralIncomeType,
        advertiser_country_code: str,
        *,
        session: object | None,
    ) -> None:
        """Both legacy sides share eligibility, deduplication and rounding."""
        if (
            order.financial_version is not None
            or order.legacy_referrals_archived
            or order.status != OrderStatus.CLOSED
            or order.completed_at is None
        ):
            return
        binding = await self.user_referral_binding_repo.get_by_referred_user(
            referred_id, session=session
        )
        if (
            binding is None
            or binding.created_at > order.completed_at
            or binding.referrer_user_id == binding.referred_user_id
        ):
            return

        already_recorded = await self.referral_income_entry_repo.has_accrual(
            order.order_id,
            referred_id,
            income_type,
            session=session,
        )
        if already_recorded:
            return

        country = advertiser_country_code.lower()
        pricing = await self.contact_pricing_repo.get_by_bloggers_count(
            order.bloggers_needed,
            country_code=country,
            session=session,
        )
        if pricing is None:
            logger.warning(
                "No pricing for bloggers_needed=%d country=%s",
                order.bloggers_needed,
                advertiser_country_code,
            )
            return

        payment = await self.payment_repo.get_by_order(
            order.order_id, session=session
        )
        if payment is None or payment.status != PaymentStatus.PAID:
            logger.warning(
                "No paid payment for order_id=%s (%s referral skipped)",
                order.order_id,
                income_type,
            )
            return

        referred = await self.user_repo.get_by_id(referred_id, session=session)
        if referred is None:
            return

        referrer = await self.user_repo.get_by_id(
            binding.referrer_user_id, session=session
        )
        if referrer is None:
            logger.warning(
                "Missing referrer for %s referral",
                income_type,
            )
            return

        platform_revenue = Decimal(str(payment.amount))
        if income_type == ReferralIncomeType.CREATOR:
            if order.bloggers_needed <= 0:
                return
            platform_revenue /= order.bloggers_needed
        rate = resolve_rate(referred, order, referrer=referrer)
        commission = (platform_revenue * rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        entry = ReferralIncomeEntry(
            entry_id=uuid4(),
            referrer_user_id=binding.referrer_user_id,
            referred_user_id=referred_id,
            order_id=order.order_id,
            income_type=income_type,
            currency=pricing.currency,
            platform_revenue=platform_revenue,
            commission_rate=rate,
            commission_amount=commission,
            created_at=datetime.now(timezone.utc),
        )
        await self.referral_income_entry_repo.save(entry, session=session)
