import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.order_work_results import (
    OrderWorkResults,
    result_title,
)
from ugc_bot.bot.telegram import order_work_results as runtime
from ugc_bot.bot.telegram.order_work_results import deliver_work_result_notices
from ugc_bot.miniapp.publication_results_api import (
    create_order_work_results_router,
)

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
        if order_id is not None and order_id != self.order:
            return []
        if actor_id == self.client.user_id:
            return list(self.rows.values())
        return [self.rows[actor_id]] if actor_id in self.rows else []

    async def save(self, order_id, creator_id, changes, *, session):
        self.rows[creator_id].update(changes)
        self.writes += 1

    async def pending(self, at, *, session):
        return [self.order]

    async def for_order(self, order_id, *, session):
        return list(self.rows.values())

    async def store_cycle(self, row, values, at, *, session):
        self.rows[row["creator_id"]].update(values)
        for side in ("client", "creator"):
            if values.get(f"{side}_claim"):
                self.claims[values["cycle_id"], side] = None

    async def receipt(self, ids, side, sent_at, *, session):
        for row in self.rows.values():
            if row.get("cycle_id") in ids:
                self.claims[row["cycle_id"], side] = sent_at
                row[f"{side}_sent"] = sent_at
                row["next_at"] = sent_at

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
async def test_link_requests_confirmation_once():
    results = Results()
    assert (await results.answer(results.creator, url=WORK_LINK))[
        "state"
    ] == "confirming"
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
async def test_contacts_have_independent_windows():
    results, bot = Results(), telegram()
    next_creator = uuid4()
    results.rows[next_creator] = results.make_row(next_creator, days_ago=3)
    results.rows[next_creator]["creator_chat"] = "33"
    await deliver_work_result_notices(results.service, bot, BASE)
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [11, 22]
    results.now += timedelta(days=4)
    await asyncio.gather(
        deliver_work_result_notices(results.service, bot, BASE),
        deliver_work_result_notices(results.service, bot, BASE),
    )
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [11, 22, 33, 22]
    late_creator = uuid4()
    results.rows[late_creator] = results.make_row(late_creator, days_ago=8)
    await deliver_work_result_notices(results.service, bot, BASE)
    assert bot.send_message.await_count == 6


@pytest.mark.asyncio
async def test_unknown_telegram_delivery_does_not_repeat_after_restart():
    results, bot = Results(), telegram()
    bot.send_message.side_effect = TimeoutError
    await deliver_work_result_notices(results.service, bot, BASE)
    await deliver_work_result_notices(results.service, bot, BASE)
    assert bot.send_message.await_count == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("anna_test", "@anna_test"),
        (" @Anna_test ", "@Anna_test"),
        (None, None),
        ("123456789", None),
    ],
)
def test_result_handle_is_public_and_client_only(raw, expected):
    results = Results()
    row = results.rows[results.creator.user_id] | {"creator_telegram": raw}
    render = results.service.render
    assert render(row, results.client.user_id)["creator_telegram"] == expected
    assert render(row, results.creator.user_id)["creator_telegram"] is None


@pytest.mark.asyncio
async def test_both_answers_are_kept_when_they_disagree():
    results = Results()
    pending = await results.answer(results.creator, answer="working")
    assert pending["state"] == "working"
    assert (await results.answer(results.client, answer="worked"))[
        "state"
    ] == "working"
    disputed = await results.answer(
        results.creator, answer="not_agreed", reason="Не сошлись по условиям"
    )
    assert disputed["state"] == "problem"
    assert disputed["other_answer"] == "worked"
    assert disputed["reason"] == "Не сошлись по условиям"


