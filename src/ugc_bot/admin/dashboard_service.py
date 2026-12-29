"""Admin dashboard aggregation service."""

import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import (
    SQLColumnExpression,
    String,
    and_,
    case,
    distinct,
    func,
    null,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, defer
from sqlalchemy.sql import ColumnElement

from ugc_bot.admin.business_metrics import (
    admin_launches,
    bank_date,
    cohort_metrics,
    count_completed_creators,
    count_managers,
    count_picked_creators,
    creator_metrics,
    order_conversion,
    paid_orders,
)
from ugc_bot.admin.complaints import (
    COMPLAINT_STATUS_LABELS,
    OPEN_COMPLAINT_STATUSES,
)
from ugc_bot.admin.creator_base import (
    admin_creator_directory_status,
    creator_base_counts,
    creator_base_filter,
)
from ugc_bot.admin.dashboard_periods import PeriodKey as PeriodKey
from ugc_bot.admin.dashboard_periods import PeriodWindow as PeriodWindow
from ugc_bot.admin.dashboard_periods import (
    dashboard_period_window as dashboard_period_window,
)
from ugc_bot.admin.order_offer_activity import load_order_offer_activity
from ugc_bot.admin.order_progress import (
    OrderProgress,
    admin_picked_order_sort,
    load_async_order_progress,
)
from ugc_bot.admin.order_summary import DelayThresholds as DelayThresholds
from ugc_bot.admin.order_summary import (
    active_pick_reasons,
    financial_positions,
    latest_order_activity,
    manager_contact,
    manager_display_name,
    order_activity_at,
    order_age_hours,
    order_has_manager,
    order_is_inactive,
    order_managers_query,
    picked_order_count,
)
from ugc_bot.admin.order_worklist import (
    active_order_closure_hint,
    aging_unpaid_condition,
    business_order_conditions,
    can_close_order,
    format_order_closure_reason,
    order_closure_reason,
    order_deletion_blocker,
    order_number_condition,
    order_requires_closure_reason,
    order_test_candidate,
    worklist_conditions,
)
from ugc_bot.admin.people import (
    advertiser_directory_filters,
    creator_directory_filters,
    creator_inviters,
    creator_social_summary,
    instagram_audience_count,
    user_card_history,
)
from ugc_bot.domain.enums import (
    OrderStatus,
    PaymentStatus,
    PayoutRequestStatus,
    UserStatus,
)
from ugc_bot.domain.social import (
    SELF_REPORTED_FOLLOWERS,
    SOCIAL_PLATFORM_LABELS,
    SocialPlatform,
    normalize_social_url,
)
from ugc_bot.infrastructure.db.admin_markers import (
    is_service_account,
    is_test_order,
    order_archived,
)
from ugc_bot.infrastructure.db.creator_invite_models import INVITES
from ugc_bot.infrastructure.db.dispatch_control import CONTROLS
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel,
    BloggerProfileModel,
    ComplaintModel,
    OfferDispatchModel,
    OrderItemModel,
    OrderModel,
    PaymentModel,
    PayoutRequestModel,
    UserModel,
    UserReferralBindingModel,
)
from ugc_bot.infrastructure.db.order_bank_transfers import (
    BANK_TRANSFERS,
    bank_transfer_view,
    record_bank_transfer,
)
from ugc_bot.infrastructure.db.payout_models import TABLE_MAP as PAYOUT_TABLES
from ugc_bot.infrastructure.db.repositories.creator_invites import (
    staff_consent_available,
)
from ugc_bot.infrastructure.db.repositories.instagram_metrics import (
    instagram_metrics,
)
from ugc_bot.infrastructure.db.repositories.order_review import (
    position_review_count_query,
)
from ugc_bot.infrastructure.db.repositories.ratings import (
    SqlAlchemyBloggerRatingRepository,
)
from ugc_bot.infrastructure.db.repositories.social import (
    SqlAlchemySocialAccountRepository,
)
from ugc_bot.infrastructure.db.social_models import SocialAccountModel

if TYPE_CHECKING:
    from ugc_bot.application.services.offer_dispatch_service import (
        OfferDispatchService,
    )
    from ugc_bot.application.services.referral_income_service import (
        ReferralIncomeService,
    )

_ACTIVE_ORDER_STATUSES = (
    OrderStatus.NEW,
    OrderStatus.PENDING_MODERATION,
    OrderStatus.ACTIVE,
)

CREATOR_GOAL_TARGET = 1000
MANAGER_GOAL_TARGET = 100

logger = logging.getLogger(__name__)


def _days_between(start: datetime, end: datetime) -> float:
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - start).total_seconds() / 86400


def paid_in_period(start: datetime, end: datetime) -> ColumnElement[bool]:
    paid_at = func.coalesce(PaymentModel.paid_at, PaymentModel.created_at)
    return and_(
        PaymentModel.status == PaymentStatus.PAID,
        paid_at >= start,
        paid_at < end,
        PaymentModel.order_id.in_(
            select(OrderModel.order_id).where(
                *business_order_conditions(),
                OrderModel.complimentary.is_(False),
            )
        ),
    )


@dataclass(slots=True)
class OrderCard:
    """Order card values for dashboards and lists."""

    order_id: UUID
    advertiser_name: str
    status_label: str
    created_at: datetime
    completed_at: datetime | None
    picked_count: int
    needed_count: int
    status_age_hours: float
    has_problem: bool


