"""Administrative receipts for bank transfers on closed browser orders."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ugc_bot.domain.enums import OrderStatus, PaymentStatus
from ugc_bot.infrastructure.db.base import Base
from ugc_bot.infrastructure.db.browser_checkout_models import (
    ACTIVE_STATES,
    BROWSER_ATTEMPTS,
    browser_only,
)
from ugc_bot.infrastructure.db.models import OrderModel, PaymentModel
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
        nullable=False,
        unique=True,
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
    return dict(candidate, recorded_at=None) if candidate else None


async def record_bank_transfer(
    session: AsyncSession, order_id: UUID, amount_minor: int, admin: str
) -> bool:
    # Share the order lock used by checkout and lifecycle updates.
    await session.execute(
        sa.select(OrderModel.order_id)
        .where(OrderModel.order_id == order_id)
        .with_for_update()
    )
    view = await bank_transfer_view(session, order_id)
    if view is None or view["amount_minor"] != amount_minor:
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