def test_miniapp_party_boundaries_and_same_saved_result():
    results = Results()
    stranger = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "33")
    actors = {
        "creator": results.creator,
        "client": results.client,
        "stranger": stranger,
    }

    async def resolve(_request, signed, *, platform):
        assert platform == "telegram"
        return actors.get(signed)

    app = FastAPI()
    app.include_router(create_order_work_results_router(resolve))
    app.state.dispatcher = {}
    api = TestClient(app)
    path = f"/work-results/{results.order}/{results.creator.user_id}/answer"
    assert (
        api.post(
            "/work-results/list", json={"init_data": "creator"}
        ).status_code
        == 503
    )
    app.state.dispatcher["order_work_results_service"] = results.service
    assert (
        api.post(
            "/work-results/list", json={"init_data": "invalid"}
        ).status_code
        == 401
    )
    assert (
        api.post(
            "/work-results/list", json={"init_data": "stranger"}
        ).status_code
        == 403
    )
    assert (
        api.post(
            path, json={"init_data": "stranger", "answer": "worked"}
        ).status_code
        == 404
    )
    assert (
        api.post(
            path,
            json={"init_data": "creator", "url": "http://example.test/clip"},
        ).status_code
        == 409
    )
    response = api.post(path, json={"init_data": "creator", "url": WORK_LINK})
    assert (
        response.status_code == 200
        and response.headers["cache-control"] == "no-store"
    )
    found = api.post(
        "/work-results/list",
        json={"init_data": "client", "order_id": str(results.order)},
    )
    assert found.status_code == 200
    assert found.json()[0]["url"] == WORK_LINK
    assert found.json()[0]["other_answer"] == "worked"
    assert (
        api.post(
            path, json={"init_data": "client", "answer": "worked", "rating": 5}
        ).json()["rating"]
        == 5
    )


@pytest.mark.asyncio
async def test_work_result_keeps_original_url_and_validates_feedback():
    results = Results()
    row = results.rows[results.creator.user_id]
    row["creator_offer_card"] = None
    row["offer_text"] = "https://example.test/item"
    assert result_title(row) == "Заказ на контент"
    with pytest.raises(ValueError, match="invalid_work_result_answer"):
        await results.answer(results.creator, answer="unknown")
    with pytest.raises(ValueError, match="link_requires_success"):
        await results.answer(results.creator, answer="working", url=WORK_LINK)
    with pytest.raises(ValueError, match="invalid_work_result_reason"):
        await results.answer(
            results.creator, answer="working", reason="Причина"
        )
    with pytest.raises(ValueError, match="invalid_work_result_rating"):
        await results.answer(results.creator, answer="working", rating=5)
    assert (await results.answer(results.creator, answer="not_agreed"))[
        "state"
    ] == "confirming"
    await results.answer(results.creator, url=WORK_LINK)
    with pytest.raises(ValueError, match="link_already_recorded"):
        await results.answer(
            results.creator, url="https://example.test/replacement"
        )
    with pytest.raises(ValueError, match="work_result_already_recorded"):
        await results.answer(results.creator, answer="working")
    disputed = await results.answer(
        results.client, answer="problem", reason="Проблема"
    )
    assert disputed["state"] == "problem"
    assert disputed["url"] == WORK_LINK


