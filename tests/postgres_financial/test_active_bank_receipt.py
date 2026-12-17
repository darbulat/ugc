"""A dated receipt never reactivates an order or simulates checkout."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from tests.postgres_financial.test_offer_links import campaign as _campaign
from tests.postgres_financial.test_offer_links import intake_env as _intake
from ugc_bot.admin.business_metrics import paid_orders
from ugc_bot.application.services.offer_response_service import (
    OfferResponseService,
)
from ugc_bot.infrastructure.db.models import (
    OfferDispatchModel,
    OrderModel,
    PaymentModel,
)
from ugc_bot.infrastructure.db.order_bank_transfers import (
    FIRST_ORDER,
    MSK,
    bank_transfer_view,
    parse_bank_details,
    record_bank_transfer,
)

campaign = _campaign
intake_env = _intake


@pytest.mark.asyncio
async def test_active_receipt_preserves_offer_link_and_counts_once(campaign):
    c = campaign
    await c.service.record_offer_sent(c.oid, c.uid)
    service = OfferResponseService(
        c.service.order_repo,
        c.service.offer_dispatch_repo,
        transaction_manager=c.tm,
    )
    assert (await service.respond_and_finalize(c.oid, c.uid)).accepted
    link = (await c.view())["link"]
    assert link
    day = (datetime.now(MSK) - timedelta(days=1)).date()
    details = parse_bank_details(
        dict(
            amount="2550,50",
            document_number=" 01-x ",
            paid_on=day.isoformat(),
            confirmed="yes",
        )
    )
    assert details["amount_minor"] == 255050
    async with c.tm.transaction() as db:
        order = await db.get(OrderModel, c.oid)
        status = order.status
        assert order.complimentary
        original = order.created_at
        order.created_at = FIRST_ORDER - timedelta(seconds=1)
        await db.flush()
        assert await bank_transfer_view(db, c.oid) is None
        order.created_at = max(
            original.replace(tzinfo=timezone.utc), FIRST_ORDER
        )
        await db.flush()
        assert (await bank_transfer_view(db, c.oid))["manual"]
        assert not await record_bank_transfer(db, c.oid, 255050, "operator")

    async def save():
        async with c.tm.transaction() as db:
            return await record_bank_transfer(
                db, c.oid, admin="operator", **details
            )

    assert all(await asyncio.gather(save(), save()))
    async with c.tm.transaction() as db:
        assert not await record_bank_transfer(
            db, c.oid, admin="operator", **(details | dict(amount_minor=1))
        )
        order = await db.get(OrderModel, c.oid)
        assert order.status == status and order.complimentary
        assert await db.scalar(
            select(OfferDispatchModel.in_offer).where(
                OfferDispatchModel.order_id == c.oid,
                OfferDispatchModel.blogger_id == c.uid,
            )
        )
        assert not await db.scalar(
            select(PaymentModel.payment_id).where(
                PaymentModel.order_id == c.oid
            )
        )
        from ugc_bot.infrastructure.db.repositories.client_order_views import (
            SqlAlchemyClientOrderViewRepository,
        )

        overview = await SqlAlchemyClientOrderViewRepository()._summary(
            order, db
        )
        assert overview["payment_state"] == "paid"
        assert overview["total_minor"] == 255050
        receipts = paid_orders()
        row = (
            await db.execute(
                select(receipts).where(receipts.c.order_id == c.oid)
            )
        ).one()
        assert (
            row.amount == Decimal("2550.50")
            and row.paid_at.astimezone(MSK).date() == day
        )
        assert (await bank_transfer_view(db, c.oid))[
            "document_number"
        ] == "01-x"
    assert (await c.view())["link"] == link


@pytest.mark.parametrize(
    "changes",
    [
        dict(confirmed="no"),
        dict(document_number="  "),
        dict(amount="0"),
        dict(amount="10.001"),
        dict(paid_on="9999-12-31"),
    ],
)
def test_bank_input_guards(changes):
    fields = dict(
        confirmed="yes", amount="100", document_number="1", paid_on="2025-01-01"
    )
    with pytest.raises(ValueError):
        parse_bank_details(fields | changes)


def test_upgrade_existing_bank_table_and_protect_dated_receipts(
    financial_pg_engine,
):
    import os
    import subprocess
    import sys

    from sqlalchemy import inspect, text

    from tests.helpers.financial_environment import isolated_financial_database

    with isolated_financial_database(
        os.environ["FINANCIAL_TEST_DATABASE_URL"]
    ) as engine:

        def migrate(action, revision):
            return subprocess.run(
                [sys.executable, "-m", "alembic", action, revision],
                env=dict(
                    os.environ,
                    DATABASE_URL=engine.url.render_as_string(
                        hide_password=False
                    ),
                ),
                capture_output=True,
                timeout=60,
            )

        assert migrate("downgrade", "0163_creator_work_cities").returncode == 0
        table = "order_bank_transfer_receipts"
        assert "paid_at" not in {
            col["name"] for col in inspect(engine).get_columns(table)
        }
        assert migrate("upgrade", "head").returncode == 0
        with engine.begin() as db:
            client = db.scalar(
                text(
                    "insert into "
                    "users(messenger_type, username, "
                    "status) values ('telegram','receipt','active') "
                    "returning user_id"
                )
            )
            order = db.scalar(
                text(
                    "insert into orders(advertiser_id,product_link,offer_text,"
                    "price,bloggers_needed,status) "
                    "values (:client,'demo','demo',1,1,'active') "
                    "returning order_id"
                ),
                dict(client=client),
            )
            db.execute(
                text(
                    "insert into "
                    "order_bank_transfer_receipts("
                    "order_id,amount_minor,currency,"
                    "recorded_by,paid_at,document_number) "
                    "values (:i,100,'RUB','operator',now(),'01')"
                ),
                dict(i=order),
            )
        result = migrate("downgrade", "0163_creator_work_cities")
        assert (
            result.returncode
            and b"Preserve recorded bank transfers" in result.stderr
        )


@pytest.mark.asyncio
async def test_payment_attempt_blocks_manual_confirmation(campaign):
    from ugc_bot.domain.enums import PaymentStatus

    c = campaign
    async with c.tm.transaction() as db:
        payment = PaymentModel(
            order_id=c.oid,
            provider="manual",
            status=PaymentStatus.PENDING,
            amount=2500,
            currency="RUB",
            external_id="synthetic-pending",
        )
        db.add(payment)
        await db.flush()
        assert await bank_transfer_view(db, c.oid) is None
        payment.status = PaymentStatus.PAID
        await db.flush()
        assert await bank_transfer_view(db, c.oid) is None
