import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.order_work_results import OrderWorkResults
from ugc_bot.bot.telegram.order_work_results import deliver_work_result_notices

BASE = "https://bot.example.test"
WORK_LINK = "https://example.test/work"


class Results:
    def __init__(self):
        self.now = datetime(2026, 12, 10, tzinfo=UTC)
        self.order = uuid4()
        self.creator = AuthenticatedMessengerPrincipal(
            uuid4(), "telegram", "11"
        )
        self.client = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "22")
        self.rows = {
            self.creator.user_id: self.make_row(
                self.creator.user_id, days_ago=9
            )
        }
        self.claims = {}
        self.writes = 0
        self.lock = asyncio.Lock()
        self.service = OrderWorkResults(
            self, self, SimpleNamespace(now=lambda: self.now)
        )

    def make_row(self, creator, *, days_ago):
        row = dict(
            order_id=self.order,
            creator_id=creator,
            client_id=self.client.user_id,
            contact_at=self.now - timedelta(days=days_ago),
            order_status="closed",
            creator_offer_card={"title": "Восстанавливающий шампунь"},
            offer_text="Согласованные условия",
            creator_name="Блогер",
            creator_status="active",
            client_status="active",
            creator_chat="11",
            client_chat="22",
            url=None,
        )
        for side in ("client", "creator"):
            for field in ("answer", "answered_at", "reason", "rating"):
                row[f"{side}_{field}"] = None
        return row

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            yield self

    async def user(self, user_id, *, session):
        for who in (self.creator, self.client):
            if user_id == who.user_id:
                return SimpleNamespace(
                    user_id=user_id,
                    status="active",
                    telegram_id=who.external_id,
                    max_id=None,
                )
        return None

    async def lock_order(self, order_id, *, session):
        return order_id if order_id == self.order else None

    async def get(self, order_id, creator_id, *, session):
        return self.rows.get(creator_id) if order_id == self.order else None

    async def list(self, actor_id, order_id, *, session):
        assert order_id == self.order
        if actor_id == self.client.user_id:
            return list(self.rows.values())
        return [self.rows[actor_id]] if actor_id in self.rows else []

    async def save(self, order_id, creator_id, changes, *, session):
        self.rows[creator_id].update(changes)
        self.writes += 1

    async def pending(self, at, *, session):
        # Even with stale scheduler candidates, the send claims must win once.
        return [
            dict(order_id=self.order, recipient_id=who.user_id, audience=side)
            for who, side in (
                (self.creator, "creator"),
                (self.client, "client"),
            )
        ]

    async def claim(self, order_id, recipient_id, audience, at, *, session):
        key = (order_id, recipient_id, audience)
        if key in self.claims:
            return None
        self.claims[key] = None
        return at

    async def acknowledge(
        self, order_id, recipient_id, audience, mid, *, session
    ):
        self.claims[order_id, recipient_id, audience] = mid

    async def answer(self, principal, **answer):
        async with self.transaction() as session:
            return await self.service.answer(
                principal,
                self.order,
                self.creator.user_id,
                session=session,
                **answer,
            )


def telegram():
    async def send(chat_id, **kwargs):
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=1)

    return SimpleNamespace(send_message=AsyncMock(side_effect=send))


@pytest.mark.asyncio
async def test_saving_work_link_completes_once_even_on_identical_retry():
    results = Results()
    assert (await results.answer(results.creator, url=WORK_LINK))[
        "state"
    ] == "worked"
    assert (await results.answer(results.creator, url=WORK_LINK))[
        "url"
    ] == WORK_LINK
    assert results.writes == 1
    bot = telegram()
    await deliver_work_result_notices(results.service, bot, BASE)
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [22]


@pytest.mark.asyncio
async def test_last_delivery_controls_the_only_customer_prompt():
    results, bot = Results(), telegram()
    next_creator = uuid4()
    results.rows[next_creator] = results.make_row(next_creator, days_ago=3)
    await deliver_work_result_notices(results.service, bot, BASE)
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [11]
    results.now += timedelta(days=4)
    await asyncio.gather(
        deliver_work_result_notices(results.service, bot, BASE),
        deliver_work_result_notices(results.service, bot, BASE),
    )
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [11, 22]
    late_creator = uuid4()
    results.rows[late_creator] = results.make_row(late_creator, days_ago=8)
    await deliver_work_result_notices(results.service, bot, BASE)
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_unknown_telegram_delivery_does_not_repeat_after_restart():
    results, bot = Results(), telegram()
    bot.send_message.side_effect = TimeoutError
    await deliver_work_result_notices(results.service, bot, BASE)
    await deliver_work_result_notices(results.service, bot, BASE)
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_both_answers_are_kept_when_they_disagree():
    results = Results()
    pending = await results.answer(results.creator, answer="working")
    assert pending["state"] == "working"
    assert (await results.answer(results.client, answer="worked"))[
        "state"
    ] == "worked"
    disputed = await results.answer(
        results.creator, answer="not_agreed", reason="Не сошлись по условиям"
    )
    assert disputed["state"] == "problem"
    assert disputed["other_answer"] == "worked"
    assert disputed["reason"] == "Не сошлись по условиям"
