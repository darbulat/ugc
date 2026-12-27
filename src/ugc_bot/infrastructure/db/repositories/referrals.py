"""SQLAlchemy referral repositories and income loader."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional, Tuple
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ugc_bot.application.ports import (
    PayoutRequestRepository,
    ReferralIncomeEntryRepository,
    UserReferralBindingRepository,
    UserReferralPendingRepository,
)
from ugc_bot.domain.entities import (
    MissingReferralIncome,
    PayoutRequest,
    ReferralIncomeEntry,
    ReferralOrderIncomeRow,
    UserReferralBinding,
    UserReferralPending,
)
from ugc_bot.domain.enums import (
    InteractionStatus,
    OrderStatus,
    PaymentStatus,
    PayoutRequestStatus,
)
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel,
    BloggerProfileModel,
    FinancialObligationModel,
    InteractionModel,
    OfferDispatchModel,
    OrderModel,
    PaymentModel,
    PayoutRequestModel,
    ReferralIncomeEntryModel,
    UserModel,
    UserReferralBindingModel,
    UserReferralPendingModel,
)
from ugc_bot.infrastructure.db.partner_admin_models import BINDING_CORRECTIONS
from ugc_bot.infrastructure.db.repositories._shared import _resolve_session
from ugc_bot.infrastructure.db.repositories.legacy_financial_guards import (
    SqlAlchemyLegacyFinancialGuardRepository,
)

# A correction preserves the original binding date, but changes the payee.
_ELIGIBLE_LEGACY_ORDER = and_(
    OrderModel.status == OrderStatus.CLOSED,
    OrderModel.financial_version.is_(None),
    OrderModel.legacy_referrals_archived.is_(False),
    UserReferralBindingModel.created_at <= OrderModel.completed_at,
    ~select(BINDING_CORRECTIONS.c.correction_id)
    .where(
        BINDING_CORRECTIONS.c.referred_id
        == UserReferralBindingModel.referred_user_id,
        BINDING_CORRECTIONS.c.corrected_at > OrderModel.completed_at,
    )
    .exists(),
)

_DIRECT_REFERRAL = (
    UserReferralBindingModel.referrer_user_id
    != UserReferralBindingModel.referred_user_id
)


@dataclass(slots=True)
class SqlAlchemyUserReferralBindingRepository(UserReferralBindingRepository):
    """SQLAlchemy-backed user referral binding repository."""

    session_factory: async_sessionmaker[AsyncSession]

    async def save(
        self,
        binding: UserReferralBinding,
        session: object | None = None,
    ) -> None:
        """Do not replace an earlier partner or change the binding date."""
        if binding.referrer_user_id == binding.referred_user_id:
            raise ValueError("self_referral_forbidden")
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            await db_session.execute(
                pg_insert(UserReferralBindingModel)
                .values(
                    referrer_user_id=binding.referrer_user_id,
                    referred_user_id=binding.referred_user_id,
                    created_at=binding.created_at,
                )
                .on_conflict_do_nothing(index_elements=["referred_user_id"])
            )

    async def get_by_referred_user(
        self, referred_user_id: UUID, session: object | None = None
    ) -> Optional[UserReferralBinding]:
        """Fetch binding by referred user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(UserReferralBindingModel).where(
                    UserReferralBindingModel.referred_user_id
                    == referred_user_id
                )
            )
            result = exec_result.scalar_one_or_none()
            return _to_user_referral_binding_entity(result) if result else None

    async def list_by_referrer(
        self,
        referrer_user_id: UUID,
        offset: int = 0,
        limit: int = 10,
        session: object | None = None,
    ) -> Iterable[UserReferralBinding]:
        """List bindings by referrer user ID with pagination."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(UserReferralBindingModel)
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                )
                .order_by(UserReferralBindingModel.created_at)
                .offset(offset)
                .limit(limit)
            )
            return [
                _to_user_referral_binding_entity(m)
                for m in exec_result.scalars().all()
            ]

    async def count_by_referrer(
        self, referrer_user_id: UUID, session: object | None = None
    ) -> int:
        """Count bindings by referrer user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(func.count())
                .select_from(UserReferralBindingModel)
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                )
            )
            return int(exec_result.scalar_one() or 0)

    async def save_or_get_existing(  # pragma: no cover – needs real DB
        self,
        binding: UserReferralBinding,
        session: object | None = None,
    ) -> tuple[UserReferralBinding, bool]:
        """Save binding using SAVEPOINT; return existing on conflict."""
        if binding.referrer_user_id == binding.referred_user_id:
            raise ValueError("self_referral_forbidden")
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            try:
                async with db_session.begin_nested():
                    model = UserReferralBindingModel(
                        referrer_user_id=binding.referrer_user_id,
                        referred_user_id=binding.referred_user_id,
                        created_at=binding.created_at,
                    )
                    db_session.add(model)
                return binding, True
            except IntegrityError:
                exec_result = await db_session.execute(
                    select(UserReferralBindingModel).where(
                        UserReferralBindingModel.referred_user_id
                        == binding.referred_user_id
                    )
                )
                result = exec_result.scalar_one_or_none()
                if result is None:
                    raise
                return _to_user_referral_binding_entity(result), False


