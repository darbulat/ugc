"""Caller-transaction workflow repository.

leases never surround provider I/O."""

import re
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5

from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    exists,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ugc_bot.application.customer_request_admin_text import (
    customer_request_admin_pages,
)
from ugc_bot.application.order_summary_admin_text import (
    is_order_summary_review,
    order_summary_admin_text,
)
from ugc_bot.domain.enums import AuditAction, OrderStatus, PaymentStatus
from ugc_bot.infrastructure.db.browser_checkout_models import (
    BROWSER_ATTEMPTS,
    browser_payment_active,
)
from ugc_bot.infrastructure.db.checkout_models import (
    AUTHORIZATIONS,
    INBOX,
    REVIEWS,
)
from ugc_bot.infrastructure.db.customer_workflow_models import (
    INTENTS,
    JOBS,
    REQUESTS,
    SERIES,
)
from ugc_bot.infrastructure.db.dispatch_control import CONTROLS
from ugc_bot.infrastructure.db.models import (
    AdvertiserProfileModel,
    AuditLogModel,
    InteractionModel,
    OfferDispatchModel,
    OrderModel,
    OutboxEventModel,
    PaymentModel,
    UserModel,
)
from ugc_bot.infrastructure.db.order_bank_transfers import (
    BANK_TRANSFERS,
    FIRST_ORDER,
)
from ugc_bot.infrastructure.db.order_funnel_models import FUNNEL
from ugc_bot.infrastructure.db.reminder_coordination import (
    CLIENT_REMINDER,
    lock_customer_reminders,
    moscow_day_start,
)
from ugc_bot.infrastructure.db.repositories.financial_capture import PROVIDER
from ugc_bot.infrastructure.db.repositories.financial_items import (
    SqlAlchemyFinancialItemRepository,
    _session,
)

_CUSTOMER_CANCELLED = "customer_cancelled_unpaid_order"
_LEGACY_ADMIN_PART = re.compile(r"\d+/([1-9]\d*)\n")


