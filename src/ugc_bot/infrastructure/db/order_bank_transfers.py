"""Record bank transfers without creating provider captures or assignments."""

import re
from datetime import datetime, time, timezone
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ugc_bot.domain.enums import OrderStatus, PaymentStatus
from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.browser_checkout_models import (
    ACTIVE_STATES,
    BROWSER_ATTEMPTS,
    browser_only,
)
from ugc_bot.infrastructure.db.models import (
    OrderItemModel,
    OrderModel,
    PaymentModel,
)
from ugc_bot.infrastructure.db.repositories.browser_checkout import (
    unresolved_telegram_payment,
)

BANK_TRANSFERS = sa.Table(
    "order_bank_transfer_receipts",
    Base.metadata,
    sa.Column(
        "order_id", sa.Uuid, sa.ForeignKey("orders.order_id"), primary_key=True
    ),
    sa.Column(
        "invoice_attempt_id",
        sa.Uuid,
        sa.ForeignKey("browser_checkout_attempts.attempt_id"),
        nullable=True,
        unique=True,
    ),
    sa.Column("paid_at", sa.DateTime(timezone=True)),
    sa.Column("document_number", sa.String(100)),
    sa.Column("comment", sa.String(1000)),
    sa.CheckConstraint(
        "(invoice_attempt_id IS NOT NULL AND paid_at IS NULL "
        "AND document_number IS NULL) OR "
        "(invoice_attempt_id IS NULL AND paid_at IS NOT NULL "
        "AND document_number IS NOT NULL "
        "AND length(trim(document_number)) > 0)",
        name="ck_bank_receipt_source",
    ),
    sa.Column("amount_minor", sa.BigInteger, nullable=False),
    sa.Column("currency", sa.String(3), nullable=False),
    sa.Column("recorded_by", sa.String(100), nullable=False),
    sa.Column(
        "recorded_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.CheckConstraint(
        "amount_minor > 0 AND currency = 'RUB'",
        name="ck_bank_transfer_receipt_amount",
    ),
)


MSK = ZoneInfo("Europe/Moscow")
FIRST_ORDER = datetime(2026, 12, 1, tzinfo=MSK)


def parse_bank_details(form):
    amount = str(form.get("amount", "")).strip().replace(",", ".")
    number = str(form.get("document_number", "")).strip()
    comment = str(form.get("comment", "")).strip()
    paid = datetime.strptime(str(form.get("paid_on", "")), "%Y-%m-%d").date()
    if (
        form.get("confirmed") != "yes"
        or not re.fullmatch(r"[0-9]{1,14}(?:[.][0-9]{1,2})?", amount)
        or Decimal(amount) <= 0
        or not 1 <= len(number) <= 100
        or len(comment) > 1000
        or paid > datetime.now(MSK).date()
    ):
        raise ValueError("invalid_bank_transfer")
    return dict(
        amount_minor=int(Decimal(amount) * 100),
        paid_at=datetime.combine(paid, time.min, tzinfo=MSK).astimezone(
            timezone.utc
        ),
        document_number=number,
        comment=comment or None,
    )


def _can_record(order_id):
    return sa.select(OrderModel.order_id).where(
        OrderModel.order_id == order_id,
        OrderModel.created_at >= FIRST_ORDER,
        OrderModel.status.in_([OrderStatus.ACTIVE, OrderStatus.CLOSED]),
        OrderModel.currency == "RUB",
        sa.or_(
            OrderModel.complimentary.is_(True),
            OrderModel.financial_version.is_(None),
        ),
        ~sa.exists().where(
            OrderItemModel.order_id == order_id,
            OrderItemModel.captured_at.is_not(None),
        ),
        ~sa.exists().where(
            BROWSER_ATTEMPTS.c.order_id == order_id,
            BROWSER_ATTEMPTS.c.state.in_((*ACTIVE_STATES, "paid")),
        ),
        ~unresolved_telegram_payment(order_id),
        ~sa.exists().where(
            PaymentModel.order_id == order_id,
            sa.or_(
                PaymentModel.status != PaymentStatus.FAILED,
                PaymentModel.captured_minor.is_not(None),
                PaymentModel.paid_at.is_not(None),
            ),
        ),
    )


async def bank_transfer_view(session: AsyncSession, order_id: UUID):
    receipt = (
        (
            await session.execute(
                sa.select(BANK_TRANSFERS).where(
                    BANK_TRANSFERS.c.order_id == order_id
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if receipt is not None:
        return dict(receipt)

    attempts = BROWSER_ATTEMPTS
    latest = (
        sa.select(
            attempts.c.attempt_id,
            attempts.c.order_id,
            attempts.c.state,
            attempts.c.test_mode,
            attempts.c.amount_minor,
        )
        .where(attempts.c.order_id == order_id)
        .order_by(attempts.c.created_at.desc(), attempts.c.attempt_id.desc())
        .limit(1)
        .subquery()
    )
    candidate = (
        (
            await session.execute(
                sa.select(
                    latest.c.attempt_id.label("invoice_attempt_id"),
                    latest.c.amount_minor,
                )
                .join(OrderModel, OrderModel.order_id == latest.c.order_id)
                .where(
                    OrderModel.status == OrderStatus.CLOSED,
                    OrderModel.complimentary.is_(True),
                    OrderModel.financial_version.is_not(None),
                    OrderModel.currency == "RUB",
                    browser_only(order_id),
                    latest.c.test_mode.is_(False),
                    latest.c.state == "canceled",
                    ~sa.exists().where(
                        attempts.c.order_id == order_id,
                        attempts.c.state.in_((*ACTIVE_STATES, "paid")),
                    ),
                    ~unresolved_telegram_payment(order_id),
                    ~sa.exists().where(
                        PaymentModel.order_id == order_id,
                        (PaymentModel.status == PaymentStatus.PAID)
                        | PaymentModel.captured_minor.is_not(None)
                        | PaymentModel.paid_at.is_not(None),
                    ),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if candidate:
        return dict(candidate, recorded_at=None)
    if await session.scalar(_can_record(order_id)):
        return dict(
            manual=True,
            recorded_at=None,
            today=datetime.now(MSK).date().isoformat(),
        )
    return None


async def record_bank_transfer(
    session: AsyncSession,
    order_id: UUID,
    amount_minor: int,
    admin: str,
    **details,
) -> bool:
    # Share the order lock used by checkout and lifecycle updates.
    await session.execute(
        sa.select(OrderModel.order_id)
        .where(OrderModel.order_id == order_id)
        .with_for_update()
    )
    view = await bank_transfer_view(session, order_id)
    if view is None:
        return False
    if view.get("manual") or view.get("paid_at"):
        if (
            not details
            or not details.get("document_number")
            or not 0 < amount_minor < 10**16
            or details["paid_at"].astimezone(MSK).date()
            > datetime.now(MSK).date()
        ):
            return False
        if view["recorded_at"]:
            return view["amount_minor"] == amount_minor and all(
                view[k] == v for k, v in details.items()
            )
        await session.execute(
            BANK_TRANSFERS.insert().values(
                order_id=order_id,
                amount_minor=amount_minor,
                currency="RUB",
                recorded_by=admin,
                **details,
            )
        )
        return True
    if details or view["amount_minor"] != amount_minor:
        return False
    if view["recorded_at"] is None:
        await session.execute(
            BANK_TRANSFERS.insert().values(
                order_id=order_id,
                invoice_attempt_id=view["invoice_attempt_id"],
                amount_minor=amount_minor,
                currency="RUB",
                recorded_by=admin,
            )
        )
    return True