def _result_callback(actor, data):
    config = SimpleNamespace(webhook=SimpleNamespace(webhook_base_url=BASE))
    identities = SimpleNamespace(get_user=AsyncMock(return_value=actor))
    message = Mock(spec=Message, text="Результаты работ", reply_markup=None)
    message.chat = SimpleNamespace(id=int(actor.external_id), type="private")
    message.edit_text = AsyncMock()
    message.answer = AsyncMock()
    callback = SimpleNamespace(
        message=message,
        from_user=SimpleNamespace(id=message.chat.id),
        answer=AsyncMock(),
        data=data,
    )
    return callback, identities, config


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["client", "creator"])
async def test_repeated_work_result_with_stale_message_saves_once(role):
    results = Results()
    pair = runtime._pair_key(results.order, results.creator.user_id)
    callback, identities, config = _result_callback(
        getattr(results, role), f"wr:w:{pair}"
    )
    message = callback.message
    message.edit_text.side_effect = [
        None,
        TelegramBadRequest(
            method=None,
            message="Bad Request: message is not modified: "
            "specified new message content and reply markup are the same",
        ),
    ]
    for _ in range(2):
        await runtime.handle_work_result(
            callback, identities, config, results.service
        )

    # A fresh callback already contains the updated text and keyboard.
    edit = message.edit_text.await_args
    message.text = edit.args[0]
    message.reply_markup = edit.kwargs["reply_markup"]
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )

    assert results.rows[results.creator.user_id][f"{role}_answer"] == "worked"
    assert results.writes == 1
    assert callback.answer.await_count == 3
    assert message.edit_text.await_count == 2
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_work_result_propagates_other_telegram_edit_errors():
    results = Results()
    callback, identities, config = _result_callback(
        results.creator, runtime.RESULTS_CALLBACK
    )
    callback.message.edit_text.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: message to edit not found"
    )
    with pytest.raises(TelegramBadRequest, match="message to edit not found"):
        await runtime.handle_work_result(
            callback, identities, config, results.service
        )
    callback.answer.assert_awaited_once_with()
    callback.message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_customer_marks_extra_creator_without_new_message():
    results = Results()
    for _ in range(9):
        other = uuid4()
        results.rows[other] = results.make_row(other, days_ago=9)
    config = SimpleNamespace(webhook=SimpleNamespace(webhook_base_url=BASE))
    identities = SimpleNamespace(
        get_user=AsyncMock(
            return_value=SimpleNamespace(user_id=results.client.user_id)
        )
    )
    message = Mock(spec=Message)
    message.chat = SimpleNamespace(id=22, type="private")
    message.from_user = SimpleNamespace(id=22)
    message.answer = AsyncMock()
    message.edit_text = AsyncMock()
    message.text = None
    message.reply_markup = None
    await runtime.show_work_results(message, identities, results.service)
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[-1][0].text == "→"

    callback = SimpleNamespace(
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
        data=f"wr:order:{results.order.hex}:1",
    )
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    callback.data = keyboard.inline_keyboard[0][0].callback_data
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    callback.data = next(
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.text == "Принять работу"
    )
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    assert "Ждём ответ второй стороны" in message.edit_text.await_args.args[0]
    assert (
        len(
            [r for r in results.rows.values() if r["client_answer"] == "worked"]
        )
        == 1
    )
    assert message.answer.await_count == 1

    callback.data = "wr:show:forged"
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    assert callback.answer.await_args.args == (
        "Не удалось открыть или сохранить результат.",
    )
    callback.message = None
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    assert callback.answer.await_args.args == ("Результат недоступен.",)


@pytest.mark.asyncio
async def test_native_unknown_identity_and_missing_pair_keep_result_private():
    results = Results()
    config = SimpleNamespace(webhook=SimpleNamespace(webhook_base_url=BASE))
    identities = SimpleNamespace(get_user=AsyncMock(return_value=None))
    message = Mock(spec=Message)
    message.chat = SimpleNamespace(id=11, type="private")
    message.from_user = SimpleNamespace(id=11)
    message.answer = AsyncMock()
    message.edit_text = AsyncMock()
    message.text = None
    message.reply_markup = None
    await runtime.show_work_results(message, identities, results.service)
    message.answer.assert_not_awaited()

    callback = SimpleNamespace(
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
        data="wr:list:0",
    )
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    assert callback.answer.await_args.args == ("Результат недоступен.",)

    identities.get_user.return_value = SimpleNamespace(
        user_id=results.creator.user_id
    )
    pair = runtime._pair_key(results.order, uuid4())
    callback.data = f"wr:show:{pair}"
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    assert callback.answer.await_args.args == (
        "Не удалось открыть или сохранить результат.",
    )

    results.rows[results.creator.user_id]["url"] = WORK_LINK
    callback.data = (
        f"wr:show:{runtime._pair_key(results.order, results.creator.user_id)}"
    )
    await runtime.handle_work_result(
        callback, identities, config, results.service
    )
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    assert all(
        button.text != "Сдать ссылку"
        for row in keyboard.inline_keyboard
        for button in row
    )