def _paginated(total: int, page: int, per_page: int, items: list) -> dict:
    """Build paginated result: items, total, page, per_page, total_pages."""
    total_pages = max(1, (total + per_page - 1) // per_page) if total else 1
    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


class AdminDashboardService:
    """Aggregate operational metrics for the admin dashboard."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        timezone_name: str,
        thresholds: DelayThresholds,
        referral_income_service: "ReferralIncomeService | None" = None,
        offer_dispatch_service: "OfferDispatchService | None" = None,
        metrics_context: str = "",
    ) -> None:
        """Initialize dashboard service dependencies."""
        self._session_factory = session_factory
        self._timezone = ZoneInfo(timezone_name)
        self._thresholds = thresholds
        self._referral_income_service = referral_income_service
        self._offer_dispatch_service = offer_dispatch_service
        self._instagram = (
            instagram_metrics(metrics_context) if metrics_context else None
        )

    async def get_dashboard_goals(self) -> dict[str, int]:
        """Read the all-time goals shown at the top of every period."""
        async with self._session_factory() as session:
            return await self._read_dashboard_goals(session, {})

    async def _read_dashboard_goals(
        self, session: AsyncSession, timings: dict[str, float]
    ) -> dict[str, int]:
        t0 = time.perf_counter()
        picked = await count_picked_creators(session)
        timings["picked_creators"] = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        completed = await count_completed_creators(session)
        timings["completed_creators"] = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        responded = await session.scalar(
            select(func.count())
            .select_from(BloggerProfileModel)
            .join(UserModel, UserModel.user_id == BloggerProfileModel.user_id)
            .where(creator_base_filter("responded", "all", self._timezone))
        )
        timings["responded_creators"] = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        managers = await count_managers(session)
        timings["managers"] = (time.perf_counter() - t0) * 1000
        return {
            "picked_creators_count": picked,
            "picked_creators_target": CREATOR_GOAL_TARGET,
            "completed_creators_count": completed,
            "completed_creators_target": CREATOR_GOAL_TARGET,
            "responded_creators_count": int(responded or 0),
            "managers_count": managers,
            "managers_target": MANAGER_GOAL_TARGET,
        }

    async def get_dashboard(
        self,
        period: PeriodKey,
        referrers_page: int = 1,
        referrers_per_page: int = 25,
        referrers_sort: str | None = None,
        referrers_order: str = "desc",
        referrers_filter: str | None = None,
        include_timings: bool = False,
        include_referrers: bool = True,
        *,
        goals: dict[str, int] | None = None,
    ) -> dict:
        """Return dashboard cards and delayed orders list."""
        total_start = time.perf_counter()
        timings: dict[str, float] = {}
        window = self._build_period_window(period)
        async with self._session_factory() as session:
            t0 = time.perf_counter()
            registrations = await self._get_registration_cards(session, window)
            timings["registrations"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            orders = await self._get_order_cards(session, window)
            timings["orders"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            open_complaints = await self._count_open_complaints(session)
            timings["open_complaints"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            open_complaints_list = await self._list_open_complaints(session)
            timings["open_complaints_list"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            attention = await self._get_order_attention(session)
            delayed_orders = attention["delayed"]
            timings["delayed_orders"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            referrers = (
                await self._get_referral_referrers(session, window)
                if include_referrers
                else []
            )
            timings["referrers"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            payout_requests = await self._list_payout_requests(session)
            timings["payout_requests"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            payments = await self._paid_totals(session, window)
            timings["turnover"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            creators_by_city = await self._get_creators_by_city(session)
            timings["creators_by_city"] = (time.perf_counter() - t0) * 1000
            if goals is None:
                goals = await self._read_dashboard_goals(session, timings)
            creators = await creator_metrics(
                session, window.current_start, window.current_end
            )
            conversion = await order_conversion(
                session, window.current_start, window.current_end
            )
            previous_conversion = (
                await order_conversion(
                    session, window.previous_start, window.previous_end
                )
                if period != "all"
                else None
            )
            pending_payouts = await self._count_pending_payouts(session)
            weekly_registrations = (
                registrations
                if period == "7d"
                else await self._get_registration_cards(
                    session, self._build_period_window("7d")
                )
            )
            launches = await admin_launches(
                session, window.current_start, window.current_end
            )
            t0 = time.perf_counter()
            cohorts = await cohort_metrics(session, datetime.now(timezone.utc))
            timings["cohort_metrics"] = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            social_summary = await creator_social_summary(session)
            timings["creator_social_summary"] = (
                time.perf_counter() - t0
            ) * 1000
        referral_data = {}
        if include_referrers:
            page = max(1, referrers_page)
            per_page = max(1, min(100, referrers_per_page))
            need_balance_for_filter = referrers_filter in (
                "top_by_balance",
                "top_by_earnings_period",
            )
            t0 = time.perf_counter()
            if need_balance_for_filter:
                referral_data = (
                    await self._referrers_balance_filter_sort_paginate(
                        referrers=referrers,
                        referrers_filter=referrers_filter,
                        referrers_sort=referrers_sort,
                        referrers_order=referrers_order,
                        page=page,
                        per_page=per_page,
                    )
                )
                total_referrers = referral_data["referrers_total"]
                total_pages = (
                    (total_referrers + per_page - 1) // per_page
                    if total_referrers
                    else 1
                )
            else:
                filtered = self._apply_referrers_filter(
                    referrers, referrers_filter
                )
                default_sort = self._referrers_filter_default_sort(
                    referrers_filter
                )
                sorted_refs = self._sort_referrers(
                    filtered,
                    referrers_sort or default_sort or "total_referred",
                    referrers_order,
                )
                total_referrers = len(sorted_refs)
                total_pages = (
                    (total_referrers + per_page - 1) // per_page
                    if total_referrers
                    else 1
                )
                start = (page - 1) * per_page
                page_referrers = sorted_refs[start : start + per_page]
                use_totals = total_referrers <= per_page
                referral_data = await self._enrich_referrers_with_balance(
                    page_referrers, sort_by_balance=use_totals
                )
            timings["enrich_referrers"] = (time.perf_counter() - t0) * 1000
            referral_data["referrers_total"] = total_referrers
            referral_data["referrers_page"] = page
            referral_data["referrers_per_page"] = per_page
            referral_data["referrers_total_pages"] = total_pages
            referral_data["referrers_sort"] = (
                referrers_sort
                or self._referrers_filter_default_sort(referrers_filter)
                or "balance"
            )
            referral_data["referrers_order"] = (
                "asc" if referrers_order == "asc" else "desc"
            )
            referral_data["referrers_filter"] = referrers_filter or "all"
        total_ms = (time.perf_counter() - total_start) * 1000
        timings["_total"] = total_ms
        logger.info(
            "dashboard timings period=%s total=%.0fms %s",
            period,
            total_ms,
            " ".join(
                f"{k}={v:.0f}ms"
                for k, v in sorted(timings.items())
                if not k.startswith("_")
            ),
        )
        creators_count = registrations["creators"]["count"]
        advertisers_count = registrations["advertisers"]["count"]
        ratio = (
            creators_count / advertisers_count
            if advertisers_count
            else (float(creators_count) if creators_count else 0.0)
        )
        result = {
            "period": period,
            "registrations": registrations,
            "weekly_registrations": weekly_registrations,
            "admin_launches": launches,
            "imbalance": {
                "creators": creators_count,
                "advertisers": advertisers_count,
                "ratio": round(ratio, 2) if advertisers_count else None,
                "label": (
                    f"{creators_count} креаторов / "
                    + (
                        f"{advertisers_count} заказчиков"
                        if advertisers_count
                        else "0 заказчиков"
                    )
                ),
            },
            "orders": orders,
            "problems": {
                "open_complaints": open_complaints,
                "delays": len(delayed_orders),
            },
            "delayed_orders": delayed_orders,
            "order_attention": attention,
            "open_complaints_list": open_complaints_list,
            "referrals": referral_data,
            "payout_requests": payout_requests,
            "payments_by_currency": payments,
            "paid_orders": sum(row["count"] for row in payments),
            "turnover_period": (
                float(payments[0]["amount"])
                if len(payments) == 1
                else None
                if payments
                else 0.0
            ),
            "creators_by_city": creators_by_city,
            **goals,
            "creator_metrics": creators,
            "creator_social_summary": social_summary,
            "cohort_metrics": cohorts,
            "order_conversion": conversion,
            "previous_conversion": previous_conversion,
            "pending_payouts": pending_payouts,
            "metrics_timezone": self._timezone.key,
        }
        if include_timings:
            result["_timings_ms"] = timings
        return result

    async def get_dashboard_charts(self, period: PeriodKey) -> dict:
        """Return time-series data for dashboard charts (by day)."""
        window = self._build_period_window(period)
        async with self._session_factory() as session:
            reg_creators = await self._chart_registrations_by_day(
                session,
                BloggerProfileModel,
                window.current_start,
                window.current_end,
            )
            reg_advertisers = await self._chart_registrations_by_day(
                session,
                AdvertiserProfileModel,
                window.current_start,
                window.current_end,
            )
            orders = await self._chart_orders_by_day(
                session,
                window.current_start,
                window.current_end,
            )
            turnover = await self._chart_turnover_by_day(
                session,
                window.current_start,
                window.current_end,
            )
        return {
            "registrations_creators": reg_creators,
            "registrations_advertisers": reg_advertisers,
            "orders": orders,
            "turnover": turnover,
            "timezone": self._timezone.key,
            "dates": self._chart_dates(
                window,
                period,
                reg_creators + reg_advertisers + orders + turnover,
            ),
        }

    def _chart_dates(
        self, window: PeriodWindow, period: PeriodKey, rows: list[dict]
    ) -> list[str]:
        start = window.current_start.date()
        if period == "all":
            start = min(
                (
                    datetime.fromisoformat(row["date"]).date()
                    for row in rows
                    if row["date"]
                ),
                default=window.current_end.date(),
            )
        end = (
            (window.current_end - timedelta(microseconds=1)).date()
            if period == "yesterday"
            else window.current_end.date()
        )
        return [
            (start + timedelta(days=i)).isoformat()
            for i in range((end - start).days + 1)
        ]

    def _chart_day(self, timestamp: Any):
        return func.date_trunc(
            "day", func.timezone(self._timezone.key, timestamp)
        )

    async def _chart_registrations_by_day(
        self,
        session: AsyncSession,
        profile_model: type[Any],
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Count registrations by day (users with profile created in range)."""
        day = self._chart_day(UserModel.created_at)
        query = (
            select(
                day.label("day"),
                func.count(UserModel.user_id).label("count"),
            )
            .select_from(UserModel)
            .join(profile_model, profile_model.user_id == UserModel.user_id)
            .where(
                and_(UserModel.created_at >= start, UserModel.created_at < end)
            )
            .group_by(day)
            .order_by(day)
        )
        result = await session.execute(query)
        rows = result.all()
        return [
            {
                "date": row.day.strftime("%Y-%m-%d") if row.day else "",
                "count": int(row[1]),
            }
            for row in rows
        ]

    async def _chart_orders_by_day(
        self,
        session: AsyncSession,
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Count orders created by day."""
        day = self._chart_day(OrderModel.created_at)
        query = (
            select(
                day.label("day"), func.count(OrderModel.order_id).label("count")
            )
            .select_from(OrderModel)
            .where(
                *business_order_conditions(),
                and_(
                    OrderModel.created_at >= start,
                    OrderModel.created_at < end,
                ),
            )
            .group_by(day)
            .order_by(day)
        )
        result = await session.execute(query)
        rows = result.all()
        return [
            {
                "date": row.day.strftime("%Y-%m-%d") if row.day else "",
                "count": int(row[1]),
            }
            for row in rows
        ]

    async def _paid_totals(
        self,
        session: AsyncSession,
        window: PeriodWindow,
    ) -> list[dict]:
        """Total paid orders and amount per currency for the period."""
        receipts = paid_orders()
        query = (
            select(
                receipts.c.currency,
                func.count(distinct(receipts.c.order_id)),
                func.sum(receipts.c.amount),
            )
            .select_from(receipts)
            .where(
                receipts.c.paid_at >= window.current_start,
                receipts.c.paid_at < window.current_end,
            )
            .group_by(receipts.c.currency)
            .order_by(receipts.c.currency)
        )
        result = await session.execute(query)
        return [
            {
                "currency": currency,
                "count": int(count),
                "amount": format(Decimal(str(amount)), ".2f"),
                "average_check": format(Decimal(str(amount)) / count, ".2f"),
            }
            for currency, count, amount in result.all()
        ]

    async def _chart_turnover_by_day(
        self,
        session: AsyncSession,
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Sum paid payment amounts by day (paid_at or created_at)."""
        receipts = paid_orders()
        date_col = receipts.c.paid_at
        day = self._chart_day(date_col)
        query = (
            select(
                day.label("day"),
                receipts.c.currency,
                func.coalesce(func.sum(receipts.c.amount), 0).label("amount"),
                func.count(distinct(receipts.c.order_id)).label("orders_paid"),
            )
            .select_from(receipts)
            .where(date_col >= start, date_col < end)
            .group_by(day, receipts.c.currency)
            .order_by(day, receipts.c.currency)
        )
        result = await session.execute(query)
        rows = result.all()
        return [
            {
                "date": row.day.strftime("%Y-%m-%d") if row.day else "",
                "currency": row.currency,
                "amount": round(float(row.amount), 2),
                "orders_paid": int(row.orders_paid),
            }
            for row in rows
        ]

    async def get_creator_base(
        self, period: str
    ) -> dict[str, int | list[dict]]:
        async with self._session_factory() as session:
            return await creator_base_counts(session, period, self._timezone)

    async def list_creators(
        self,
        period: PeriodKey,
        only_new: bool,
        only_with_complaints: bool,
        page: int = 1,
        per_page: int = 25,
        q: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
        *,
        city: str = "",
        status: str = "",
        followers_min: int | None = None,
        include_ratings: bool = False,
        platform: SocialPlatform | None = None,
        platform_followers_min: int | None = None,
        platform_followers_unknown: bool = False,
        base_segment: str = "",
        work_period: str = "30d",
    ) -> dict:
        """Return paginated creator list with counts and filters."""
        window = self._build_period_window(period)
        page = max(1, page)
        per_page = max(1, min(100, per_page))
        filters = creator_directory_filters(
            q,
            city,
            status,
            followers_min,
            only_with_complaints,
            platform,
            platform_followers_min=platform_followers_min,
            platform_followers_unknown=platform_followers_unknown,
            metrics=self._instagram,
        )
        if base_segment:
            filters.append(
                creator_base_filter(base_segment, work_period, self._timezone)
            )
        if only_new:
            filters.extend(
                (
                    UserModel.created_at >= window.current_start,
                    UserModel.created_at < window.current_end,
                )
            )
        async with self._session_factory() as session:
            total = await self._count_creators(session, filters)
            items = await self._list_creators(
                session,
                filters,
                limit=per_page,
                offset=(page - 1) * per_page,
                sort_by=sort,
                order_asc=order == "asc",
                platform=platform,
            )
            if items:
                creator_ids = [UUID(item["user_id"]) for item in items]
                inviters = await creator_inviters(session, creator_ids)
                for item, creator_id in zip(items, creator_ids, strict=True):
                    item["inviter"] = inviters.get(creator_id)
                if include_ratings:
                    ratings = await SqlAlchemyBloggerRatingRepository(
                        self._session_factory
                    ).get_avg_ratings_for_bloggers(creator_ids, session=session)
                    for item, creator_id in zip(
                        items, creator_ids, strict=True
                    ):
                        item["rating"] = ratings.get(creator_id)
        return _paginated(total, page, per_page, items)

    async def list_advertisers(
        self,
        page: int = 1,
        per_page: int = 25,
        q: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
        *,
        period: PeriodKey = "all",
        activity: str = "",
        with_complaints: bool = False,
    ) -> dict:
        """Return paginated advertiser list with order and complaint counts."""
        page = max(1, page)
        per_page = max(1, min(100, per_page))
        filters = advertiser_directory_filters(q, activity, with_complaints)
        if period != "all":
            window = self._build_period_window(period)
            filters.extend(
                (
                    UserModel.created_at >= window.current_start,
                    UserModel.created_at < window.current_end,
                )
            )
        async with self._session_factory() as session:
            total = await self._count_advertisers(session, filters)
            items = await self._list_advertisers(
                session,
                limit=per_page,
                offset=(page - 1) * per_page,
                filters=filters,
                sort_by=sort,
                order_asc=order == "asc",
            )
        return _paginated(total, page, per_page, items)

    async def list_orders(
        self,
        period: PeriodKey,
        status_filter: str | None = None,
        page: int = 1,
        per_page: int = 25,
        sort: str = "created_at",
        order: str = "desc",
        search: str | None = None,
    ) -> dict:
        """Return paginated order list for the selected period."""
        window = self._build_period_window(period)
        page = max(1, page)
        per_page = max(1, min(100, per_page))
        search_term = search.strip() if search else None
        if search_term == "":
            search_term = None
        async with self._session_factory() as session:
            total = await self._count_orders(
                session, window, status_filter, search_term
            )
            items = await self._list_orders(
                session,
                window,
                status_filter,
                limit=per_page,
                offset=(page - 1) * per_page,
                sort_by=sort,
                order_asc=order == "asc",
                search=search_term,
            )
        return _paginated(total, page, per_page, items)

    async def get_order_workspace_activity(
        self, order_id: UUID, *, can_send=False
    ):
        from ugc_bot.admin.creator_transfers import transfer_activity
        from ugc_bot.admin.order_creators import load_creator_workspace

        async with self._session_factory() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(
                    text(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, "
                        "READ ONLY"
                    )
                )
            activity = await load_order_offer_activity(session, order_id)
            if activity is None:
                return None
            transfers = await transfer_activity(session, order_id)
            if transfers:
                transfers["can_send"] &= can_send
            workspace = await load_creator_workspace(
                session, order_id, activity, transfers
            )
            return dict(
                activity=activity, transfers=transfers, workspace=workspace
            )

    async def get_order_transfer_activity(self, order_id: UUID):
        from ugc_bot.admin.creator_transfers import transfer_activity

        async with self._session_factory() as session:
            return await transfer_activity(session, order_id)

    async def confirm_bank_transfer(
        self, order_id: UUID, amount_minor: int, admin: str, **details
    ) -> bool:
        async with self._session_factory.begin() as session:
            return await record_bank_transfer(
                session, order_id, amount_minor, admin, **details
            )

    async def get_order_card(
        self, order_id: UUID, *, include_responses: bool = True
    ) -> dict | None:
        """Return detailed order card data for a single order."""
        async with self._session_factory() as session:
            card = await self._get_order_card(
                session, order_id, include_responses=include_responses
            )
            if card and card["lifecycle_status"] in (
                OrderStatus.ACTIVE,
                OrderStatus.CLOSED,
            ):
                card["bank_transfer"] = await bank_transfer_view(
                    session, order_id
                )
            return card

    async def get_order_offer_activity(self, order_id: UUID) -> dict | None:
        async with self._session_factory() as session:
            return await load_order_offer_activity(session, order_id)

    def _build_period_window(self, period: PeriodKey) -> PeriodWindow:
        return dashboard_period_window(period, self._timezone)

    async def _get_registration_cards(
        self, session: AsyncSession, window: PeriodWindow
    ) -> dict:
        """Return creator and advertiser registration cards."""
        creators_current = await self._count_users_with_profile(
            session,
            BloggerProfileModel,
            window.current_start,
            window.current_end,
        )
        creators_prev = await self._count_users_with_profile(
            session,
            BloggerProfileModel,
            window.previous_start,
            window.previous_end,
        )
        advertisers_current = await self._count_users_with_profile(
            session,
            AdvertiserProfileModel,
            window.current_start,
            window.current_end,
        )
        advertisers_prev = await self._count_users_with_profile(
            session,
            AdvertiserProfileModel,
            window.previous_start,
            window.previous_end,
        )
        return {
            "creators": self._build_delta(creators_current, creators_prev),
            "advertisers": self._build_delta(
                advertisers_current, advertisers_prev
            ),
        }

    async def get_creators_by_city(self) -> list[dict[str, Any]]:
        """Return creators count grouped by city, sorted by count descending."""
        async with self._session_factory() as session:
            return await self._get_creators_by_city(session)

    async def _get_creators_by_city(
        self, session: AsyncSession
    ) -> list[dict[str, Any]]:
        """Return creators count grouped by city, sorted by count descending."""
        query = (
            select(
                BloggerProfileModel.city,
                func.count(BloggerProfileModel.user_id).label("count"),
            )
            .group_by(BloggerProfileModel.city)
            .order_by(func.count(BloggerProfileModel.user_id).desc())
        )
        result = await session.execute(query)
        rows = result.all()
        return [{"city": row[0], "count": int(row[1])} for row in rows]

    async def _get_order_cards(
        self, session: AsyncSession, window: PeriodWindow
    ) -> dict:
        """Return order cards (active/completed/archived) in one query."""
        responses = self._order_responses_subquery()
        open_complaints = self._open_complaints_subquery()
        resp = func.coalesce(responses.c.responses, 0)
        open_c = func.coalesce(open_complaints.c.open_complaints, 0)
        completed_expr = (OrderModel.status == OrderStatus.CLOSED) | (
            resp >= OrderModel.bloggers_needed
        )
        cutoff = datetime.now(self._timezone) - timedelta(
            days=self._thresholds.archive_days
        )
        archived_expr = and_(
            completed_expr,
            OrderModel.completed_at.isnot(None),
            open_c == 0,
            OrderModel.completed_at < cutoff,
        )
        active_expr = ~completed_expr
        completed_only_expr = completed_expr & ~archived_expr
        query = (
            select(
                func.sum(case((active_expr, 1), else_=0)).label("active"),
                func.sum(case((completed_only_expr, 1), else_=0)).label(
                    "completed"
                ),
                func.sum(case((archived_expr, 1), else_=0)).label("archived"),
            )
            .select_from(OrderModel)
            .outerjoin(responses, responses.c.order_id == OrderModel.order_id)
            .outerjoin(
                open_complaints,
                open_complaints.c.order_id == OrderModel.order_id,
            )
            .where(
                *business_order_conditions(),
                and_(
                    OrderModel.created_at >= window.current_start,
                    OrderModel.created_at < window.current_end,
                ),
            )
        )
        result = await session.execute(query)
        row = result.one()
        return {
            "active": int(row.active or 0),
            "completed": int(row.completed or 0),
            "archived": int(row.archived or 0),
        }

    async def _count_open_complaints(self, session: AsyncSession) -> int:
        """Count open complaints across all orders."""
        query = select(func.count(ComplaintModel.complaint_id)).where(
            ComplaintModel.status.in_(OPEN_COMPLAINT_STATUSES)
        )
        result = await session.execute(query)
        return int(result.scalar() or 0)

    async def _list_open_complaints(
        self, session: AsyncSession, limit: int = 50
    ) -> list[dict]:
        """Return list of open complaints with reporter/reported names."""
        Reporter = aliased(UserModel, name="reporter")
        Reported = aliased(UserModel, name="reported")
        query = (
            select(
                ComplaintModel.complaint_id,
                ComplaintModel.order_id,
                ComplaintModel.reason,
                ComplaintModel.created_at,
                ComplaintModel.status,
                Reporter.username.label("reporter_username"),
                Reporter.telegram.label("reporter_telegram"),
                Reported.username.label("reported_username"),
                Reported.telegram.label("reported_telegram"),
            )
            .select_from(ComplaintModel)
            .join(Reporter, Reporter.user_id == ComplaintModel.reporter_id)
            .join(Reported, Reported.user_id == ComplaintModel.reported_id)
            .where(ComplaintModel.status.in_(OPEN_COMPLAINT_STATUSES))
            .order_by(ComplaintModel.created_at.desc())
            .limit(limit)
        )
        result = await session.execute(query)
        rows = result.all()
        return [
            {
                "complaint_id": str(row.complaint_id),
                "order_id": str(row.order_id),
                "reason": row.reason or "",
                "created_at": row.created_at,
                "status": row.status.value if row.status else "",
                "status_label": COMPLAINT_STATUS_LABELS.get(
                    row.status, row.status.value if row.status else ""
                ),
                "reporter": row.reporter_telegram
                or row.reporter_username
                or "",
                "reported": row.reported_telegram
                or row.reported_username
                or "",
            }
            for row in rows
        ]

    async def _get_referral_referrers(
        self, session: AsyncSession, window: PeriodWindow
    ) -> list[dict]:
        """Return referral analytics per referrer (managers) for dashboard."""
        bindings = UserReferralBindingModel
        direct = and_(
            bindings.referrer_user_id == UserModel.user_id,
            bindings.referred_user_id != bindings.referrer_user_id,
        )
        total_subq = (
            select(func.count(bindings.referred_user_id))
            .where(direct)
            .scalar_subquery()
        )
        creators_subq = (
            select(func.count(bindings.referred_user_id))
            .select_from(bindings)
            .join(
                BloggerProfileModel,
                BloggerProfileModel.user_id == bindings.referred_user_id,
            )
            .where(direct)
            .scalar_subquery()
        )
        advertisers_subq = (
            select(func.count(bindings.referred_user_id))
            .select_from(bindings)
            .join(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == bindings.referred_user_id,
            )
            .where(direct)
            .scalar_subquery()
        )
        new_in_period_subq = (
            select(func.count(bindings.referred_user_id))
            .where(direct)
            .where(bindings.created_at >= window.current_start)
            .where(bindings.created_at < window.current_end)
            .scalar_subquery()
        )
        query = select(
            UserModel.user_id,
            UserModel.username,
            UserModel.telegram,
            UserModel.referral_code,
            func.coalesce(total_subq, 0).label("total_referred"),
            func.coalesce(creators_subq, 0).label("referred_creators"),
            func.coalesce(advertisers_subq, 0).label("referred_advertisers"),
            func.coalesce(new_in_period_subq, 0).label("new_in_period"),
        ).where(UserModel.referral_code.isnot(None))
        result = await session.execute(query)
        rows = result.all()
        return [
            {
                "user_id": str(row.user_id),
                "username": row.username,
                "telegram": row.telegram,
                "referral_code": row.referral_code or "",
                "total_referred": int(row.total_referred),
                "referred_creators": int(row.referred_creators),
                "referred_advertisers": int(row.referred_advertisers),
                "new_in_period": int(row.new_in_period),
            }
            for row in rows
        ]

    @staticmethod
    async def _set_legacy_balances(
        referrers: list[dict], service: "ReferralIncomeService"
    ) -> dict[UUID, float]:
        """Keep historical earnings and exclude funds now held in the wallet."""
        ids = [UUID(r["user_id"]) for r in referrers]
        balances = await service.get_referral_balances_batch(ids)
        moved = await service.transferred_rub(ids)
        earned = {}
        for uid, row in zip(ids, referrers, strict=True):
            income, paid = balances.get(uid, (0.0, 0.0))
            earned[uid] = income
            row["balance"] = round(income - paid - float(moved.get(uid, 0)), 2)
        return earned

    async def _referrers_balance_filter_sort_paginate(
        self,
        referrers: list[dict],
        referrers_filter: str | None,
        referrers_sort: str | None,
        referrers_order: str,
        page: int,
        per_page: int,
    ) -> dict:
        """Batch balances, then filter, sort and paginate referrers."""
        total_earned: float | None = None
        total_balance: float | None = None
        if not referrers:
            return {
                "referrers": [],
                "total_earned": total_earned,
                "total_balance": total_balance,
                "referrers_total": 0,
            }
        service = self._referral_income_service
        if service is None:
            for r in referrers:
                r["balance"] = None
            refs = self._apply_referrers_filter(referrers, referrers_filter)
            refs = self._sort_referrers(
                refs,
                referrers_sort
                or self._referrers_filter_default_sort(referrers_filter),
                referrers_order,
            )
            total_referrers = len(refs)
            start = (page - 1) * per_page
            return {
                "referrers": refs[start : start + per_page],
                "total_earned": total_earned,
                "total_balance": total_balance,
                "referrers_total": total_referrers,
            }
        earned = await self._set_legacy_balances(referrers, service)
        refs = self._apply_referrers_filter(referrers, referrers_filter)
        refs = self._sort_referrers(
            refs,
            referrers_sort
            or self._referrers_filter_default_sort(referrers_filter),
            referrers_order,
        )
        total_referrers = len(refs)
        total_earned = round(
            sum(earned[UUID(r["user_id"])] for r in refs),
            2,
        )
        total_balance = round(sum(r.get("balance") or 0.0 for r in refs), 2)
        start = (page - 1) * per_page
        return {
            "referrers": refs[start : start + per_page],
            "total_earned": total_earned,
            "total_balance": total_balance,
            "referrers_total": total_referrers,
        }

    async def _enrich_referrers_with_balance(
        self,
        referrers: list[dict],
        sort_by_balance: bool = True,
    ) -> dict:
        """Add balance; optionally sort by balance and sum totals."""
        total_earned: float | None = None
        total_balance: float | None = None
        if not referrers:
            return {
                "referrers": referrers,
                "total_earned": total_earned,
                "total_balance": total_balance,
            }
        service = self._referral_income_service
        if service is None:
            for r in referrers:
                r["balance"] = None
            if sort_by_balance:
                referrers.sort(
                    key=lambda x: (x["total_referred"], x["user_id"]),
                    reverse=True,
                )
            return {
                "referrers": referrers,
                "total_earned": total_earned,
                "total_balance": total_balance,
            }
        earned = await self._set_legacy_balances(referrers, service)
        if sort_by_balance:
            total_earned = round(sum(earned.values()), 2)
            total_balance = round(sum(r["balance"] for r in referrers), 2)
            referrers.sort(
                key=lambda x: (x["balance"] or 0.0, x["user_id"]),
                reverse=True,
            )
        return {
            "referrers": referrers,
            "total_earned": total_earned,
            "total_balance": total_balance,
        }

    async def _list_payout_requests(self, session: AsyncSession) -> list[dict]:
        """Read recent legacy and financial payout requests."""
        requests = PAYOUT_TABLES["requests"]
        states = PAYOUT_TABLES["states"]
        pending = self._pending_payout_condition()
        query = (
            select(
                PayoutRequestModel.request_id,
                PayoutRequestModel.user_id,
                UserModel.username,
                UserModel.telegram,
                PayoutRequestModel.requested_at,
                PayoutRequestModel.status,
                func.coalesce(
                    PayoutRequestModel.amount, requests.c.amount_minor / 100
                ).label("amount"),
                PayoutRequestModel.currency,
                states.c.state.label("financial_state"),
                PayoutRequestModel.payout_protocol,
            )
            .join(UserModel, UserModel.user_id == PayoutRequestModel.user_id)
            .outerjoin(
                requests, requests.c.request_id == PayoutRequestModel.request_id
            )
            .outerjoin(states, states.c.request_id == requests.c.request_id)
            .where(PayoutRequestModel.status != PayoutRequestStatus.DELETED)
            .order_by(
                pending.desc().nulls_last(),
                PayoutRequestModel.requested_at.desc(),
                PayoutRequestModel.request_id,
            )
            .limit(100)
        )
        rows = (await session.execute(query)).all()
        status_labels = {
            "pending": "Ожидает",
            "reserved": "Ожидает проверки",
            "approved": "Одобрено",
            "executing": "В обработке",
            "blocked": "Приостановлено",
            "unknown": "Нужно сверить",
            "failed": "Ошибка выплаты",
            "paid": "Выплачено",
            "cancelled": "Отменено",
            "rejected": "Отклонено",
            "unavailable": "Статус недоступен",
        }
        items = []
        for row in rows:
            status = (
                (row.financial_state or "unavailable")
                if row.payout_protocol
                else row.status.value
            )
            items.append(
                {
                    "request_id": str(row.request_id),
                    "user_id": str(row.user_id),
                    "username": row.username,
                    "telegram": row.telegram,
                    "requested_at": row.requested_at,
                    "status": status,
                    "status_label": status_labels.get(status, status),
                    "amount": float(row.amount)
                    if row.amount is not None
                    else None,
                    "currency": row.currency,
                    "legacy": not row.payout_protocol,
                }
            )
        return items

    def _pending_payout_condition(self) -> ColumnElement[bool]:
        return or_(
            and_(
                PayoutRequestModel.payout_protocol.is_(None),
                PayoutRequestModel.status == PayoutRequestStatus.PENDING,
            ),
            and_(
                PayoutRequestModel.payout_protocol.is_not(None),
                PAYOUT_TABLES["states"].c.state.in_(
                    ("reserved", "blocked", "unknown", "failed")
                ),
            ),
        )

    async def _count_pending_payouts(self, session: AsyncSession) -> int:
        states = PAYOUT_TABLES["states"]
        query = (
            select(func.count())
            .select_from(PayoutRequestModel)
            .outerjoin(
                states, states.c.request_id == PayoutRequestModel.request_id
            )
            .where(
                PayoutRequestModel.status != PayoutRequestStatus.DELETED,
                self._pending_payout_condition(),
            )
        )
        return int((await session.execute(query)).scalar() or 0)

    async def get_user_card(
        self, user_id: UUID, pages: dict[str, int] | None = None
    ) -> dict | None:
        """Return user card with profiles for read-only view."""
        async with self._session_factory() as session:
            return await self._get_user_card(session, user_id, pages or {})

    def legal_evidence(self):
        from ugc_bot.infrastructure.db.legal_evidence import LegalEvidence
        from ugc_bot.infrastructure.db.session import SessionTransactionManager

        return LegalEvidence(SessionTransactionManager(self._session_factory))

    async def search_users(self, query: str, limit: int = 20) -> list[dict]:
        """Search users by username, telegram or external_id (exact)."""
        if not query or not query.strip():
            return []
        q = query.strip()
        async with self._session_factory() as session:
            conditions: list[ColumnElement[bool]] = [
                UserModel.username.ilike(f"%{q}%"),
                UserModel.telegram.ilike(f"%{q}%"),
            ]
            with contextlib.suppress(ValueError, TypeError):
                conditions.append(UserModel.user_id == UUID(q))  # type: ignore[arg-type]
            if q.isdigit():
                conditions.append(UserModel.telegram_id == q)  # type: ignore[arg-type]
                conditions.append(UserModel.max_id == q)  # type: ignore[arg-type]
            stmt = (
                select(
                    UserModel.user_id,
                    UserModel.username,
                    UserModel.telegram,
                    UserModel.telegram_id,
                    UserModel.max_id,
                )
                .where(or_(*conditions))
                .limit(limit)
            )
            result = await session.execute(stmt)
            rows = result.all()
            return [
                {
                    "user_id": str(row.user_id),
                    "username": row.username or "",
                    "telegram": row.telegram or "",
                    "telegram_id": row.telegram_id or "",
                    "max_id": row.max_id or "",
                }
                for row in rows
            ]

    async def _get_user_card(
        self, session: AsyncSession, user_id: UUID, pages: dict[str, int]
    ) -> dict | None:
        """Load user with optional blogger and advertiser profiles."""
        query = (
            select(
                UserModel,
                BloggerProfileModel,
                AdvertiserProfileModel,
                admin_creator_directory_status(),
                is_service_account(UserModel.user_id),
            )
            .outerjoin(
                BloggerProfileModel,
                BloggerProfileModel.user_id == UserModel.user_id,
            )
            .outerjoin(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == UserModel.user_id,
            )
            .where(UserModel.user_id == user_id)
        )
        if self._instagram is not None:
            query = self._with_instagram(query).add_columns(
                self._instagram.c.followers
            )
        result = await session.execute(query)
        row = result.one_or_none()
        if row is None:
            return None
        user, blogger, advertiser, directory_status, service = row[:5]
        display_name = user.username
        if not (display_name or "").strip():
            display_name = await session.scalar(
                select(manager_display_name()).where(
                    UserModel.user_id == user_id
                )
            )
        card: dict = {
            "user_id": str(user.user_id),
            "is_service": service,
            "telegram_id": user.telegram_id or "",
            "max_id": user.max_id or "",
            "messenger_type": user.messenger_type.value
            if user.messenger_type
            else "",
            "username": display_name or "",
            "status": user.status.value if user.status else "",
            "status_label": self._user_status_label(
                directory_status if blogger is not None else user.status
            ),
            "issue_count": int(user.issue_count),
            "created_at": user.created_at,
            "role_chosen_at": user.role_chosen_at,
            "last_role_reminder_at": user.last_role_reminder_at,
            "telegram": user.telegram,
            "admin": user.admin,
            "referral_code": user.referral_code,
        }
        if blogger is not None:
            card["inviter"] = (await creator_inviters(session, [user_id])).get(
                user_id
            )
            accounts = await SqlAlchemySocialAccountRepository(
                self._session_factory
            ).list_accounts(user_id, session=session)
            socials: dict[str, dict[str, Any]] = {}
            for account in accounts:
                platform = account.platform
                if platform == SocialPlatform.INSTAGRAM:
                    continue
                with contextlib.suppress(ValueError):
                    url, handle = normalize_social_url(
                        platform,
                        account.url,
                        platform_name=account.handle
                        if platform == SocialPlatform.OTHER
                        else None,
                    )
                    socials[platform.value] = {
                        "url": url,
                        "label": SOCIAL_PLATFORM_LABELS.get(platform, handle),
                    }
                    if account.metrics_source == SELF_REPORTED_FOLLOWERS:
                        socials[platform.value].update(
                            reported_followers=account.followers_count,
                            reported_at=account.metrics_fetched_at,
                        )
            card["blogger_profile"] = {
                "social_links": socials,
                "instagram_url": blogger.instagram_url,
                "confirmed": blogger.confirmed,
                "followers": row.followers
                if self._instagram is not None
                else blogger.instagram_followers_count,
                "city": blogger.city,
                "blogger_gender": getattr(
                    blogger.blogger_gender,
                    "value",
                    str(blogger.blogger_gender),
                )
                if getattr(blogger, "blogger_gender", None)
                else "",
                "topics": blogger.topics,
                "audience_gender": getattr(
                    blogger.audience_gender,
                    "value",
                    str(blogger.audience_gender),
                )
                if blogger.audience_gender
                else "",
                "audience_age_min": int(blogger.audience_age_min),
                "audience_age_max": int(blogger.audience_age_max),
                "audience_geo": blogger.audience_geo,
                "price": float(blogger.price),
                "barter": blogger.barter,
                "work_format": getattr(
                    blogger.work_format, "value", str(blogger.work_format)
                )
                if blogger.work_format
                else "",
                "wanted_to_change_terms_count": int(
                    blogger.wanted_to_change_terms_count
                ),
                "updated_at": blogger.updated_at,
            }
        else:
            card["blogger_profile"] = None
        if advertiser is not None:
            card["advertiser_profile"] = {
                "contact": advertiser.contact,
                "brand": advertiser.brand,
                "site_link": advertiser.site_link,
                "city": advertiser.city,
                "company_activity": advertiser.company_activity,
            }
        else:
            card["advertiser_profile"] = None
        card["legacy_agreements"] = [
            {"role": role, "confirmed_at": confirmed_at}
            for role, confirmed_at in (
                (
                    "Заказчик",
                    getattr(advertiser, "agreement_confirmed_at", None),
                ),
                ("Креатор", getattr(blogger, "agreement_confirmed_at", None)),
            )
            if confirmed_at is not None
        ]
        card.update(
            await user_card_history(
                session,
                self._session_factory,
                user_id,
                blogger is not None,
                advertiser is not None,
                pages,
            )
        )
        return card

    async def get_worklist_attention_counts(self) -> dict[str, int]:
        """Return current counts for the worklist filters and review queue."""
        now = datetime.now(timezone.utc)
        query = (
            select(
                func.count().filter(~order_has_manager()).label("no_manager"),
                func.count().filter(order_is_inactive(now)).label("inactive"),
            )
            .select_from(OrderModel)
            .where(*worklist_conditions("work", "", admin_list=True))
        )
        async with self._session_factory() as session:
            row = (await session.execute(query)).one()
            position_review = 0
            if session.get_bind().dialect.name == "postgresql":
                position_review = (
                    await session.scalar(position_review_count_query(now)) or 0
                )
        return {
            "no_manager": row.no_manager,
            "inactive": row.inactive,
            "position_review": position_review,
        }

    async def _get_order_attention(self, session: AsyncSession) -> dict:
        """Group current orders by the action they are waiting for."""
        now = datetime.now(timezone.utc)
        complaint_counts = self._open_complaints_subquery()
        selection = (
            select(
                OrderItemModel.order_id,
                func.min(OrderItemModel.captured_at).label("captured_at"),
                func.max(OrderItemModel.selection_due_at).label("due_at"),
            )
            .where(OrderItemModel.captured_at.is_not(None))
            .group_by(OrderItemModel.order_id)
            .subquery()
        )
        query = (
            select(
                OrderModel,
                picked_order_count().label("responses"),
                func.coalesce(complaint_counts.c.open_complaints, 0).label(
                    "open_complaints"
                ),
                func.coalesce(
                    AdvertiserProfileModel.brand, UserModel.username
                ).label("advertiser_name"),
                PaymentModel.status.label("payment_status"),
                func.coalesce(
                    PaymentModel.paid_at, selection.c.captured_at, bank_date()
                ).label("paid_at"),
                selection.c.due_at.label("selection_due_at"),
                CONTROLS.c.paused.label("paused"),
                aging_unpaid_condition(
                    now, self._thresholds.no_responses_hours
                ).label("aging_unpaid"),
            )
            .join(UserModel, UserModel.user_id == OrderModel.advertiser_id)
            .outerjoin(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == OrderModel.advertiser_id,
            )
            .outerjoin(
                complaint_counts,
                complaint_counts.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                PaymentModel, PaymentModel.order_id == OrderModel.order_id
            )
            .outerjoin(
                BANK_TRANSFERS, BANK_TRANSFERS.c.order_id == OrderModel.order_id
            )
            .outerjoin(selection, selection.c.order_id == OrderModel.order_id)
            .outerjoin(CONTROLS, CONTROLS.c.order_id == OrderModel.order_id)
            .where(
                *business_order_conditions(),
                ~order_archived(),
                OrderModel.status.in_(_ACTIVE_ORDER_STATUSES),
            )
            .options(defer(OrderModel.location_geometry, raiseload=True))
            .order_by(OrderModel.created_at, OrderModel.order_id)
        )
        result = await session.execute(query)
        rows = result.all()
        progress = await load_async_order_progress(
            session, (row[0] for row in rows)
        )
        attention: dict[str, Any] = {
            "active": 0,
            "delayed": [],
            "unpaid": [],
            "moderation": [],
        }
        for (
            order,
            picked,
            open_count,
            name,
            payment_status,
            paid_at,
            selection_due_at,
            paused,
            unpaid,
        ) in rows:
            if order.status == OrderStatus.ACTIVE:
                attention["active"] += 1
            order_progress = progress.get(order.order_id)
            if order_progress is not None:
                picked = order_progress.picked_count
            queue, reasons = self._attention_reasons(
                now, order, picked, payment_status, paused, unpaid
            )
            if queue is None:
                continue
            timing = {}
            if queue == "delayed":
                timing = {
                    "days_since_payment": max(0.0, _days_between(paid_at, now))
                    if paid_at is not None
                    else None,
                    "selection_due_at": selection_due_at,
                    "days_until_selection_due": _days_between(
                        now, selection_due_at
                    )
                    if selection_due_at is not None
                    else None,
                    "selection_days": max(
                        0.0, _days_between(paid_at, selection_due_at)
                    )
                    if paid_at is not None and selection_due_at is not None
                    else None,
                    "selection_target_days": self._thresholds.active_days,
                    "complimentary": bool(order.complimentary),
                }
            attention[queue].append(
                {
                    "order_id": str(order.order_id),
                    "advertiser": name,
                    "offer_text": order.offer_text,
                    "created_at": order.created_at,
                    "age_hours": order_age_hours(now, order.created_at),
                    "picked_count": int(picked),
                    "transferred_count": (
                        order_progress.transferred_count
                        if order_progress is not None
                        else None
                    ),
                    "manual_transferred_count": (
                        order_progress.manual_count
                        if order_progress is not None
                        else 0
                    ),
                    "needed_count": int(order.bloggers_needed),
                    "has_problem": open_count > 0,
                    "reasons": reasons,
                    **timing,
                }
            )
        visible = {
            item["order_id"]
            for queue in ("delayed", "unpaid", "moderation")
            for item in attention[queue]
        }
        managers: dict[str, list[dict[str, str | None]]] = {}
        if visible:
            manager_rows = await session.execute(
                order_managers_query([UUID(order_id) for order_id in visible])
            )
            for manager in manager_rows.all():
                managers.setdefault(str(manager.order_id), []).append(
                    manager_contact(manager)
                )
        for queue in ("delayed", "unpaid", "moderation"):
            for item in attention[queue]:
                item["managers"] = managers.get(item["order_id"], [])
        return attention

    def _attention_reasons(
        self,
        now: datetime,
        order: OrderModel,
        picked: int,
        payment_status: PaymentStatus | None,
        paused: bool | None,
        aging_unpaid: bool,
    ) -> tuple[str | None, list[str]]:
        if order.status == OrderStatus.PENDING_MODERATION or (
            order.status == OrderStatus.NEW
            and payment_status == PaymentStatus.PAID
        ):
            return "moderation", ["waiting_moderation"]
        if order.status == OrderStatus.NEW:
            if aging_unpaid:
                return "unpaid", ["waiting_payment"]
            return None, []
        reasons = active_pick_reasons(
            now, order, picked, paused, self._thresholds
        )
        return ("delayed", reasons) if reasons else (None, [])

    def _apply_referrers_filter(
        self,
        referrers: list[dict],
        filter_by: str | None,
    ) -> list[dict]:
        """Filter referrers by activity or earnings in period."""
        if not referrers or not filter_by or filter_by == "all":
            return referrers
        if filter_by == "active_in_period":
            return [r for r in referrers if (r.get("new_in_period") or 0) > 0]
        if filter_by in ("top_by_earnings_period", "top_by_balance"):
            return [r for r in referrers if (r.get("balance") or 0) > 0]
        if filter_by == "top_by_referred":
            return referrers
        return referrers

    def _referrers_filter_default_sort(
        self, filter_by: str | None
    ) -> str | None:
        """Default sort key when a referrer filter is selected."""
        if filter_by == "top_by_referred":
            return "total_referred"
        if filter_by == "active_in_period":
            return "new_in_period"
        if filter_by in ("top_by_earnings_period", "top_by_balance"):
            return "balance"
        return None

    def _sort_referrers(
        self,
        referrers: list[dict],
        sort_by: str | None,
        order: str,
    ) -> list[dict]:
        """Sort referrers by given field (balance, total_referred, etc.)."""
        if not referrers or not sort_by:
            return referrers
        key_map = {
            "balance": lambda x: (
                x.get("balance") is None,
                x.get("balance") or 0,
            ),
            "total_referred": lambda x: x.get("total_referred", 0),
            "creators": lambda x: x.get("referred_creators", 0),
            "advertisers": lambda x: x.get("referred_advertisers", 0),
            "new_in_period": lambda x: x.get("new_in_period", 0),
            "manager": lambda x: (
                x.get("telegram") or x.get("username") or ""
            ).lower(),
            "code": lambda x: (x.get("referral_code") or "").lower(),
        }
        key_fn = key_map.get(sort_by)
        if key_fn is None:
            return referrers
        reverse = order != "asc"
        return sorted(
            referrers,
            key=lambda x: (key_fn(x), x.get("user_id", "")),
            reverse=reverse,
        )

    def _with_instagram(self, query):
        if self._instagram is None:
            return query
        return query.outerjoin(
            self._instagram,
            self._instagram.c.user_id == BloggerProfileModel.user_id,
        )

    async def _count_creators(
        self, session: AsyncSession, filters: list[ColumnElement[bool]]
    ) -> int:
        query = (
            select(func.count(UserModel.user_id))
            .select_from(UserModel)
            .join(BloggerProfileModel)
            .where(*filters)
        )
        result = await session.execute(self._with_instagram(query))
        return int(result.scalar() or 0)

    async def _list_creators(
        self,
        session: AsyncSession,
        filters: list[ColumnElement[bool]],
        limit: int = 25,
        offset: int = 0,
        sort_by: str = "created_at",
        order_asc: bool = False,
        platform: SocialPlatform | None = None,
    ) -> list[dict]:
        """List creators with platform audience and activity counts."""
        responses = (
            select(
                OfferDispatchModel.blogger_id.label("user_id"),
                func.count(OfferDispatchModel.blogger_id).label("responses"),
            )
            .where(OfferDispatchModel.accepted.isnot(None))
            .group_by(OfferDispatchModel.blogger_id)
            .subquery()
        )
        complaints = (
            select(
                ComplaintModel.reported_id.label("user_id"),
                func.count(ComplaintModel.complaint_id).label("complaints"),
            )
            .group_by(ComplaintModel.reported_id)
            .subquery()
        )
        query = (
            select(
                UserModel,
                admin_creator_directory_status().label("directory_status"),
                BloggerProfileModel.instagram_url,
                BloggerProfileModel.city,
                instagram_audience_count(self._instagram),
                func.coalesce(responses.c.responses, 0).label("responses"),
                func.coalesce(complaints.c.complaints, 0).label("complaints"),
            )
            .join(
                BloggerProfileModel,
                BloggerProfileModel.user_id == UserModel.user_id,
            )
            .outerjoin(responses, responses.c.user_id == UserModel.user_id)
            .outerjoin(complaints, complaints.c.user_id == UserModel.user_id)
        )
        query = self._with_instagram(query)
        follower_column: SQLColumnExpression[int | None] = (
            instagram_audience_count(self._instagram)
        )
        if platform is not None:
            observed_at = (
                self._instagram.c.observed_at
                if self._instagram is not None
                else BloggerProfileModel.instagram_stats_fetched_at
            )
            metrics_source: SQLColumnExpression[str | None] = null()
            if platform != SocialPlatform.INSTAGRAM:
                audience = aliased(SocialAccountModel)
                query = query.join(
                    audience,
                    and_(
                        audience.user_id == UserModel.user_id,
                        audience.platform == platform,
                    ),
                )
                follower_column = audience.followers_count
                observed_at = audience.metrics_fetched_at
                metrics_source = audience.metrics_source
            query = query.add_columns(
                follower_column, observed_at, metrics_source
            )
        query = query.where(*filters)
        order_column = self._creators_sort_column(
            sort_by, responses, complaints, follower_column
        )
        if order_column is not None:
            direction = order_column.asc() if order_asc else order_column.desc()
            if sort_by in ("followers", "city"):
                direction = direction.nulls_last()
            query = query.order_by(direction)
        else:
            query = query.order_by(UserModel.created_at.desc())
        query = query.order_by(UserModel.user_id).limit(limit).offset(offset)
        result = await session.execute(query)
        rows = result.all()
        items = []
        for row in rows:
            (
                user,
                directory_status,
                instagram_url,
                city,
                followers_count,
                resp_count,
                compl_count,
            ) = row[:7]
            item = {
                "user_id": str(user.user_id),
                "username": user.username,
                "telegram": user.telegram,
                "instagram": instagram_url,
                "city": city or "",
                "created_at": user.created_at,
                "responses": int(resp_count),
                "complaints": int(compl_count),
                "status": self._user_status_label(directory_status),
                "instagram_followers_count": followers_count,
            }
            if platform is not None:
                number, observed, source = row[7:]
                item["audience"] = {
                    "followers": number,
                    "observed_at": observed,
                    "self_reported": source == SELF_REPORTED_FOLLOWERS,
                }
            items.append(item)
        return items

    def _creators_sort_column(
        self, sort_by: str, responses, complaints, followers
    ):
        """Return sort column for creators list or None for default."""
        if sort_by == "user_id":
            return UserModel.user_id
        if sort_by == "username":
            return UserModel.username
        if sort_by == "city":
            return BloggerProfileModel.city
        if sort_by == "created_at":
            return UserModel.created_at
        if sort_by == "followers":
            return followers
        if sort_by == "responses":
            return func.coalesce(responses.c.responses, 0)
        if sort_by == "complaints":
            return func.coalesce(complaints.c.complaints, 0)
        if sort_by == "status":
            return admin_creator_directory_status()
        return None

    async def _count_advertisers(
        self,
        session: AsyncSession,
        filters: list[ColumnElement[bool]],
    ) -> int:
        """Count advertisers with profile."""
        query = (
            select(func.count(UserModel.user_id))
            .select_from(UserModel)
            .join(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == UserModel.user_id,
            )
        )
        query = query.where(*filters)
        result = await session.execute(query)
        return int(result.scalar() or 0)

    def _advertisers_sort_column(self, sort_by: str, orders, complaints):
        """Return sort column for advertisers list or None for default."""
        if sort_by == "user_id":
            return UserModel.user_id
        if sort_by == "created_at":
            return UserModel.created_at
        if sort_by == "name":
            return func.coalesce(
                AdvertiserProfileModel.brand, UserModel.username
            )
        if sort_by == "orders_total":
            return func.coalesce(orders.c.orders_total, 0)
        if sort_by == "last_order_at":
            return orders.c.last_order_at
        if sort_by == "orders_completed":
            return func.coalesce(orders.c.orders_completed, 0)
        if sort_by == "complaints":
            return func.coalesce(complaints.c.complaints, 0)
        return None

    async def _list_advertisers(
        self,
        session: AsyncSession,
        filters: list[ColumnElement[bool]],
        limit: int = 25,
        offset: int = 0,
        sort_by: str = "created_at",
        order_asc: bool = False,
    ) -> list[dict]:
        """List advertisers with order and complaint counts."""
        responses = self._order_responses_subquery()
        orders = (
            select(
                OrderModel.advertiser_id.label("advertiser_id"),
                func.count(OrderModel.order_id).label("orders_total"),
                func.max(OrderModel.created_at).label("last_order_at"),
                func.sum(
                    case(
                        (
                            self._completed_order_condition(responses),
                            1,
                        ),
                        else_=0,
                    )
                ).label("orders_completed"),
            )
            .outerjoin(responses, responses.c.order_id == OrderModel.order_id)
            .where(*worklist_conditions("all", ""))
            .group_by(OrderModel.advertiser_id)
            .subquery()
        )
        complaints = (
            select(
                ComplaintModel.reported_id.label("user_id"),
                func.count(ComplaintModel.complaint_id).label("complaints"),
            )
            .group_by(ComplaintModel.reported_id)
            .subquery()
        )
        query = (
            select(
                UserModel,
                AdvertiserProfileModel.brand,
                func.coalesce(orders.c.orders_total, 0).label("orders_total"),
                func.coalesce(orders.c.orders_completed, 0).label(
                    "orders_completed"
                ),
                func.coalesce(complaints.c.complaints, 0).label("complaints"),
                orders.c.last_order_at,
            )
            .join(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == UserModel.user_id,
            )
            .outerjoin(orders, orders.c.advertiser_id == UserModel.user_id)
            .outerjoin(complaints, complaints.c.user_id == UserModel.user_id)
        )
        query = query.where(*filters)
        order_column = self._advertisers_sort_column(
            sort_by, orders, complaints
        )
        if order_column is not None:
            query = query.order_by(
                (
                    order_column.asc() if order_asc else order_column.desc()
                ).nulls_last()
            )
        else:
            query = query.order_by(UserModel.created_at.desc())
        query = query.order_by(UserModel.user_id).limit(limit).offset(offset)
        result = await session.execute(query)
        rows = result.all()
        payload: list[dict] = []
        for row in rows:
            (
                user,
                brand,
                orders_total,
                orders_completed,
                complaints_count,
                last_order_at,
            ) = row
            payload.append(
                {
                    "user_id": str(user.user_id),
                    "name": brand or user.username,
                    "username": user.username,
                    "telegram": user.telegram,
                    "created_at": user.created_at,
                    "orders_total": int(orders_total),
                    "orders_completed": int(orders_completed),
                    "last_order_at": last_order_at,
                    "complaints": int(complaints_count),
                }
            )
        return payload

    async def _count_orders(
        self,
        session: AsyncSession,
        window: PeriodWindow,
        status_filter: str | None,
        search: str | None = None,
    ) -> int:
        """Count orders in period matching status filter."""
        responses = self._order_responses_subquery()
        open_complaints = self._open_complaints_subquery()
        query = (
            select(func.count(OrderModel.order_id))
            .select_from(OrderModel)
            .join(UserModel, UserModel.user_id == OrderModel.advertiser_id)
            .outerjoin(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == OrderModel.advertiser_id,
            )
            .outerjoin(responses, responses.c.order_id == OrderModel.order_id)
            .outerjoin(
                open_complaints,
                open_complaints.c.order_id == OrderModel.order_id,
            )
            .where(
                *worklist_conditions("all", ""),
                and_(
                    OrderModel.created_at >= window.current_start,
                    OrderModel.created_at < window.current_end,
                ),
            )
        )
        status_cond = self._order_status_filter_condition(
            responses, open_complaints, status_filter
        )
        if status_cond is not None:
            query = query.where(status_cond)
        if search:
            query = query.where(self._order_search_condition(search))
        result = await session.execute(query)
        return int(result.scalar() or 0)

    async def _list_orders(
        self,
        session: AsyncSession,
        window: PeriodWindow,
        status_filter: str | None,
        limit: int = 25,
        offset: int = 0,
        sort_by: str = "created_at",
        order_asc: bool = False,
        search: str | None = None,
    ) -> list[dict]:
        """List orders with derived status labels and flags."""
        responses = self._order_responses_subquery()
        dispatched_subq = self._order_responses_total_subquery()
        accepted_subq = self._order_accepted_count_subquery()
        open_complaints = self._open_complaints_subquery()
        query = (
            select(
                OrderModel,
                func.coalesce(responses.c.responses, 0).label("responses"),
                func.coalesce(open_complaints.c.open_complaints, 0).label(
                    "open_complaints"
                ),
                func.coalesce(
                    AdvertiserProfileModel.brand, UserModel.username
                ).label("advertiser_name"),
                UserModel.telegram.label("advertiser_telegram"),
                func.coalesce(dispatched_subq.c.dispatched_count, 0).label(
                    "dispatched_count"
                ),
                func.coalesce(accepted_subq.c.accepted_count, 0).label(
                    "accepted_count"
                ),
            )
            .join(UserModel, UserModel.user_id == OrderModel.advertiser_id)
            .outerjoin(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == OrderModel.advertiser_id,
            )
            .outerjoin(responses, responses.c.order_id == OrderModel.order_id)
            .outerjoin(
                dispatched_subq,
                dispatched_subq.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                accepted_subq,
                accepted_subq.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                open_complaints,
                open_complaints.c.order_id == OrderModel.order_id,
            )
            .where(
                *worklist_conditions("all", ""),
                and_(
                    OrderModel.created_at >= window.current_start,
                    OrderModel.created_at < window.current_end,
                ),
            )
        )
        status_cond = self._order_status_filter_condition(
            responses, open_complaints, status_filter
        )
        if status_cond is not None:
            query = query.where(status_cond)
        if search:
            query = query.where(self._order_search_condition(search))
        sort_map: dict[str, Any] = {
            "order_id": OrderModel.order_id,
            "advertiser": func.coalesce(
                AdvertiserProfileModel.brand, UserModel.username
            ),
            "status": OrderModel.status,
            "responses": func.coalesce(responses.c.responses, 0),
            "dispatched_count": func.coalesce(
                dispatched_subq.c.dispatched_count, 0
            ),
            "open_complaints": func.coalesce(
                open_complaints.c.open_complaints, 0
            ),
            "status_age_hours": func.coalesce(
                OrderModel.completed_at, OrderModel.created_at
            ),
            "created_at": OrderModel.created_at,
        }
        order_col = (
            await session.run_sync(admin_picked_order_sort)
            if sort_by == "picked_count"
            else sort_map.get(sort_by, OrderModel.created_at)
        )
        query = query.order_by(
            order_col.asc() if order_asc else order_col.desc()
        )
        query = query.limit(limit).offset(offset)
        result = await session.execute(query)
        rows = result.all()
        progress = await load_async_order_progress(
            session, (row[0] for row in rows)
        )
        now = datetime.now(self._timezone)
        return [
            self._build_order_row(
                now,
                order,
                responses_count,
                open_count,
                name,
                advertiser_telegram=advertiser_telegram,
                dispatched_count=dispatched_count,
                accepted_count=accepted_count,
                progress=progress.get(order.order_id),
            )
            for (
                order,
                responses_count,
                open_count,
                name,
                advertiser_telegram,
                dispatched_count,
                accepted_count,
            ) in rows
        ]

    async def _get_order_card(
        self, session: AsyncSession, order_id: UUID, *, include_responses: bool
    ) -> dict | None:
        """Fetch detailed order card information."""
        responses = self._order_responses_subquery()
        dispatched_subq = self._order_responses_total_subquery()
        accepted_subq = self._order_accepted_count_subquery()
        open_complaints = self._open_complaints_subquery()
        query = (
            select(
                OrderModel,
                order_deletion_blocker(
                    postgresql=session.get_bind().dialect.name == "postgresql"
                ).label("deletion_blocker"),
                func.coalesce(responses.c.responses, 0).label("responses"),
                func.coalesce(open_complaints.c.open_complaints, 0).label(
                    "open_complaints"
                ),
                func.coalesce(
                    AdvertiserProfileModel.brand, UserModel.username
                ).label("advertiser_name"),
                func.coalesce(dispatched_subq.c.dispatched_count, 0).label(
                    "dispatched_count"
                ),
                func.coalesce(accepted_subq.c.accepted_count, 0).label(
                    "accepted_count"
                ),
                is_test_order().label("is_test"),
                order_test_candidate().label("test_candidate"),
                case(
                    (
                        OrderModel.status == OrderStatus.CLOSED,
                        order_closure_reason(),
                    ),
                ).label("closure_reason"),
                case(
                    (
                        OrderModel.status == OrderStatus.CLOSED,
                        order_requires_closure_reason(
                            postgresql=session.get_bind().dialect.name
                            == "postgresql"
                        ),
                    ),
                    else_=False,
                ).label("can_edit_closure_reason"),
                order_archived().label("archived"),
                can_close_order().label("can_close"),
                order_activity_at().label("related_at"),
                PaymentModel.status.label("payment_status"),
                CONTROLS.c.paused.label("paused"),
            )
            .join(UserModel, UserModel.user_id == OrderModel.advertiser_id)
            .outerjoin(
                AdvertiserProfileModel,
                AdvertiserProfileModel.user_id == OrderModel.advertiser_id,
            )
            .outerjoin(responses, responses.c.order_id == OrderModel.order_id)
            .outerjoin(
                dispatched_subq,
                dispatched_subq.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                accepted_subq,
                accepted_subq.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                open_complaints,
                open_complaints.c.order_id == OrderModel.order_id,
            )
            .outerjoin(
                PaymentModel, PaymentModel.order_id == OrderModel.order_id
            )
            .outerjoin(CONTROLS, CONTROLS.c.order_id == OrderModel.order_id)
            .where(
                OrderModel.order_id == order_id,
                OrderModel.status != OrderStatus.DELETED,
            )
        )
        result = await session.execute(query)
        row = result.one_or_none()
        if row is None:
            return None
        (
            order,
            deletion_blocker,
            responses_count,
            open_count,
            advertiser_name,
            dispatched_count,
            accepted_count,
            is_test,
            test_candidate,
            closure_reason,
            can_edit_closure_reason,
            archived,
            can_close,
            related_at,
            payment_status,
            dispatch_paused,
        ) = row
        financial_selection = (
            order.financial_version is not None and not order.complimentary
        )
        responses_list = []
        progress = (await load_async_order_progress(session, [order])).get(
            order_id
        )
        if include_responses:
            from ugc_bot.admin.order_creators import load_order_responses

            responses_list, financial_picked = await load_order_responses(
                session, order
            )
            if financial_picked is not None:
                responses_count = financial_picked
        elif financial_selection and progress is None:
            responses_count = (
                await session.scalar(
                    select(func.count()).select_from(
                        financial_positions([order_id]).subquery()
                    )
                )
                or 0
            )
        if progress is not None:
            responses_count = progress.picked_count
        manager_rows = (
            await session.execute(order_managers_query([order_id]))
        ).all()
        now = datetime.now(self._timezone)
        _, reasons = self._attention_reasons(
            now,
            order,
            responses_count,
            payment_status,
            dispatch_paused,
            order_age_hours(now, order.created_at)
            >= self._thresholds.no_responses_hours,
        )
        manual_count = 0
        if (
            financial_selection
            and session.bind is not None
            and session.bind.dialect.name == "postgresql"
            and await session.scalar(select(staff_consent_available()))
        ):
            manual_count = (
                await session.scalar(
                    select(func.count())
                    .select_from(INVITES)
                    .where(
                        INVITES.c.order_id == order_id,
                        INVITES.c.reported_at.is_not(None),
                        INVITES.c.consented_at.is_(None),
                    )
                )
                or 0
            )
        status_label = self._order_status_label(
            order, responses_count, open_count
        )
        card: dict[str, Any] = {
            "order_id": str(order.order_id),
            "manual_creator_count": manual_count,
            "financial_selection": financial_selection,
            "can_delete": deletion_blocker is None,
            "deletion_blocker": deletion_blocker,
            "is_test": bool(is_test),
            "test_candidate": bool(test_candidate),
            "closure_reason": format_order_closure_reason(closure_reason),
            "can_edit_closure_reason": bool(can_edit_closure_reason),
            "can_close": bool(can_close and not archived),
            "closure_hint": active_order_closure_hint(order, can_close)
            if not archived
            else None,
            "archived": bool(archived),
            "managers": [manager_contact(manager) for manager in manager_rows],
            "last_activity_at": latest_order_activity(order, related_at),
            "open_complaints": int(open_count),
            "attention_reasons": reasons,
            "advertiser_id": str(order.advertiser_id),
            "advertiser": advertiser_name,
            "order_type": order.order_type.value,
            "product_link": order.product_link,
            "brief_link": getattr(order, "brief_link", None),
            "offer_text": order.offer_text,
            "barter_description": getattr(order, "barter_description", None),
            "price": float(order.price),
            "currency": order.currency,
            "lifecycle_status": order.status.value,
            "bloggers_needed": int(order.bloggers_needed),
            "content_usage": getattr(order, "content_usage", None),
            "deadlines": getattr(order, "deadlines", None),
            "geography": getattr(order, "geography", None),
            "product_photo_file_id": getattr(
                order, "product_photo_file_id", None
            ),
            "min_followers": getattr(order, "min_followers", None),
            "max_followers": getattr(order, "max_followers", None),
            "min_age": getattr(order, "min_age", None),
            "max_age": getattr(order, "max_age", None),
            "min_publications": getattr(order, "min_publications", None),
            "max_publications": getattr(order, "max_publications", None),
            "required_blogger_gender": getattr(
                order, "required_blogger_gender", None
            ),
            "filter_by_price": getattr(order, "filter_by_price", False),
            "price_filter_delta": (
                float(order.price_filter_delta)
                if getattr(order, "price_filter_delta", None) is not None
                else None
            ),
            "filter_by_placement": getattr(order, "filter_by_placement", False),
            "filter_by_barter": getattr(order, "filter_by_barter", False),
            "picked_count": int(responses_count),
            "transferred_count": progress.transferred_count
            if progress
            else None,
            "manual_transferred_count": progress.manual_count
            if progress
            else 0,
            "dispatched_count": int(dispatched_count),
            "accepted_count": int(accepted_count),
            "remaining_count": max(
                0, int(order.bloggers_needed) - int(responses_count)
            ),
            "progress": self._progress_ratio(
                responses_count, order.bloggers_needed
            ),
            "created_at": order.created_at,
            "updated_at": getattr(order, "updated_at", None),
            "completed_at": order.completed_at,
            "status_label": status_label,
            "status_age_hours": self._status_age_hours(now, order),
            "has_problem": open_count > 0,
            "description": order.offer_text,
        }
        if include_responses:
            card["responses_list"] = responses_list
        if (
            order.status
            in (
                OrderStatus.NEW,
                OrderStatus.PENDING_MODERATION,
            )
            and self._offer_dispatch_service is not None
        ):
            try:
                card[
                    "eligible_creators_count"
                ] = await self._offer_dispatch_service.count_eligible_bloggers(
                    order.order_id, session=session
                )
            except Exception:  # noqa: S110
                card["eligible_creators_count"] = None
        else:
            card["eligible_creators_count"] = None
        return card

    async def _count_users_with_profile(
        self,
        session: AsyncSession,
        profile_model: type[Any],
        start: datetime,
        end: datetime,
    ) -> int:
        """Count users created in period with a matching profile."""
        query = (
            select(func.count(UserModel.user_id))
            .select_from(UserModel)
            .join(profile_model, profile_model.user_id == UserModel.user_id)
            .where(
                and_(UserModel.created_at >= start, UserModel.created_at < end)
            )
        )
        result = await session.execute(query)
        return int(result.scalar() or 0)

    def _build_delta(self, current: int, previous: int) -> dict:
        """Compute delta to previous period."""
        change_pct = (
            None if previous == 0 else (current - previous) / previous * 100
        )
        return {
            "count": current,
            "previous_count": previous,
            "change_pct": change_pct,
        }

    def _order_responses_subquery(self):
        """Build accepted (in_offer) count subquery per order."""
        return (
            select(
                OfferDispatchModel.order_id.label("order_id"),
                func.count(OfferDispatchModel.blogger_id).label("responses"),
            )
            .where(OfferDispatchModel.in_offer.is_(True))
            .group_by(OfferDispatchModel.order_id)
            .subquery()
        )

    def _order_responses_total_subquery(self):
        """Build total sent dispatches count subquery per order."""
        return (
            select(
                OfferDispatchModel.order_id.label("order_id"),
                func.count(OfferDispatchModel.blogger_id).label(
                    "dispatched_count"
                ),
            )
            .group_by(OfferDispatchModel.order_id)
            .subquery()
        )

    def _order_accepted_count_subquery(self):
        """Build accepted=True (responses) count subquery per order."""
        return (
            select(
                OfferDispatchModel.order_id.label("order_id"),
                func.count(OfferDispatchModel.blogger_id).label(
                    "accepted_count"
                ),
            )
            .where(OfferDispatchModel.accepted.is_(True))
            .group_by(OfferDispatchModel.order_id)
            .subquery()
        )

    def _open_complaints_subquery(self):
        """Build open complaints count subquery."""
        return (
            select(
                ComplaintModel.order_id.label("order_id"),
                func.sum(
                    case(
                        (
                            ComplaintModel.status.in_(OPEN_COMPLAINT_STATUSES),
                            1,
                        ),
                        else_=0,
                    )
                ).label("open_complaints"),
            )
            .group_by(ComplaintModel.order_id)
            .subquery()
        )

    def _completed_order_condition(
        self, responses_subquery
    ) -> ColumnElement[bool]:
        """Return SQL expression for completed orders."""
        return (OrderModel.status == OrderStatus.CLOSED) | (
            func.coalesce(responses_subquery.c.responses, 0)
            >= OrderModel.bloggers_needed
        )

    def _order_status_filter_condition(
        self,
        responses_subquery: Any,
        open_complaints_subquery: Any,
        status_filter: str | None,
    ) -> ColumnElement[bool] | None:
        """Return SQL condition for order status_filter."""
        if not status_filter:
            return None
        open_cnt = func.coalesce(open_complaints_subquery.c.open_complaints, 0)
        completed = self._completed_order_condition(responses_subquery)
        cutoff = datetime.now(self._timezone) - timedelta(
            days=self._thresholds.archive_days
        )
        if status_filter == "complaint":
            return open_cnt > 0
        if status_filter == "active":
            return and_(open_cnt == 0, ~completed)
        if status_filter == "archive":
            return and_(
                open_cnt == 0,
                completed,
                OrderModel.completed_at.isnot(None),
                OrderModel.completed_at < cutoff,
            )
        if status_filter == "completed":
            return and_(
                open_cnt == 0,
                completed,
                or_(
                    OrderModel.completed_at.is_(None),
                    OrderModel.completed_at >= cutoff,
                ),
            )
        return None

    @staticmethod
    def _order_search_condition(search: str) -> ColumnElement[bool]:
        """Return SQL condition for free-text order search."""
        if (number := order_number_condition(search)) is not None:
            return number
        escaped = (
            search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        like_pattern = f"%{escaped}%"
        conditions = [
            func.coalesce(
                AdvertiserProfileModel.brand, UserModel.username
            ).ilike(like_pattern),
            UserModel.username.ilike(like_pattern),
            UserModel.telegram.ilike(like_pattern),
            OrderModel.offer_text.ilike(like_pattern),
            OrderModel.barter_description.ilike(like_pattern),
            OrderModel.product_link.ilike(like_pattern),
            func.cast(OrderModel.order_id, String).ilike(like_pattern),
        ]
        try:
            order_id = UUID(search.strip())
        except ValueError:
            return or_(*conditions)
        return or_(OrderModel.order_id == order_id, *conditions)

    def _is_completed(self, order: OrderModel, responses: int) -> bool:
        """Return True when order is completed."""
        return bool(
            order.status == OrderStatus.CLOSED
            or int(responses) >= int(order.bloggers_needed)
        )

    def _is_archived(
        self, order: OrderModel, is_completed: bool, open_complaints: int
    ) -> bool:
        """Return True when order qualifies for archive."""
        if not is_completed or order.completed_at is None:
            return False
        if open_complaints > 0:
            return False
        cutoff = datetime.now(self._timezone) - timedelta(
            days=self._thresholds.archive_days
        )
        completed_at = order.completed_at
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=timezone.utc)
        return completed_at < cutoff

    def _order_status_label(
        self, order: OrderModel, responses: int, open_complaints: int
    ) -> str:
        """Return derived order status label."""
        if open_complaints > 0:
            return "complaint"
        is_completed = self._is_completed(order, responses)
        if self._is_archived(order, is_completed, open_complaints):
            return "archive"
        if is_completed:
            return "completed"
        return "active"

    def _build_order_row(
        self,
        now: datetime,
        order: OrderModel,
        responses: int,
        open_complaints: int,
        advertiser_name: str,
        advertiser_telegram: str | None = None,
        dispatched_count: int = 0,
        accepted_count: int = 0,
        progress: OrderProgress | None = None,
    ) -> dict:
        """Build order list row for UI/API."""
        status_label = self._order_status_label(
            order, responses, open_complaints
        )
        return {
            "order_id": str(order.order_id),
            "advertiser_id": str(order.advertiser_id),
            "advertiser": advertiser_name,
            "offer_text": order.offer_text,
            "advertiser_telegram": advertiser_telegram,
            "status_label": status_label,
            "picked_count": progress.picked_count
            if progress
            else int(responses),
            "transferred_count": progress.transferred_count
            if progress
            else None,
            "manual_transferred_count": progress.manual_count
            if progress
            else 0,
            "needed_count": int(order.bloggers_needed),
            "dispatched_count": int(dispatched_count),
            "accepted_count": int(accepted_count),
            "created_at": order.created_at,
            "status_age_hours": self._status_age_hours(now, order),
            "has_problem": open_complaints > 0,
        }

    def _status_age_hours(self, now: datetime, order: OrderModel) -> float:
        """Return time spent in current status in hours."""
        reference = order.completed_at or order.created_at
        return order_age_hours(now, reference)

    def _progress_ratio(self, responses: int, needed: int) -> float:
        """Return progress ratio for order completion."""
        if needed <= 0:
            return 0.0
        return min(float(responses) / float(needed), 1.0)

    def _user_status_label(self, status: UserStatus) -> str:
        """Return human-readable user status label."""
        if status in (UserStatus.ACTIVE, UserStatus.BOT_BLOCKED):
            return status.value
        return "limited"