def open_referral_invite():
    """Keep historical overlaps and late invitations out of the active queue."""
    pending = UserReferralPendingModel
    binding = UserReferralBindingModel
    return and_(
        pending.user_id != pending.referrer_user_id,
        ~select(binding.referred_user_id)
        .where(binding.referred_user_id == pending.user_id)
        .exists(),
        ~select(BloggerProfileModel.user_id)
        .where(
            BloggerProfileModel.user_id == pending.user_id,
            BloggerProfileModel.created_at < pending.created_at,
        )
        .exists(),
        ~select(AdvertiserProfileModel.user_id)
        .where(
            AdvertiserProfileModel.user_id == pending.user_id,
            AdvertiserProfileModel.created_at < pending.created_at,
        )
        .exists(),
    )


@dataclass(slots=True)
class SqlAlchemyUserReferralPendingRepository(UserReferralPendingRepository):
    """SQLAlchemy-backed user referral pending repository."""

    session_factory: async_sessionmaker[AsyncSession]

    async def save(
        self,
        pending: UserReferralPending,
        session: object | None = None,
    ) -> None:
        """Keep the first invite even when links arrive concurrently."""
        if pending.referrer_user_id == pending.user_id:
            raise ValueError("self_referral_forbidden")
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            # Registration locks the same user before writing the profile.
            await db_session.execute(
                select(UserModel.user_id)
                .where(UserModel.user_id == pending.user_id)
                .with_for_update(key_share=True)
            )
            unavailable = select(
                or_(
                    select(UserReferralPendingModel.user_id)
                    .where(UserReferralPendingModel.user_id == pending.user_id)
                    .exists(),
                    select(UserReferralBindingModel.referred_user_id)
                    .where(
                        UserReferralBindingModel.referred_user_id
                        == pending.user_id
                    )
                    .exists(),
                    select(AdvertiserProfileModel.user_id)
                    .where(AdvertiserProfileModel.user_id == pending.user_id)
                    .exists(),
                    select(BloggerProfileModel.user_id)
                    .where(BloggerProfileModel.user_id == pending.user_id)
                    .exists(),
                )
            )
            if (await db_session.execute(unavailable)).scalar_one_or_none():
                return
            await db_session.execute(
                pg_insert(UserReferralPendingModel)
                .values(
                    user_id=pending.user_id,
                    referrer_user_id=pending.referrer_user_id,
                    created_at=pending.created_at,
                )
                .on_conflict_do_nothing()
            )

    async def get_by_user(
        self, user_id: UUID, session: object | None = None
    ) -> Optional[UserReferralPending]:
        """Fetch pending referral by user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(UserReferralPendingModel)
                .where(
                    UserReferralPendingModel.user_id == user_id,
                    open_referral_invite(),
                )
                .order_by(
                    UserReferralPendingModel.created_at,
                    UserReferralPendingModel.referrer_user_id,
                )
                .limit(1)
            )
            result = exec_result.scalar_one_or_none()
            return _to_user_referral_pending_entity(result) if result else None

    async def delete_by_user(
        self, user_id: UUID, session: object | None = None
    ) -> None:
        """Delete pending referral by user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            await db_session.execute(
                delete(UserReferralPendingModel).where(
                    UserReferralPendingModel.user_id == user_id
                )
            )

    async def list_by_referrer(
        self,
        referrer_user_id: UUID,
        offset: int = 0,
        limit: int = 100,
        session: object | None = None,
    ) -> Iterable[UserReferralPending]:
        """List pending referrals by referrer user ID with pagination."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(UserReferralPendingModel)
                .where(
                    UserReferralPendingModel.referrer_user_id
                    == referrer_user_id,
                    open_referral_invite(),
                )
                .order_by(UserReferralPendingModel.created_at)
                .offset(offset)
                .limit(limit)
            )
            return [
                _to_user_referral_pending_entity(m)
                for m in exec_result.scalars().all()
            ]

    async def count_by_referrer(
        self, referrer_user_id: UUID, session: object | None = None
    ) -> int:
        """Count pending referrals by referrer user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(func.count())
                .select_from(UserReferralPendingModel)
                .where(
                    UserReferralPendingModel.referrer_user_id
                    == referrer_user_id,
                    open_referral_invite(),
                )
            )
            return int(exec_result.scalar_one() or 0)