@pytest.mark.asyncio
async def test_scheduler_recovers_and_continues_one_assignment_at_a_time(
    monkeypatch,
):
    results = Results()
    config = SimpleNamespace(
        db=SimpleNamespace(database_url="postgresql+psycopg://localhost/test"),
        financial=SimpleNamespace(core_enabled=True),
        webhook=SimpleNamespace(webhook_base_url=BASE),
    )
    container = SimpleNamespace(
        transaction_manager=results,
        build_repos=lambda: {"collaboration_repo": object()},
    )
    assert runtime.build_work_results(config, None) is None
    assert runtime.build_work_results(config, results).transactions is results

    results.pending_financial_results = AsyncMock(
        return_value=[uuid4(), uuid4()]
    )
    collaboration = SimpleNamespace(
        record_direct_work_result=AsyncMock(
            side_effect=[RuntimeError("test"), None]
        )
    )
    await runtime._settle_results(results.service, collaboration)
    assert collaboration.record_direct_work_result.await_count == 2

    notices = AsyncMock(side_effect=RuntimeError("test"))
    settlement = AsyncMock(side_effect=RuntimeError("test"))

    class StopRun(BaseException):
        pass

    monkeypatch.setattr(
        runtime, "build_work_results", lambda *args: results.service
    )
    monkeypatch.setattr(runtime, "deliver_work_result_notices", notices)
    monkeypatch.setattr(runtime, "_settle_results", settlement)
    monkeypatch.setattr(
        runtime.asyncio, "sleep", AsyncMock(side_effect=StopRun)
    )
    with pytest.raises(StopRun):
        await runtime.run_work_results(config, container, telegram())
    notices.assert_awaited_once()
    settlement.assert_awaited_once()

    monkeypatch.setattr(runtime, "build_work_results", lambda *args: None)
    await runtime.run_work_results(config, container, telegram())
    assert notices.await_count == 1


@pytest.mark.asyncio
async def test_invalid_telegram_address_and_wrong_receipt_are_not_successes():
    results, bot = Results(), telegram()
    results.rows[results.creator.user_id]["creator_chat"] = "invalid"
    bot.send_message.return_value = SimpleNamespace(
        chat=SimpleNamespace(id=73), message_id=1
    )
    bot.send_message.side_effect = None
    await deliver_work_result_notices(results.service, bot, BASE)
    assert [
        call.kwargs["chat_id"] for call in bot.send_message.await_args_list
    ] == [22]
    assert all(receipt is None for receipt in results.claims.values())
    await deliver_work_result_notices(results.service, bot, BASE)
    assert bot.send_message.await_count == 1


def test_admin_sees_named_results_and_both_sides_of_a_dispute(monkeypatch):
    from tests.admin.test_dashboard import _build_admin_client

    results = Results()
    row = results.rows[results.creator.user_id]
    disputed = dict(
        row,
        creator_name="Анна",
        cycle_id=uuid4(),
        url=WORK_LINK,
        creator_answer="worked",
        client_answer="problem",
        client_reason="Материал не по заданию",
        creator_rating=5,
    )
    waiting = dict(row, creator_name="Маша")
    results.for_order = AsyncMock(return_value=[disputed, waiting])
    admin = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={"order_id": str(results.order), "status_label": "closed"},
    )
    admin.app.state.order_work_results = results.service
    response = admin.get(f"/admin/orders/{results.order}")
    assert response.status_code == 200
    contents = response.text.split('id="work-results"')[1].split("</section>")[
        0
    ]
    for label in (
        "Анна",
        "Маша",
        "Нужен разбор",
        "Запросить новые ответы",
        "Закрыть без бонусов",
        "Материал не по заданию",
        "5/5",
        WORK_LINK,
    ):
        assert label in contents


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["creator", "client"])
@pytest.mark.parametrize("answer", ["worked", "not_agreed"])
async def test_deadline_is_from_a_fresh_request_after_the_first_answer(
    side, answer
):
    data = Results()
    bot = telegram()
    await deliver_work_result_notices(data.service, bot, BASE)
    data.now += timedelta(hours=71)
    await data.answer(getattr(data, side), answer=answer)
    await deliver_work_result_notices(data.service, bot, BASE)
    assert bot.send_message.await_count == 3
    notice = bot.send_message.await_args.kwargs["text"]
    assert runtime.LABELS[answer] in notice and "72 часа" in notice
    data.now += timedelta(hours=72, seconds=-1)
    await deliver_work_result_notices(data.service, bot, BASE)
    row = data.rows[data.creator.user_id]
    assert row["phase"] == "confirming"
    data.now += timedelta(seconds=1)
    with pytest.raises(ValueError):
        await data.answer(
            data.client if side == "creator" else data.creator, answer="problem"
        )
    await deliver_work_result_notices(data.service, bot, BASE)
    assert row["phase"] == answer
    assert row["finished_at"] == data.now


