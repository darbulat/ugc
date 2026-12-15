"""Use real dispatch and transfer queries without sending any messages."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from ugc_bot.domain.entities import Order
from ugc_bot.domain.enums import OrderStatus, OrderType
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.repositories.interactions import (
    SqlAlchemyOfferDispatchRepository,
)
from ugc_bot.infrastructure.db.repositories.orders import (
    SqlAlchemyOrderRepository,
)


@pytest.mark.asyncio
async def test_reserve_access_needs_same_creator_order_client_and_receipt(
    session_factory,
):
    repo = SqlAlchemyOfferDispatchRepository(session_factory)
    orders = SqlAlchemyOrderRepository(session_factory)
    now = datetime.now(timezone.utc)
    client, creator, other = uuid4(), uuid4(), uuid4()
    scope, expected = set(), set()
    for status, state, source, receiver, allowed in (
        (OrderStatus.ACTIVE, "sent", "reserve", client, True),
        (OrderStatus.CLOSED, "sent", "reserve", client, True),
        (OrderStatus.DELETED, "sent", "reserve", client, False),
        (OrderStatus.ACTIVE, "sent", "reserve", other, False),
        (OrderStatus.ACTIVE, "sent", "counteroffer", client, False),
        (OrderStatus.ACTIVE, "unknown", "reserve", client, False),
        (OrderStatus.ACTIVE, "sending", "reserve", client, False),
        (OrderStatus.ACTIVE, "failed", "reserve", client, False),
    ):
        oid = uuid4()
        scope.add(oid)
        if allowed:
            expected.add(oid)
        await orders.save(
            Order(
                oid,
                client,
                OrderType.UGC_ONLY,
                "https://example.test",
                "Test",
                None,
                100,
                1,
                status,
                now,
            )
        )
        async with session_factory.begin() as db:
            await db.execute(
                TRANSFERS.insert().values(
                    transfer_id=uuid4(),
                    order_id=oid,
                    client_id=receiver,
                    creator_id=creator,
                    source=source,
                    state=state,
                    operator="test",
                    started_at=now,
                    attempt_token=uuid4(),
                    contact={},
                    requested_price=0,
                    currency="RUB",
                    sent_at=now if state == "sent" else None,
                    provider_reference=str(uuid4())
                    if state == "sent"
                    else None,
                )
            )
    assert await repo.sent_reserve_order_ids(creator, scope) == expected
    assert not await repo.sent_reserve_order_ids(other, scope)
    assert not await repo.sent_reserve_order_ids(creator, scope - expected)