@dataclass(slots=True)
class SqlAlchemyPayoutRequestRepository(PayoutRequestRepository):
    """SQLAlchemy-backed payout request repository."""

    session_factory: async_sessionmaker[AsyncSession]

    async def save(
        self,
        request: PayoutRequest,
        session: object | None = None,
    ) -> None:
        """Persist payout request."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            if request.status in (
                PayoutRequestStatus.PENDING,
                PayoutRequestStatus.PAID,
            ):
                await SqlAlchemyLegacyFinancialGuardRepository(
                    self.session_factory
                ).assert_payout_allowed(
                    request.user_id, request.currency, session=db_session
                )
            model = _to_payout_request_model(request)
            db_session.add(model)

    async def get_by_id(
        self, request_id: UUID, session: object | None = None
    ) -> Optional[PayoutRequest]:
        """Fetch payout request by ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(PayoutRequestModel).where(
                    PayoutRequestModel.request_id == request_id,
                    PayoutRequestModel.payout_protocol.is_(None),
                )
            )
            result = exec_result.scalar_one_or_none()
            return _to_payout_request_entity(result) if result else None

    async def update_status(
        self,
        request_id: UUID,
        status: PayoutRequestStatus,
        session: object | None = None,
    ) -> bool:
        """Update payout request status. Returns True if row was updated."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            conditions = [
                PayoutRequestModel.request_id == request_id,
                PayoutRequestModel.payout_protocol.is_(None),
            ]
            if status == PayoutRequestStatus.PAID:
                request = await db_session.get(PayoutRequestModel, request_id)
                if (
                    request is None
                    or request.payout_protocol is not None
                    or request.status != PayoutRequestStatus.PENDING
                ):
                    return False
                await SqlAlchemyLegacyFinancialGuardRepository(
                    self.session_factory
                ).assert_payout_allowed(
                    request.user_id, request.currency, session=db_session
                )
                conditions.append(
                    PayoutRequestModel.status == PayoutRequestStatus.PENDING
                )
            result = await db_session.execute(
                update(PayoutRequestModel)
                .where(*conditions)
                .values(status=status)
            )
            return result.rowcount > 0  # type: ignore[attr-defined]

    async def list_by_user(
        self, user_id: UUID, session: object | None = None
    ) -> Iterable[PayoutRequest]:
        """List payout requests by user ID."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(PayoutRequestModel).where(
                    PayoutRequestModel.user_id == user_id,
                    PayoutRequestModel.payout_protocol.is_(None),
                )
            )
            return [
                _to_payout_request_entity(m)
                for m in exec_result.scalars().all()
            ]

    async def list_by_user_ids(
        self,
        user_ids: List[UUID],
        session: object | None = None,
    ) -> Iterable[PayoutRequest]:
        """List payout requests for given user IDs in one query."""
        if not user_ids:
            return []
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            exec_result = await db_session.execute(
                select(PayoutRequestModel).where(
                    PayoutRequestModel.user_id.in_(user_ids),
                    PayoutRequestModel.payout_protocol.is_(None),
                )
            )
            return [
                _to_payout_request_entity(m)
                for m in exec_result.scalars().all()
            ]

    async def get_paid_totals_by_currency(
        self, user_id: UUID, session: object | None = None
    ) -> dict[str, Decimal]:
        """Return {currency: sum_of_paid_amounts} for user."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    PayoutRequestModel.currency,
                    func.coalesce(func.sum(PayoutRequestModel.amount), 0),
                )
                .where(
                    PayoutRequestModel.user_id == user_id,
                    PayoutRequestModel.payout_protocol.is_(None),
                    PayoutRequestModel.status == PayoutRequestStatus.PAID,
                )
                .group_by(PayoutRequestModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: Decimal(str(row[1])) for row in result.all()}

    async def get_pending_totals_by_currency(
        self, user_id: UUID, session: object | None = None
    ) -> dict[str, Decimal]:
        """Return {currency: sum_of_pending_amounts} for user."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    PayoutRequestModel.currency,
                    func.coalesce(func.sum(PayoutRequestModel.amount), 0),
                )
                .where(
                    PayoutRequestModel.user_id == user_id,
                    PayoutRequestModel.payout_protocol.is_(None),
                    PayoutRequestModel.status == PayoutRequestStatus.PENDING,
                )
                .group_by(PayoutRequestModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: Decimal(str(row[1])) for row in result.all()}

    async def has_request_today_by_currency(
        self, user_id: UUID, session: object | None = None
    ) -> dict[str, bool]:
        """Return {currency: True} for currencies with a request today."""
        from datetime import datetime, timezone

        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            today_start = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            stmt = (
                select(PayoutRequestModel.currency)
                .where(
                    PayoutRequestModel.user_id == user_id,
                    PayoutRequestModel.payout_protocol.is_(None),
                    PayoutRequestModel.requested_at >= today_start,
                    PayoutRequestModel.status.notin_(
                        [
                            PayoutRequestStatus.CANCELLED,
                            PayoutRequestStatus.DELETED,
                        ]
                    ),
                )
                .group_by(PayoutRequestModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: True for row in result.all()}


@dataclass(slots=True)
class SqlAlchemyReferralIncomeEntryRepository(ReferralIncomeEntryRepository):
    """SQLAlchemy-backed referral income entry repository."""

    session_factory: async_sessionmaker[AsyncSession]

    async def save(
        self, entry: ReferralIncomeEntry, session: object | None = None
    ) -> None:
        """Save entry; skip if duplicate key."""
        if entry.referrer_user_id == entry.referred_user_id:
            raise ValueError("self_referral_forbidden")
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                pg_insert(ReferralIncomeEntryModel)
                .values(
                    entry_id=entry.entry_id,
                    referrer_user_id=entry.referrer_user_id,
                    referred_user_id=entry.referred_user_id,
                    order_id=entry.order_id,
                    income_type=entry.income_type,
                    currency=entry.currency,
                    platform_revenue=entry.platform_revenue,
                    commission_rate=entry.commission_rate,
                    commission_amount=entry.commission_amount,
                    created_at=entry.created_at,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        "order_id",
                        "referred_user_id",
                        "income_type",
                    ]
                )
            )
            await db_session.execute(stmt)

    async def has_accrual(
        self,
        order_id: UUID,
        referred_user_id: UUID,
        income_type: str,
        session: object | None = None,
    ) -> bool:
        """Check order, referred user and side across all partners."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(func.count())
                .select_from(ReferralIncomeEntryModel)
                .where(
                    ReferralIncomeEntryModel.order_id == order_id,
                    ReferralIncomeEntryModel.referred_user_id
                    == referred_user_id,
                    ReferralIncomeEntryModel.income_type == income_type,
                )
                .limit(1)
            )
            result = await db_session.execute(stmt)
            return (result.scalar_one() or 0) > 0

    async def transferred_rub(self, users: list[UUID]) -> dict[UUID, Decimal]:
        obligation = FinancialObligationModel.__table__.c
        async with _resolve_session(self.session_factory, None) as db:
            if db.get_bind().dialect.name != "postgresql":
                return {}
            if not await db.scalar(
                select(func.to_regclass("financial_obligations"))
            ):
                return {}
            rows = await db.execute(
                select(
                    obligation.recipient_id, func.sum(obligation.amount_minor)
                )
                .where(
                    obligation.kind == "legacy_opening",
                    obligation.currency == "RUB",
                    obligation.recipient_id.in_(users),
                )
                .group_by(obligation.recipient_id)
            )
            return {uid: Decimal(amount) / 100 for uid, amount in rows}

    async def get_totals_by_currency(
        self, referrer_user_id: UUID, session: object | None = None
    ) -> dict[str, Decimal]:
        """Return {currency: total_commission_amount} for referrer."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    ReferralIncomeEntryModel.currency,
                    func.sum(ReferralIncomeEntryModel.commission_amount),
                )
                .where(
                    ReferralIncomeEntryModel.referrer_user_id
                    == referrer_user_id
                )
                .group_by(ReferralIncomeEntryModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: Decimal(str(row[1])) for row in result.all()}

    async def get_orders_count_by_currency(
        self, referrer_user_id: UUID, session: object | None = None
    ) -> dict[str, int]:
        """Return {currency: distinct_order_count} for referrer."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    ReferralIncomeEntryModel.currency,
                    func.count(
                        func.distinct(ReferralIncomeEntryModel.order_id)
                    ),
                )
                .where(
                    ReferralIncomeEntryModel.referrer_user_id
                    == referrer_user_id
                )
                .group_by(ReferralIncomeEntryModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: int(row[1]) for row in result.all()}

    async def get_current_month_totals_by_currency(
        self, referrer_user_id: UUID, session: object | None = None
    ) -> dict[str, Decimal]:
        """Return {currency: total_commission_this_month} for referrer."""
        from datetime import datetime, timezone

        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            now = datetime.now(timezone.utc)
            first_day = now.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            stmt = (
                select(
                    ReferralIncomeEntryModel.currency,
                    func.sum(ReferralIncomeEntryModel.commission_amount),
                )
                .where(
                    ReferralIncomeEntryModel.referrer_user_id
                    == referrer_user_id,
                    ReferralIncomeEntryModel.created_at >= first_day,
                )
                .group_by(ReferralIncomeEntryModel.currency)
            )
            result = await db_session.execute(stmt)
            return {row[0]: Decimal(str(row[1])) for row in result.all()}

    async def get_batch_totals_by_referrer_ids(
        self,
        referrer_user_ids: list[UUID],
        session: object | None = None,
    ) -> dict[UUID, Decimal]:
        """Return {referrer_user_id: total_commission} for referrers."""
        if not referrer_user_ids:
            return {}
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    ReferralIncomeEntryModel.referrer_user_id,
                    func.sum(ReferralIncomeEntryModel.commission_amount),
                )
                .where(
                    ReferralIncomeEntryModel.referrer_user_id.in_(
                        referrer_user_ids
                    )
                )
                .group_by(ReferralIncomeEntryModel.referrer_user_id)
            )
            result = await db_session.execute(stmt)
            return {row[0]: Decimal(str(row[1])) for row in result.all()}

    async def find_missing_creator_income(
        self,
        limit: int = 100,
        session: object | None = None,
    ) -> list[MissingReferralIncome]:
        """Find creator orders with binding+CLOSED+PAID+OK, no entry."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    OrderModel.order_id,
                    InteractionModel.blogger_id.label("referred_user_id"),
                    func.coalesce(UserModel.country, "ru").label(
                        "advertiser_country_code"
                    ),
                )
                .select_from(InteractionModel)
                .join(
                    OrderModel, InteractionModel.order_id == OrderModel.order_id
                )
                .join(UserModel, OrderModel.advertiser_id == UserModel.user_id)
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    UserReferralBindingModel,
                    UserReferralBindingModel.referred_user_id
                    == InteractionModel.blogger_id,
                )
                .outerjoin(
                    ReferralIncomeEntryModel,
                    and_(
                        ReferralIncomeEntryModel.order_id
                        == OrderModel.order_id,
                        ReferralIncomeEntryModel.referred_user_id
                        == UserReferralBindingModel.referred_user_id,
                        ReferralIncomeEntryModel.income_type == "creator",
                    ),
                )
                .where(
                    _ELIGIBLE_LEGACY_ORDER,
                    PaymentModel.status == PaymentStatus.PAID,
                    InteractionModel.status == InteractionStatus.OK,
                    OrderModel.bloggers_needed > 0,
                    _DIRECT_REFERRAL,
                    ReferralIncomeEntryModel.entry_id.is_(None),
                )
                .limit(limit)
            )
            result = await db_session.execute(stmt)
            return [
                MissingReferralIncome(
                    order_id=row.order_id,
                    referred_user_id=row.referred_user_id,
                    advertiser_country_code=row.advertiser_country_code,
                    income_type="creator",
                )
                for row in result.all()
            ]

    async def find_missing_advertiser_income(
        self,
        limit: int = 100,
        session: object | None = None,
    ) -> list[MissingReferralIncome]:
        """Find advertiser orders with binding + CLOSED + PAID but no entry."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            stmt = (
                select(
                    OrderModel.order_id,
                    OrderModel.advertiser_id.label("referred_user_id"),
                    func.coalesce(UserModel.country, "ru").label(
                        "advertiser_country_code"
                    ),
                )
                .select_from(OrderModel)
                .join(UserModel, OrderModel.advertiser_id == UserModel.user_id)
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    UserReferralBindingModel,
                    UserReferralBindingModel.referred_user_id
                    == OrderModel.advertiser_id,
                )
                .outerjoin(
                    ReferralIncomeEntryModel,
                    and_(
                        ReferralIncomeEntryModel.order_id
                        == OrderModel.order_id,
                        ReferralIncomeEntryModel.referred_user_id
                        == UserReferralBindingModel.referred_user_id,
                        ReferralIncomeEntryModel.income_type == "advertiser",
                    ),
                )
                .where(
                    _ELIGIBLE_LEGACY_ORDER,
                    PaymentModel.status == PaymentStatus.PAID,
                    _DIRECT_REFERRAL,
                    ReferralIncomeEntryModel.entry_id.is_(None),
                )
                .limit(limit)
            )
            result = await db_session.execute(stmt)
            return [
                MissingReferralIncome(
                    order_id=row.order_id,
                    referred_user_id=row.referred_user_id,
                    advertiser_country_code=row.advertiser_country_code,
                    income_type="advertiser",
                )
                for row in result.all()
            ]


@dataclass(slots=True)
class SqlReferralOrderIncomeLoader:
    """Loads referral order income rows in one query to avoid N+1."""

    session_factory: async_sessionmaker[AsyncSession]

    async def load_referral_order_income_rows(
        self,
        referrer_user_id: UUID,
        limit: int,
        session: object | None = None,
    ) -> list[ReferralOrderIncomeRow]:
        """Return completed-order rows for referred creators (CLOSED, OK)."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            query = (
                select(
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    OrderModel.bloggers_needed.label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OfferDispatchModel,
                    and_(
                        UserReferralBindingModel.referred_user_id
                        == OfferDispatchModel.blogger_id,
                        OfferDispatchModel.in_offer.is_(True),
                    ),
                )
                .join(
                    OrderModel,
                    OfferDispatchModel.order_id == OrderModel.order_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    InteractionModel,
                    and_(
                        InteractionModel.order_id == OrderModel.order_id,
                        InteractionModel.blogger_id
                        == UserReferralBindingModel.referred_user_id,
                        InteractionModel.advertiser_id
                        == OrderModel.advertiser_id,
                    ),
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                    InteractionModel.status == InteractionStatus.OK,
                    OrderModel.bloggers_needed > 0,
                )
                .limit(limit)
            )
            result = await db_session.execute(query)
            rows = result.all()
            return [
                ReferralOrderIncomeRow(
                    creator_created_at=row.creator_created_at,
                    order_completed_at=row.order_completed_at,
                    payment_amount=float(row.payment_amount),
                    bloggers_needed=row.bloggers_needed,
                    order_id=row.order_id,
                )
                for row in rows
            ]

    async def load_referral_order_income_rows_advertisers(
        self,
        referrer_user_id: UUID,
        limit: int,
        session: object | None = None,
    ) -> list[ReferralOrderIncomeRow]:
        """Return rows for referred advertisers (CLOSED, PAID)."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            query = (
                select(
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    func.coalesce(1).label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OrderModel,
                    OrderModel.advertiser_id
                    == UserReferralBindingModel.referred_user_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                )
                .limit(limit)
            )
            result = await db_session.execute(query)
            rows = result.all()
            return [
                ReferralOrderIncomeRow(
                    creator_created_at=row.creator_created_at,
                    order_completed_at=row.order_completed_at,
                    payment_amount=float(row.payment_amount),
                    bloggers_needed=1,
                    order_id=row.order_id,
                )
                for row in rows
            ]

    async def load_referral_order_income_rows_combined(
        self,
        referrer_user_id: UUID,
        limit: int,
        session: object | None = None,
    ) -> list[ReferralOrderIncomeRow]:
        """Blogger + advertiser rows in one query (UNION ALL, one LIMIT)."""
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            bloggers_query = (
                select(
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    OrderModel.bloggers_needed.label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OfferDispatchModel,
                    and_(
                        UserReferralBindingModel.referred_user_id
                        == OfferDispatchModel.blogger_id,
                        OfferDispatchModel.in_offer.is_(True),
                    ),
                )
                .join(
                    OrderModel,
                    OfferDispatchModel.order_id == OrderModel.order_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    InteractionModel,
                    and_(
                        InteractionModel.order_id == OrderModel.order_id,
                        InteractionModel.blogger_id
                        == UserReferralBindingModel.referred_user_id,
                        InteractionModel.advertiser_id
                        == OrderModel.advertiser_id,
                    ),
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                    InteractionModel.status == InteractionStatus.OK,
                    OrderModel.bloggers_needed > 0,
                )
            )
            advertisers_query = (
                select(
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    func.coalesce(1).label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OrderModel,
                    OrderModel.advertiser_id
                    == UserReferralBindingModel.referred_user_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id
                    == referrer_user_id,
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                )
            )
            combined = union_all(bloggers_query, advertisers_query).subquery()
            stmt = (
                select(combined)
                .order_by(combined.c.order_completed_at.desc())
                .limit(limit)
            )
            result = await db_session.execute(stmt)
            rows = result.all()
            return [
                ReferralOrderIncomeRow(
                    creator_created_at=row.creator_created_at,
                    order_completed_at=row.order_completed_at,
                    payment_amount=float(row.payment_amount),
                    bloggers_needed=row.bloggers_needed,
                    order_id=row.order_id,
                )
                for row in rows
            ]

    async def load_referral_order_income_rows_combined_batch(
        self,
        referrer_user_ids: List[UUID],
        limit: Optional[int] = None,
        session: object | None = None,
    ) -> List[Tuple[UUID, ReferralOrderIncomeRow]]:
        """Load income rows for multiple referrers in one query (UNION)."""
        if not referrer_user_ids:
            return []
        async with _resolve_session(
            self.session_factory, session
        ) as db_session:
            effective_limit = limit if limit is not None else 100_000
            bloggers_query = (
                select(
                    UserReferralBindingModel.referrer_user_id.label(
                        "referrer_user_id"
                    ),
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    OrderModel.bloggers_needed.label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OfferDispatchModel,
                    and_(
                        UserReferralBindingModel.referred_user_id
                        == OfferDispatchModel.blogger_id,
                        OfferDispatchModel.in_offer.is_(True),
                    ),
                )
                .join(
                    OrderModel,
                    OfferDispatchModel.order_id == OrderModel.order_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    InteractionModel,
                    and_(
                        InteractionModel.order_id == OrderModel.order_id,
                        InteractionModel.blogger_id
                        == UserReferralBindingModel.referred_user_id,
                        InteractionModel.advertiser_id
                        == OrderModel.advertiser_id,
                    ),
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id.in_(
                        referrer_user_ids
                    ),
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                    InteractionModel.status == InteractionStatus.OK,
                    OrderModel.bloggers_needed > 0,
                )
            )
            advertisers_query = (
                select(
                    UserReferralBindingModel.referrer_user_id.label(
                        "referrer_user_id"
                    ),
                    UserModel.created_at.label("creator_created_at"),
                    func.coalesce(
                        OrderModel.completed_at, OrderModel.created_at
                    ).label("order_completed_at"),
                    PaymentModel.amount.label("payment_amount"),
                    func.coalesce(1).label("bloggers_needed"),
                    OrderModel.order_id.label("order_id"),
                )
                .select_from(UserReferralBindingModel)
                .join(
                    OrderModel,
                    OrderModel.advertiser_id
                    == UserReferralBindingModel.referred_user_id,
                )
                .join(
                    PaymentModel, OrderModel.order_id == PaymentModel.order_id
                )
                .join(
                    UserModel,
                    UserReferralBindingModel.referred_user_id
                    == UserModel.user_id,
                )
                .where(
                    UserReferralBindingModel.referrer_user_id.in_(
                        referrer_user_ids
                    ),
                    _DIRECT_REFERRAL,
                    OrderModel.status == OrderStatus.CLOSED,
                    PaymentModel.status == PaymentStatus.PAID,
                )
            )
            combined = union_all(bloggers_query, advertisers_query).subquery()
            stmt = select(combined).limit(effective_limit)
            result = await db_session.execute(stmt)
            rows = result.all()
            return [
                (
                    row.referrer_user_id,
                    ReferralOrderIncomeRow(
                        creator_created_at=row.creator_created_at,
                        order_completed_at=row.order_completed_at,
                        payment_amount=float(row.payment_amount),
                        bloggers_needed=row.bloggers_needed,
                        order_id=row.order_id,
                    ),
                )
                for row in rows
            ]


def _to_user_referral_binding_entity(
    model: UserReferralBindingModel,
) -> UserReferralBinding:
    """Map user referral binding ORM model to domain entity."""
    return UserReferralBinding(
        referrer_user_id=model.referrer_user_id,
        referred_user_id=model.referred_user_id,
        created_at=model.created_at,
    )


def _to_user_referral_pending_entity(
    model: UserReferralPendingModel,
) -> UserReferralPending:
    """Map user referral pending ORM model to domain entity."""
    return UserReferralPending(
        user_id=model.user_id,
        referrer_user_id=model.referrer_user_id,
        created_at=model.created_at,
    )


def _to_payout_request_entity(
    model: PayoutRequestModel,
) -> PayoutRequest:
    """Map payout request ORM model to domain entity."""
    return PayoutRequest(
        request_id=model.request_id,
        user_id=model.user_id,
        requested_at=model.requested_at,
        status=model.status,
        amount=model.amount,
        updated_at=model.updated_at,
        currency=model.currency,
    )


def _to_payout_request_model(request: PayoutRequest) -> PayoutRequestModel:
    """Map domain payout request entity to ORM model."""
    return PayoutRequestModel(
        request_id=request.request_id,
        user_id=request.user_id,
        requested_at=request.requested_at,
        status=request.status,
        amount=request.amount,
        updated_at=request.updated_at or request.requested_at,
        currency=request.currency,
    )