@pytest.mark.asyncio
async def test_failed_request_goes_to_review_and_retry_is_fenced():
    data = Results()
    bot = telegram()
    bot.send_message.side_effect = TimeoutError
    await data.answer(data.creator, answer="worked")
    await deliver_work_result_notices(data.service, bot, BASE)
    row = data.rows[data.creator.user_id]
    old = row["cycle_id"]
    row.update(financial_assignment_id=None, cycle_client=data.client.user_id)
    data.now += timedelta(days=5)
    await deliver_work_result_notices(data.service, bot, BASE)
    assert row["phase"] == "undelivered"
    args = (
        data.order,
        data.creator.user_id,
        old,
        "retry",
        "Проверено",
        "admin",
    )
    await data.service.review(*args)
    with pytest.raises(ValueError):
        await data.service.review(*args)
    assert row["phase"] == "confirming"
    assert row["client_sent"] is None
    await deliver_work_result_notices(data.service, telegram(), BASE)
    assert row["client_sent"] == data.now


@pytest.mark.asyncio
async def test_max_notice_takes_precedence_and_no_telegram_duplicate(
    monkeypatch,
):
    from ugc_bot.bot.max import work_results

    data = Results()
    bot = telegram()
    data.service.config = SimpleNamespace(
        referral=SimpleNamespace(max_referral_bot_username="example_bot")
    )
    row = data.rows[data.creator.user_id]
    row.update(client_platform="max", client_max="999")
    notice = AsyncMock(return_value="message")
    monkeypatch.setattr(work_results, "send_private", notice)
    await data.answer(data.creator, answer="worked")
    await deliver_work_result_notices(data.service, bot, BASE)
    notice.assert_awaited_once()
    assert notice.await_args.args[1] == "999"
    assert (
        notice.await_args.args[3].rows[0][0].max_app_payload
        == f"work-{data.order.hex}"
    )
    bot.send_message.assert_not_awaited()
    assert row["client_sent"] == data.now


@pytest.mark.asyncio
async def test_conflict_requires_operator_and_preserves_history():
    data = Results()
    await data.answer(data.client, answer="worked")
    await data.answer(data.creator, answer="not_agreed", reason="Нет договора")
    row = data.rows[data.creator.user_id]
    row.update(financial_assignment_id=None, cycle_client=data.client.user_id)
    data.now += timedelta(days=10)
    await deliver_work_result_notices(data.service, telegram(), BASE)
    assert row["phase"] == "problem"
    with pytest.raises(ValueError):
        await data.answer(data.creator, answer="worked")
    await data.service.review(
        data.order,
        data.creator.user_id,
        row["cycle_id"],
        "close",
        "Отказ подтверждён",
        "admin",
    )
    assert row["phase"] == "silent" and row["creator_reason"] == "Нет договора"


@pytest.mark.asyncio
async def test_old_answer_edited_before_first_sweep_keeps_both_versions():
    data = Results()
    row = data.rows[data.creator.user_id]
    row.update(creator_answer="working", creator_answered_at=data.now)
    record = AsyncMock(wraps=data.store_cycle)
    data.store_cycle = record
    assert data.service.render(row, data.client.user_id)["state"] == "working"
    await data.answer(data.creator, answer="worked")
    old, new = (c.args[1] for c in record.await_args_list)
    assert old["snapshot"]["creator_answer"] == "working"
    assert old["cycle_id"] != new["cycle_id"]
    assert row["phase"] == "confirming"
    await data.answer(data.creator, rating=4)
    assert row["cycle_id"] == new["cycle_id"]
    assert row["snapshot"]["creator_rating"] == "4"