class SqlAlchemyCustomerWorkflowRepository:
    async def actor(self, user_id: UUID, *, session: object) -> dict:
        db = _session(session)
        user = (
            (
                await db.execute(
                    select(UserModel.__table__)
                    .where(UserModel.user_id == user_id)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if user is None:
            return {}
        advertiser = await db.scalar(
            select(AdvertiserProfileModel.user_id).where(
                AdvertiserProfileModel.user_id == user_id
            )
        )
        return dict(user) | {
            "advertiser": advertiser is not None,
            "channel": str(user["messenger_type"]),
        }

    async def owns_order(
        self, user_id: UUID, order_id: UUID, *, session: object
    ) -> bool:
        return (
            await _session(session).scalar(
                select(OrderModel.order_id).where(
                    OrderModel.order_id == order_id,
                    OrderModel.advertiser_id == user_id,
                )
            )
            is not None
        )

    async def payment_state(self, order_id: UUID, *, session: object) -> str:
        """Keep failed attempts eligible for unpaid-order workflows."""
        state = await self.order_list_payment_state(order_id, session=session)
        return "unpaid" if state == "failed" else state

    async def order_list_payment_state(
        self, order_id: UUID, *, session: object, display_receipts=False
    ) -> str:
        """Classify saved payment facts for display in the customer's list."""
        payment = exists().where(PaymentModel.order_id == order_id)
        paid = payment.where(
            or_(
                PaymentModel.status == PaymentStatus.PAID,
                PaymentModel.paid_at.is_not(None),
                PaymentModel.captured_minor > 0,
            )
        )
        # Issuance of a native invoice does not start a payment attempt.
        invoice_only = and_(
            PaymentModel.financial_version.is_not(None),
            PaymentModel.provider == PROVIDER,
            PaymentModel.external_id == f"intent:{order_id}",
        )
        pending = payment.where(
            PaymentModel.status == PaymentStatus.PENDING, ~invoice_only
        )
        processing = (
            exists().where(
                AUTHORIZATIONS.c.order_id == order_id,
                ~exists().where(
                    REVIEWS.c.authorization_id
                    == AUTHORIZATIONS.c.authorization_id
                ),
            )
            | exists().where(INBOX.c.order_id == order_id)
            | browser_payment_active(order_id)
            | pending
        )
        failed = payment.where(
            PaymentModel.status == PaymentStatus.FAILED
        ) | exists().where(
            BROWSER_ATTEMPTS.c.order_id == order_id,
            BROWSER_ATTEMPTS.c.state == "failed",
        )
        labels = []
        if display_receipts:
            receipt = exists().where(
                BANK_TRANSFERS.c.order_id == order_id,
                OrderModel.order_id == BANK_TRANSFERS.c.order_id,
                OrderModel.created_at >= FIRST_ORDER,
            )
            free = exists().where(
                OrderModel.order_id == order_id,
                OrderModel.complimentary.is_(True),
            )
            labels = [(receipt, "paid"), (free, "complimentary")]
        state = case(
            *labels,
            (paid, "paid"),
            (processing, "processing"),
            (failed, "failed"),
            else_="unpaid",
        )
        return (await _session(session).execute(select(state))).scalar_one()

    async def customer_cancelled_orders(
        self, order_ids: list[UUID], *, session: object
    ) -> set[UUID]:
        return set(
            await _session(session).scalars(
                select(AuditLogModel.entity_id).where(
                    AuditLogModel.entity_type == "order",
                    AuditLogModel.entity_id.in_(order_ids),
                    AuditLogModel.new_values["reason"].as_string()
                    == _CUSTOMER_CANCELLED,
                )
            )
        )

    async def cancel_unpaid_order(
        self,
        user_id: UUID,
        order_id: UUID,
        at: datetime,
        *,
        confirm: bool,
        session: object,
    ) -> str:
        db = _session(session)
        # Same user -> advisory order -> row lock order as native checkout.
        if confirm:
            await SqlAlchemyFinancialItemRepository().lock_order(
                order_id, session=db
            )
        order = await db.get(OrderModel, order_id, with_for_update=confirm)
        if order is None or order.advertiser_id != user_id:
            raise PermissionError("customer_order_forbidden")
        if (
            order.status == OrderStatus.CLOSED
            and await self.customer_cancelled_orders([order_id], session=db)
        ):
            return "cancelled"
        if order.status != OrderStatus.NEW or order.complimentary:
            return "unavailable"
        if await db.scalar(
            select(
                exists().where(CONTROLS.c.order_id == order_id)
                | exists().where(OfferDispatchModel.order_id == order_id)
                | exists().where(
                    OutboxEventModel.aggregate_id == str(order_id),
                    OutboxEventModel.event_type == "order.activated",
                )
            )
        ):
            return "unavailable"
        payment_state = await self.payment_state(order_id, session=db)
        if payment_state != "unpaid":
            return payment_state
        if not confirm:
            return "confirm"
        order.status = OrderStatus.CLOSED
        order.dispatch_stopped = True
        order.completed_at = at
        order.updated_at = at
        db.add(
            AuditLogModel(
                entity_type="order",
                entity_id=order_id,
                action=AuditAction.UPDATE,
                old_values={"status": OrderStatus.NEW.value},
                new_values={
                    "status": OrderStatus.CLOSED.value,
                    "reason": _CUSTOMER_CANCELLED,
                },
                changed_by=user_id,
                changed_at=at,
            )
        )
        return "cancelled"

    async def order_created_at(
        self, user_id: UUID, order_id: UUID, *, session: object
    ) -> datetime | None:
        return await _session(session).scalar(
            select(OrderModel.created_at).where(
                OrderModel.order_id == order_id,
                OrderModel.advertiser_id == user_id,
            )
        )

    async def blogger_on_order(
        self, blogger_id: UUID, order_id: UUID, *, session: object
    ) -> bool:
        return (
            await _session(session).scalar(
                select(InteractionModel.interaction_id)
                .where(
                    InteractionModel.order_id == order_id,
                    InteractionModel.blogger_id == blogger_id,
                )
                .limit(1)
            )
            is not None
        )

    async def request(
        self, user_id: UUID, kind: str, key: str, *, session: object
    ) -> dict | None:
        row = (
            (
                await _session(session).execute(
                    select(REQUESTS).where(
                        REQUESTS.c.user_id == user_id,
                        REQUESTS.c.kind == kind,
                        REQUESTS.c.operation_key == key,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def save_request(self, values: dict, *, session: object) -> None:
        # expanded_at NULL is the durable notification intent, same transaction.
        await _session(session).execute(insert(REQUESTS).values(**values))

    async def requests(
        self, user_id: UUID, order_id: UUID, *, session: object
    ) -> list[dict]:
        rows = (
            (
                await _session(session).execute(
                    select(REQUESTS)
                    .where(
                        REQUESTS.c.user_id == user_id,
                        REQUESTS.c.order_id == order_id,
                        REQUESTS.c.kind == "support",
                    )
                    .order_by(REQUESTS.c.created_at.desc())
                    .limit(100)
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    async def support_status(
        self, request_id: UUID, state: str, *, session: object
    ) -> None:
        found = await _session(session).scalar(
            update(REQUESTS)
            .where(
                REQUESTS.c.request_id == request_id,
                REQUESTS.c.kind == "support",
            )
            .values(state=state)
            .returning(REQUESTS.c.request_id)
        )
        if found is None:
            raise ValueError("customer_request_not_found")

    async def series(self, user_id: UUID, *, session: object) -> dict | None:
        row = (
            (
                await _session(session).execute(
                    select(SERIES)
                    .where(SERIES.c.user_id == user_id)
                    .order_by(SERIES.c.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def intent_series(
        self, user_id: UUID, intent_id: UUID, *, session: object
    ) -> UUID | None:
        return await _session(session).scalar(
            select(INTENTS.c.series_id).where(
                INTENTS.c.user_id == user_id,
                INTENTS.c.intent_id == intent_id,
            )
        )

    async def has_older_paid_series(
        self, user_id: UUID, since: datetime, *, session: object
    ) -> bool:
        return (
            await _session(session).scalar(
                select(SERIES.c.series_id)
                .where(
                    SERIES.c.user_id == user_id,
                    SERIES.c.created_at < since,
                    SERIES.c.stop_reason.in_(("paid", "launched")),
                )
                .limit(1)
            )
            is not None
        )

    async def intent_recorded_at(
        self, user_id: UUID, intent_id: UUID, *, session: object
    ) -> datetime | None:
        return await _session(session).scalar(
            select(INTENTS.c.recorded_at).where(
                INTENTS.c.user_id == user_id,
                INTENTS.c.intent_id == intent_id,
            )
        )

    async def intent_after_latest_payment(
        self,
        user_id: UUID,
        intent_id: UUID,
        since: datetime,
        *,
        session: object,
    ) -> bool:
        boundary = await _session(session).scalar(
            select(func.max(SERIES.c.stopped_at)).where(
                SERIES.c.user_id == user_id,
                SERIES.c.stop_reason.in_(("paid", "launched")),
                SERIES.c.created_at < since,
            )
        )
        registered = await self.intent_recorded_at(
            user_id, intent_id, session=session
        )
        return (
            boundary is not None
            and registered is not None
            and registered > boundary
        )

    async def intent_opened_at(
        self, user_id: UUID, intent_id: UUID, *, session: object
    ) -> datetime | None:
        return await _session(session).scalar(
            select(func.min(FUNNEL.c.recorded_at)).where(
                FUNNEL.c.client_id == user_id,
                FUNNEL.c.funnel_id == intent_id,
                FUNNEL.c.stage == "opened",
            )
        )

    async def intent_order(
        self, user_id: UUID, intent_id: UUID, *, session: object
    ) -> UUID | None:
        return await _session(session).scalar(
            select(FUNNEL.c.order_id).where(
                FUNNEL.c.client_id == user_id,
                FUNNEL.c.funnel_id == intent_id,
                FUNNEL.c.stage == "created",
            )
        )

    async def bind_intent(
        self,
        user_id: UUID,
        intent_id: UUID,
        series_id: UUID,
        at: datetime,
        *,
        session: object,
    ) -> None:
        await _session(session).execute(
            insert(INTENTS)
            .values(
                user_id=user_id,
                intent_id=intent_id,
                series_id=series_id,
                recorded_at=at,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "intent_id"],
                set_={"series_id": series_id},
            )
        )

    async def next_followup(
        self, series_id: UUID, *, session: object
    ) -> dict | None:
        row = (
            (
                await _session(session).execute(
                    select(JOBS.c.stage, JOBS.c.due_at)
                    .where(
                        JOBS.c.series_id == series_id, JOBS.c.state == "ready"
                    )
                    .order_by(JOBS.c.stage)
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    @staticmethod
    def _relevant_payment(since: datetime, order_id: UUID | None):
        # A payment for this order or a payment during the current series.
        # This operational snapshot never changes financial rights.
        capture = aliased(OutboxEventModel)
        observed_since = (
            select(capture.event_id)
            .where(
                capture.aggregate_type == "order",
                capture.aggregate_id == cast(OrderModel.order_id, String),
                capture.event_type == "financial.client_snapshot_requested",
                capture.payload["payment_id"].as_string()
                == cast(PaymentModel.payment_id, String),
                capture.created_at >= since,
            )
            .exists()
        )
        relevant_payment = [
            PaymentModel.paid_at >= since,
            and_(
                PaymentModel.paid_at.is_(None),
                PaymentModel.created_at >= since,
            ),
            observed_since,
        ]
        if order_id is not None:
            relevant_payment.append(OrderModel.order_id == order_id)
        return or_(*relevant_payment)

    async def has_relevant_payment(
        self,
        user_id: UUID,
        since: datetime,
        *,
        order_id: UUID | None = None,
        session: object,
    ) -> bool:
        return (
            await _session(session).scalar(
                select(PaymentModel.payment_id)
                .join(OrderModel, OrderModel.order_id == PaymentModel.order_id)
                .where(
                    OrderModel.advertiser_id == user_id,
                    PaymentModel.status == "paid",
                    self._relevant_payment(since, order_id),
                )
                .limit(1)
            )
            is not None
        )

    async def followup_stop(
        self,
        user_id: UUID,
        since: datetime,
        *,
        order_id: UUID | None = None,
        fallback: datetime,
        session: object,
    ) -> tuple[str, datetime] | None:
        # V1 capture outbox creation uses the database clock, unlike its
        # provider timestamp. Legacy payments use the server's paid_at.
        rows = (
            await _session(session).execute(
                select(
                    PaymentModel.payment_id,
                    PaymentModel.financial_version,
                    PaymentModel.paid_at,
                    func.max(OutboxEventModel.created_at),
                )
                .join(OrderModel, OrderModel.order_id == PaymentModel.order_id)
                .outerjoin(
                    OutboxEventModel,
                    and_(
                        OutboxEventModel.aggregate_type == "order",
                        OutboxEventModel.aggregate_id
                        == cast(OrderModel.order_id, String),
                        OutboxEventModel.event_type
                        == "financial.client_snapshot_requested",
                        OutboxEventModel.payload["payment_id"].as_string()
                        == cast(PaymentModel.payment_id, String),
                    ),
                )
                .where(
                    OrderModel.advertiser_id == user_id,
                    PaymentModel.status == "paid",
                    self._relevant_payment(since, order_id),
                )
                .group_by(
                    PaymentModel.payment_id,
                    PaymentModel.financial_version,
                    PaymentModel.paid_at,
                )
            )
        ).all()
        if rows:
            return "paid", max(
                row[3] or (row[2] if row[1] is None else None) or fallback
                for row in rows
            )
        if order_id is None:
            return None

        # A manual launch ends sales nudges without creating a payment.
        order = (
            await _session(session).execute(
                select(
                    func.coalesce(
                        BANK_TRANSFERS.c.paid_at, BANK_TRANSFERS.c.recorded_at
                    ),
                    or_(
                        OrderModel.status.in_(
                            (OrderStatus.ACTIVE, OrderStatus.CLOSED)
                        ),
                        exists().where(CONTROLS.c.order_id == order_id),
                        exists().where(OfferDispatchModel.order_id == order_id),
                        exists().where(
                            OutboxEventModel.aggregate_id == str(order_id),
                            OutboxEventModel.event_type == "order.activated",
                        ),
                    ),
                )
                .select_from(OrderModel)
                .outerjoin(
                    BANK_TRANSFERS,
                    BANK_TRANSFERS.c.order_id == OrderModel.order_id,
                )
                .where(
                    OrderModel.order_id == order_id,
                    OrderModel.advertiser_id == user_id,
                )
            )
        ).one_or_none()
        if order is None:
            return None
        recorded_at, launched = order
        if recorded_at is not None:
            return "paid", recorded_at
        return ("launched", fallback) if launched else None

    async def save_series(self, values: dict, *, session: object) -> None:
        await _session(session).execute(
            insert(SERIES)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["series_id"],
                set_={
                    key: value
                    for key, value in values.items()
                    if key not in ("series_id", "user_id", "created_at")
                },
            )
        )

    async def schedule(self, series: dict, *, session: object) -> None:
        db = _session(session)
        for stage, hours in enumerate((1, 24, 72), 1):
            values = dict(
                job_id=uuid5(series["series_id"], str(stage)),
                series_id=series["series_id"],
                recipient_id=series["user_id"],
                stage=stage,
                generation=series["generation"],
                due_at=series["last_activity_at"] + timedelta(hours=hours),
                state="ready",
            )
            await db.execute(
                insert(JOBS)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["series_id", "stage"],
                    set_={key: values[key] for key in ("generation", "due_at")},
                    where=JOBS.c.state == "ready",
                )
            )

    async def expand_admin(self, at: datetime, *, session: object) -> None:
        db = _session(session)
        admins = (
            await db.scalars(
                select(UserModel.user_id).where(
                    UserModel.admin.is_(True), UserModel.status == "active"
                )
            )
        ).all()
        if not admins:
            return
        sources = (
            (
                await db.execute(
                    select(REQUESTS)
                    .where(REQUESTS.c.expanded_at.is_(None))
                    .limit(100)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .all()
        )
        for source in sources:
            pages = (
                [order_summary_admin_text(source)]
                if is_order_summary_review(source)
                else customer_request_admin_pages(source)
            )
            for admin in admins:
                await self._enqueue_admin_pages(
                    db, source["request_id"], admin, pages, at
                )
            await db.execute(
                update(REQUESTS)
                .where(REQUESTS.c.request_id == source["request_id"])
                .values(expanded_at=at)
            )

    async def _enqueue_admin_pages(
        self,
        db: AsyncSession,
        request_id: UUID,
        admin: UUID,
        pages: list[str],
        at: datetime,
        *,
        start: int = 0,
    ) -> None:
        for part, text in enumerate(pages[start:], start):
            await db.execute(
                insert(JOBS)
                .values(
                    job_id=uuid5(request_id, f"{admin}:{part}"),
                    request_id=request_id,
                    recipient_id=admin,
                    part=part,
                    text=text,
                    due_at=at,
                    state="ready",
                )
                .on_conflict_do_nothing(
                    index_elements=["request_id", "recipient_id", "part"]
                )
            )

    async def claim(
        self,
        at: datetime,
        lease_seconds: int,
        *,
        session: object,
        include_followups: bool = True,
    ) -> dict | None:
        db = _session(session)
        # A crashed send may have reached the provider. Expiration
        # quarantines it.
        await db.execute(
            update(JOBS)
            .where(
                JOBS.c.state == "sending",
                JOBS.c.lease_until <= at,
            )
            .values(state="unknown", reason="delivery_lease_expired")
        )
        expired = (
            (
                await db.execute(
                    select(JOBS)
                    .where(JOBS.c.state == "leased", JOBS.c.lease_until <= at)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .all()
        )
        for stale in expired:
            await self.retry_preparation(dict(stale), at, session=session)
        row = (
            (
                await db.execute(
                    select(JOBS)
                    .where(
                        JOBS.c.state == "ready",
                        JOBS.c.due_at <= at,
                        true()
                        if include_followups
                        else JOBS.c.request_id.is_not(None),
                    )
                    .order_by(JOBS.c.due_at, JOBS.c.part, JOBS.c.job_id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        job = dict(row)
        job.update(
            state="leased",
            lease_token=uuid4(),
            lease_until=at + timedelta(seconds=lease_seconds),
        )
        await db.execute(
            update(JOBS)
            .where(JOBS.c.job_id == job["job_id"])
            .values(
                state="leased",
                lease_token=job["lease_token"],
                lease_until=job["lease_until"],
            )
        )
        return job

    async def _followup(
        self, job: dict, at: datetime, *, session: object
    ) -> dict | None:
        db = _session(session)
        series = (
            (
                await db.execute(
                    select(SERIES).where(SERIES.c.series_id == job["series_id"])
                )
            )
            .mappings()
            .one()
        )
        if (
            series["stop_reason"]
            or series["opted_out"]
            or series["generation"] != job["generation"]
        ):
            return None
        order_id = series["order_id"]
        if order_id is not None and await self.customer_cancelled_orders(
            [order_id], session=db
        ):
            await db.execute(
                update(SERIES)
                .where(SERIES.c.series_id == series["series_id"])
                .values(stop_reason="cancelled", stopped_at=at)
            )
            return None
        stop = await self.followup_stop(
            series["user_id"],
            series["created_at"],
            order_id=series["order_id"],
            fallback=at,
            session=session,
        )
        if stop is not None:
            reason, stopped_at = stop
            await db.execute(
                update(SERIES)
                .where(SERIES.c.series_id == series["series_id"])
                .values(stop_reason=reason, stopped_at=stopped_at)
            )
            return None
        profile = await db.scalar(
            select(AdvertiserProfileModel.user_id).where(
                AdvertiserProfileModel.user_id == series["user_id"]
            )
        )
        if profile is None or job["due_at"] > at:
            return None
        return dict(series)

    async def _lease_current(
        self, current: dict, job: dict, at: datetime, *, session: object
    ) -> bool:
        if (
            current["state"] != "leased"
            or current["lease_token"] != job["lease_token"]
        ):
            return False
        if current["lease_until"] <= at:
            await self.retry_preparation(dict(current), at, session=session)
            return False
        return True

    async def _admin_request(self, db, job, user, at):
        if not user["admin"]:
            return None
        source = (
            (
                await db.execute(
                    select(REQUESTS).where(
                        REQUESTS.c.request_id == job["request_id"]
                    )
                )
            )
            .mappings()
            .one()
        )
        part, text = job["part"], job["text"]
        if is_order_summary_review(source):
            return None if part else dict(source, text=text)
        legacy = _LEGACY_ADMIN_PART.match(text or "")
        if legacy is None:
            return dict(source, text=text)
        # Old workers saved raw JSON in numbered chunks. Rebuild unsent parts
        # from the request and keep the same delivery keys and receipts.
        pages = customer_request_admin_pages(source)
        old_total = int(legacy[1])
        if len(pages) > old_total:
            await self._enqueue_admin_pages(
                db,
                source["request_id"],
                job["recipient_id"],
                pages,
                at,
                start=old_total,
            )
        return dict(source, text=pages[part]) if part < len(pages) else None

    async def _admin_context(self, db, job, user, at):
        source = await self._admin_request(db, job, user, at)
        if source is None:
            return None
        result = {
            key: source[key] for key in ("text", "payload", "kind", "order_id")
        }
        if (
            user["messenger_type"] == "telegram"
            and not job["part"]
            and not is_order_summary_review(source)
        ):
            result["requester_telegram_id"] = await db.scalar(
                select(UserModel.telegram_id).where(
                    UserModel.user_id == source["user_id"]
                )
            )
        return result

    async def eligible(
        self,
        job: dict,
        at: datetime,
        *,
        session: object,
        mark_sending: bool = True,
    ) -> dict | None:
        db = _session(session)
        # Activity takes series before delivery rows. Keep the same lock order.
        if job["series_id"]:
            await lock_customer_reminders(db, job["recipient_id"])
            await db.execute(
                select(SERIES.c.series_id)
                .where(SERIES.c.series_id == job["series_id"])
                .with_for_update()
            )
        current = (
            (
                await db.execute(
                    select(JOBS)
                    .where(JOBS.c.job_id == job["job_id"])
                    .with_for_update()
                )
            )
            .mappings()
            .one()
        )
        if not await self._lease_current(
            dict(current), job, at, session=session
        ):
            return None
        user = (
            (
                await db.execute(
                    select(UserModel.__table__).where(
                        UserModel.user_id == job["recipient_id"]
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if not user or user["status"] != "active":
            if job["series_id"]:
                await db.execute(
                    update(SERIES)
                    .where(SERIES.c.series_id == job["series_id"])
                    .values(stop_reason="blocked")
                )
            return None
        result = dict(job)
        if job["request_id"]:
            context = await self._admin_context(db, job, user, at)
            if context is None:
                return None
            result.update(context)
            channel = str(user["messenger_type"])
        else:
            series = await self._followup(job, at, session=session)
            if series is None:
                return None
            result["order_id"] = series["order_id"]
            result["user_id"] = series["user_id"]
            channel = series["channel"]
        address = (
            user["telegram_id"]
            if channel == "telegram"
            else (user["max_chat_id"] or user["max_id"])
        )
        if channel not in ("telegram", "max") or not address:
            return None
        if mark_sending and not await self._begin_delivery(db, job, at):
            return None
        return result | dict(
            channel=channel,
            address=address,
            address_kind="user_id"
            if channel == "max" and not user["max_chat_id"]
            else "chat_id",
            language=user["language"] or "ru",
        )

    async def _begin_delivery(self, db, job: dict, at: datetime) -> bool:
        if job["series_id"] and await self._defer_recent_reminder(db, job, at):
            return False
        await db.execute(
            update(JOBS)
            .where(JOBS.c.job_id == job["job_id"])
            .values(state="sending")
        )
        return True

    async def _defer_recent_reminder(self, db, job: dict, at: datetime) -> bool:
        day_start = moscow_day_start(at)
        sent = await db.scalar(
            select(AuditLogModel.id)
            .where(
                AuditLogModel.entity_type == CLIENT_REMINDER,
                AuditLogModel.entity_id == job["recipient_id"],
                AuditLogModel.changed_at >= day_start,
            )
            .limit(1)
        )
        if sent is None:
            return False
        await db.execute(
            update(JOBS)
            .where(JOBS.c.job_id == job["job_id"])
            .values(
                state="ready",
                due_at=day_start + timedelta(days=1),
                lease_token=None,
                lease_until=None,
            )
        )
        return True

    async def retry_preparation(
        self,
        job: dict,
        at: datetime,
        *,
        session: object,
        retry_after_seconds: int = 0,
    ) -> None:
        reason = job.get("reason") or ""
        try:
            attempt = (
                int(reason.removeprefix("preparation_retry:")) + 1
                if reason.startswith("preparation_retry:")
                else 1
            )
        except ValueError:
            attempt = 1
        await _session(session).execute(
            update(JOBS)
            .where(
                JOBS.c.job_id == job["job_id"],
                JOBS.c.state == "leased",
                JOBS.c.lease_token == job["lease_token"],
            )
            .values(
                state="failed" if attempt >= 3 else "ready",
                reason=f"preparation_retry:{attempt}",
                due_at=at
                + timedelta(seconds=max(30 * attempt, retry_after_seconds)),
                lease_token=None,
                lease_until=None,
            )
        )

    async def retry_before_transport(
        self,
        job: dict,
        at: datetime,
        *,
        session: object,
        retry_after_seconds: int = 0,
    ) -> None:
        # Called in the transaction that marked sending, before any provider
        # call. Revert atomically so preparation retries remain bounded.
        await _session(session).execute(
            update(JOBS)
            .where(
                JOBS.c.job_id == job["job_id"],
                JOBS.c.state == "sending",
                JOBS.c.lease_token == job["lease_token"],
            )
            .values(state="leased")
        )
        await self.retry_preparation(
            job, at, session=session, retry_after_seconds=retry_after_seconds
        )

    async def finish(
        self,
        job: dict,
        state: str,
        reference: str | None,
        reason: str | None,
        *,
        session: object,
    ) -> None:
        db = _session(session)
        if state == "obsolete" and job["series_id"]:
            series = (
                (
                    await db.execute(
                        select(SERIES).where(
                            SERIES.c.series_id == job["series_id"]
                        )
                    )
                )
                .mappings()
                .one()
            )
            if (
                not series["stop_reason"]
                and not series["opted_out"]
                and series["generation"] != job["generation"]
            ):
                await db.execute(
                    update(JOBS)
                    .where(
                        JOBS.c.job_id == job["job_id"],
                        JOBS.c.state == "leased",
                        JOBS.c.lease_token == job["lease_token"],
                    )
                    .values(
                        state="ready",
                        generation=series["generation"],
                        due_at=series["last_activity_at"]
                        + timedelta(hours=(1, 24, 72)[job["stage"] - 1]),
                        lease_token=None,
                        lease_until=None,
                    )
                )
                return
        await db.execute(
            update(JOBS)
            .where(
                JOBS.c.job_id == job["job_id"],
                JOBS.c.state
                == ("leased" if state == "obsolete" else "sending"),
                JOBS.c.lease_token == job["lease_token"],
            )
            .values(state=state, provider_reference=reference, reason=reason)
        )