@pytest.mark.asyncio
async def test_conflict_retry_requires_a_reason_and_two_fresh_requests():
    data = Results()
    await data.answer(data.creator, answer="worked", rating=5)
    await data.answer(data.client, answer="problem", reason="Нет материала")
    row = data.rows[data.creator.user_id]
    row.update(financial_assignment_id=None, cycle_client=data.client.user_id)
    args = (data.order, data.creator.user_id, row["cycle_id"], "retry")
    with pytest.raises(ValueError, match="invalid_review"):
        await data.service.review(*args, "  ", "admin")
    assert row["phase"] == "problem"
    await data.service.review(*args, "Стороны уточнили условия", "admin")
    assert row["cycle_id"] != args[2]
    for side in ("creator", "client"):
        for key in ("answer", "answered_at", "reason", "rating"):
            assert row[f"{side}_{key}"] is None
    bot = telegram()
    await deliver_work_result_notices(data.service, bot, BASE)
    assert {c.kwargs["chat_id"] for c in bot.send_message.await_args_list} == {
        11,
        22,
    }
    assert row["phase"] == "waiting"


@pytest.mark.asyncio
async def test_changed_owner_cannot_answer_or_receive_original_request():
    data = Results()
    await data.answer(data.creator, answer="worked")
    row = data.rows[data.creator.user_id]
    row["cycle_client"] = uuid4()
    with pytest.raises(PermissionError):
        await data.answer(data.client, answer="worked")
    assert not await data.service.prepare(data.order)
    assert row["phase"] == "problem"
    assert not await data.service.prepare(uuid4())
    with pytest.raises(PermissionError):
        await data.service.answer(
            data.client, data.order, uuid4(), answer="worked", session=data
        )


@pytest.mark.asyncio
async def test_previous_contract_or_credit_is_never_prompted_again():
    from ugc_bot.domain.work_completion import decision

    data = Results()
    row = data.rows[data.creator.user_id]
    render = data.service.render
    row.update(creator_answer="not_agreed", creator_answered_at=data.now)
    assert render(row, data.client.user_id)["state"] == "confirming"
    row.update(client_answer="not_agreed", client_answered_at=data.now)
    assert render(row, data.client.user_id)["state"] == "not_agreed"
    row["contract_handled"] = True
    assert render(row, data.client.user_id)["state"] == "contract"
    assert not await data.service.prepare(data.order)
    row["financial_assignment_id"] = uuid4()
    assert render(row, data.client.user_id)["state"] == "worked"
    assert decision(row, data.now) == ("worked", None)
    assert not await data.service.prepare(data.order)


@pytest.mark.asyncio
async def test_failed_order_does_not_stop_next_or_fallback_to_secondary_chat():
    data = Results()
    broken = uuid4()
    data.pending = AsyncMock(return_value=[broken, data.order])
    data.lock_order = AsyncMock(side_effect=[RuntimeError(), data.order])
    data.service.config = SimpleNamespace()
    row = data.rows[data.creator.user_id]
    row.update(creator_status="blocked", client_platform="max", client_max=None)
    bot = telegram()
    await deliver_work_result_notices(data.service, bot, BASE)
    bot.send_message.assert_not_awaited()
    assert data.lock_order.await_count == 2
    assert row["client_sent"] is None and row["creator_sent"] is None


@pytest.mark.asyncio
async def test_native_results_hide_private_work_in_groups_and_after_unlink():
    data = Results()
    cb, identities, _ = _result_callback(data.creator, "wr:list:0")
    message = cb.message
    message.from_user = cb.from_user
    message.chat.type = "group"
    await runtime.show_work_results(message, identities, data.service)
    identities.get_user.assert_not_awaited()
    message.chat.type = "private"
    data.user = AsyncMock(return_value=None)
    await runtime.show_work_results(message, identities, data.service)
    message.answer.assert_not_awaited()
    row = data.rows[data.creator.user_id]
    row["phase"] = "working"
    text, _ = runtime._result_view(
        data.service.render(row, data.creator.user_id),
        BASE,
        data.order,
        data.creator.user_id,
    )
    assert "7 дней" in text
    row["phase"] = "archive"
    _, buttons = runtime._result_view(
        data.service.render(row, data.creator.user_id),
        BASE,
        data.order,
        data.creator.user_id,
    )
    assert [
        b.callback_data
        for line in buttons.inline_keyboard
        for b in line
        if b.callback_data
    ] == [runtime.RESULTS_CALLBACK]
