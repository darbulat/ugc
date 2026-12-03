"""One result per assignment across Telegram, Mini App and the admin entry."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.publication_results import (
    PublicationResultsService,
)
from ugc_bot.bot.telegram.publication_results import deliver_batch
from ugc_bot.domain.enums import OrderStatus, OrderType
from ugc_bot.domain.publication_results import (
    publication_deadline,
    publication_url,
    uses_publication_results,
    validate_result_days,
)

BASE = "https://umc.example.test"
LINK = "https://example.test/clip"


class Results:
    def __init__(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        self.clock = SimpleNamespace(now=lambda: self.at)
        self.at = now
        self.assignment = uuid4()
        self.client = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "11")
        self.creator = AuthenticatedMessengerPrincipal(
            uuid4(), "telegram", "22"
        )
        self.row = dict(
            assignment_id=self.assignment,
            order_id=uuid4(),
            ordinal=1,
            creator_offer_card={"title": "Съёмка"},
            order_type=OrderType.UGC_PLUS_PLACEMENT,
            creator_instagram=None,
            creator_name="@creator",
            order_status=OrderStatus.ACTIVE,
            client_id=self.client.user_id,
            creator_id=self.creator.user_id,
            result_days=3,
            contact_at=now,
            due_at=publication_deadline(now, 3),
            url=None,
            decision=None,
            decided_at=None,
            reason=None,
            source=None,
            submitted_at=None,
            intro_is_offer=False,
            edit_after=None,
            language="ru",
            creator_synced_state=None,
            customer_synced_at=None,
        )
        for kind in ("intro", "reminder", "review"):
            for name in ("message_id", "chat", "attempted_at"):
                self.row[f"{kind}_{name}"] = None

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def get(self, identity, **kwargs):
        return dict(self.row) if identity == self.assignment else None

    async def initialize(self, *args, **kwargs):
        pass

    async def offer_for(self, *args, **kwargs):
        return None

    async def offer_message(self, *args, **kwargs):
        return None

    async def is_manager(self, *args, **kwargs):
        return False

    async def pending(self, *args, **kwargs):
        return [dict(self.row)]

    async def change(self, identity, *, session, **values):
        assert identity == self.assignment
        self.row.update(values)

    async def user(self, user_id, **kwargs):
        for who in (self.client, self.creator):
            if user_id == who.user_id:
                return SimpleNamespace(
                    user_id=user_id,
                    telegram_id=who.external_id,
                    max_id=None,
                    status="active",
                )
        return None

    async def recipient(self, user_id, **kwargs):
        return (await self.user(user_id)).telegram_id

    def service(self):
        return PublicationResultsService(self, self, self.clock)


def telegram(next_id=1):
    async def received(chat_id, **kwargs):
        nonlocal next_id
        message = SimpleNamespace(
            message_id=next_id, chat=SimpleNamespace(id=chat_id)
        )
        next_id += 1
        return message

    return SimpleNamespace(
        send_message=AsyncMock(side_effect=received),
        edit_message_text=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_creator_link_and_inline_accept_update_existing_messages():
    repo = Results()
    service, bot = repo.service(), telegram()

    async def send():
        await deliver_batch(service, bot, repo.client.user_id, BASE)

    await send()
    assert bot.send_message.await_count == 1
    assert repo.row["intro_message_id"] == 1
    assert "Сдать ссылку" in str(
        bot.send_message.await_args.kwargs["reply_markup"]
    )
    await service.submit(
        repo.assignment,
        LINK,
        session=repo,
        principal=repo.creator,
        reply=(22, 1),
    )
    await service.submit(
        repo.assignment, LINK, session=repo, principal=repo.creator
    )
    await send()
    await send()
    assert bot.send_message.await_count == 2
    assert bot.send_message.await_args.kwargs["chat_id"] == 11
    assert "Блогер прислал ссылку" in bot.send_message.await_args.kwargs["text"]
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 1
    await service.review(
        repo.assignment, repo.client, "accepted", session=repo, message=(11, 2)
    )
    await send()
    assert repo.row["decision"] == "accepted"
    assert repo.row["order_status"] == OrderStatus.ACTIVE
    assert bot.send_message.await_count == 2
    assert bot.edit_message_text.await_count == 3


@pytest.mark.asyncio
async def test_overdue_reminder_and_unconfirmed_delivery_keep_saved_link():
    repo = Results()
    service, bot = repo.service(), telegram()
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    repo.at = repo.row["due_at"] + timedelta(seconds=1)
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    assert bot.send_message.await_count == 2
    assert "Срок сдачи" in bot.send_message.await_args.kwargs["text"]
    await service.submit(
        repo.assignment,
        LINK,
        session=repo,
        principal=repo.creator,
        reply=(22, 2),
    )
    bot.send_message.side_effect = TimeoutError()
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    view = (
        await service.list(
            repo.client, session=repo, assignment_id=repo.assignment
        )
    )[0]
    assert view["delivery"] == "unconfirmed"
    assert view["status"] == "review"
    assert view["url"] == LINK
    assert bot.send_message.await_count == 3
    view = await service.review(
        repo.assignment, repo.client, "accepted", session=repo
    )
    assert view["status"] == "accepted"


@pytest.mark.asyncio
async def test_admin_submission_keeps_source_and_review_checks_owner():
    repo = Results()
    service = repo.service()
    result = await service.submit(
        repo.assignment, LINK, session=repo, admin="operator"
    )
    assert result["source"] == "admin"
    assert repo.row["submitted_by"] == "operator"
    with pytest.raises(PermissionError):
        await service.review(
            repo.assignment, repo.creator, "accepted", session=repo
        )
    with pytest.raises(ValueError, match="invalid_publication_decision"):
        await service.review(
            repo.assignment, repo.client, "problem", session=repo
        )
    result = await service.review(
        repo.assignment, repo.client, "problem", "Ссылка закрыта", session=repo
    )
    assert result["status"] == "problem"
    assert result["reason"] == "Ссылка закрыта"
    assert repo.row["order_status"] == OrderStatus.ACTIVE


@pytest.mark.parametrize("days", [3, 7, 14])
def test_valid_deadline_is_end_of_moscow_calendar_day(days):
    at = datetime(2026, 12, 3, 22, tzinfo=timezone.utc)
    validate_result_days(days)
    result = publication_deadline(at, days)
    assert result.date().day == 4 + days
    assert result.hour == 23
    assert result.utcoffset() == timedelta(hours=3)


@pytest.mark.parametrize("days", [True, 1, 21, "7"])
def test_deadline_rejects_non_options(days):
    with pytest.raises(ValueError, match="invalid_result_days"):
        validate_result_days(days)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test",
        "https://name@example.test",
        "https://bad\\url.test",
        "https://example.test/\nnext",
        "file:///test",
    ],
)
def test_rejects_non_publication_urls(url):
    with pytest.raises(ValueError, match="invalid_publication_url"):
        publication_url(url)


def test_pilot_targets_placement_and_the_selected_client():
    client = uuid4()
    assert uses_publication_results(
        client, client, OrderType.UGC_PLUS_PLACEMENT
    )
    assert not uses_publication_results(client, client, OrderType.UGC_ONLY)
    assert not uses_publication_results(
        client, uuid4(), OrderType.UGC_PLUS_PLACEMENT
    )


@pytest.mark.asyncio
async def test_intake_requires_days_only_for_first_telegram_placement():
    from ugc_bot.application.services.order_intake_service import (
        OrderIntakeService,
    )
    from ugc_bot.bot.telegram.handlers.order_creation import _deadline_values

    client_id = uuid4()
    repo = AsyncMock()
    service = OrderIntakeService(
        repo,
        None,
        None,
        None,
        None,
        None,
        publication_results_client_id=client_id,
    )
    command = SimpleNamespace(
        client_id=client_id,
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        result_days=None,
    )
    telegram_actor = AuthenticatedMessengerPrincipal(
        client_id, "telegram", "11"
    )
    max_actor = AuthenticatedMessengerPrincipal(client_id, "max", "12")
    repo.has_publication_pilot_order.return_value = False
    with pytest.raises(ValueError, match="invalid_result_days"):
        await service._validate_result_deadline(command, telegram_actor, None)
    await service._validate_result_deadline(command, max_actor, None)
    config = SimpleNamespace(
        order=SimpleNamespace(publication_results_client_id=client_id)
    )
    data = dict(
        canonical_intake=True,
        user_id=str(client_id),
        order_type=command.order_type,
    )
    assert _deadline_values(config, data, 7, "preview") == {
        "deadlines": "preview"
    }
    data["publication_pilot_available"] = True
    assert _deadline_values(config, data, 7, "preview") == {
        "result_days": 7,
        "deadlines": None,
    }
    command.result_days = 7
    await service._validate_result_deadline(command, telegram_actor, None)
    repo.has_publication_pilot_order.return_value = True
    with pytest.raises(ValueError, match="publication_results_unavailable"):
        await service._validate_result_deadline(command, telegram_actor, None)
    command.result_days = None
    await service._validate_result_deadline(command, telegram_actor, None)


@pytest.mark.asyncio
async def test_publication_review_survives_existing_selection_closure():
    repo = Results()
    repo.row["order_status"] = OrderStatus.CLOSED
    service, bot = repo.service(), telegram()
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    assert repo.row["intro_message_id"] == 1
    await service.submit(
        repo.assignment, LINK, session=repo, principal=repo.creator
    )
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    result = await service.review(
        repo.assignment, repo.client, "accepted", session=repo
    )
    assert result["status"] == "accepted"
    assert repo.row["order_status"] == OrderStatus.CLOSED


@pytest.mark.asyncio
async def test_real_telegram_reply_and_accept_callback():
    from aiogram.types import CallbackQuery, Chat, Message, User

    from ugc_bot.bot.telegram.publication_results import (
        ACCEPT_PREFIX,
        accept_result,
        submit_reply,
    )

    repo = Results()
    service, mock_bot = repo.service(), telegram()
    await deliver_batch(service, mock_bot, repo.client.user_id, BASE)
    bot_actor = User(id=99, is_bot=True, first_name="UMC")
    blogger_actor = User(id=22, is_bot=False, first_name="Author")
    business_actor = User(id=11, is_bot=False, first_name="Business")
    blog_chat = Chat(id=22, type="private")
    intro = Message(
        message_id=1,
        date=repo.at,
        chat=blog_chat,
        from_user=bot_actor,
        reply_markup=mock_bot.send_message.await_args.kwargs["reply_markup"],
    )
    reply = Message(
        message_id=101,
        date=repo.at,
        chat=blog_chat,
        from_user=blogger_actor,
        text=LINK,
        reply_to_message=intro,
    )
    roles = SimpleNamespace(
        get_user=AsyncMock(
            side_effect=[
                SimpleNamespace(user_id=repo.creator.user_id),
                SimpleNamespace(user_id=repo.client.user_id),
            ]
        )
    )
    await submit_reply(reply, SimpleNamespace(id=99), roles, service)
    await deliver_batch(service, mock_bot, repo.client.user_id, BASE)
    outgoing = AsyncMock()
    callback = CallbackQuery(
        id="one",
        from_user=business_actor,
        chat_instance="preview",
        data=ACCEPT_PREFIX + repo.assignment.hex,
        message=Message(
            message_id=2,
            date=repo.at,
            chat=Chat(id=11, type="private"),
            from_user=bot_actor,
        ),
    )
    callback = callback.as_(outgoing)
    await accept_result(callback, roles, service)
    assert repo.row["url"] == LINK
    assert repo.row["decision"] == "accepted"
    outgoing.assert_awaited_once()


@pytest.mark.asyncio
async def test_offer_edit_retries_and_keeps_brief_and_contact():
    from ugc_bot.bot.telegram.publication_results import current_offer_card

    repo = Results()
    service, bot = repo.service(), telegram()
    order = SimpleNamespace(
        order_id=repo.row["order_id"],
        order_type=OrderType.UGC_PLUS_PLACEMENT,
        price=100,
        currency="RUB",
        creator_offer_card={
            "title": "Съёмка",
            "communication_role": "manager",
            "manager_contact": "@project_manager",
        },
    )
    repo.offer_for = AsyncMock(return_value=order)
    repo.offer_message = AsyncMock(return_value="51")
    repo.creator_row = AsyncMock(side_effect=lambda *a, **k: dict(repo.row))
    bot.edit_message_caption = AsyncMock(
        side_effect=[TimeoutError(), None, None]
    )
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    assert repo.row["creator_synced_state"] is None
    repo.at += timedelta(minutes=2)
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    original = bot.edit_message_caption.await_args.kwargs
    labels = [r[0].text for r in original["reply_markup"].inline_keyboard]
    assert labels == [
        "Открыть ТЗ и правила",
        "Написать менеджеру",
        "Сдать ссылку",
    ]
    assert original["message_id"] == 51 and original["chat_id"] == 22
    assert "водяным знаком" in original["caption"]
    bot.send_message.assert_not_awaited()
    back = await current_offer_card(
        service, BASE, order, repo.creator, "ru", "51"
    )
    assert back.keyboard.rows[-1][0].web_app_url.endswith(
        "result_action=submit"
    )
    assert (
        await current_offer_card(service, BASE, order, repo.creator, "ru", "99")
        is None
    )
    with pytest.raises(PermissionError):
        await service.submit(
            repo.assignment,
            LINK,
            principal=repo.creator,
            reply=(22, 52),
            session=repo,
        )
    await service.submit(
        repo.assignment,
        LINK,
        principal=repo.creator,
        reply=(22, 51),
        session=repo,
    )
    await deliver_batch(service, bot, repo.client.user_id, BASE)
    original = bot.edit_message_caption.await_args.kwargs
    assert "Ссылка на проверке" in original["caption"]
    assert [
        r[0].text for r in original["reply_markup"].inline_keyboard
    ] == labels[:2]
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_assigned_manager_can_submit_once_and_cannot_review():
    repo = Results()
    service = repo.service()
    manager = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "33")
    repo.user = AsyncMock(
        return_value=SimpleNamespace(
            user_id=manager.user_id,
            telegram_id=manager.external_id,
            max_id=None,
            status="active",
        )
    )
    with pytest.raises(PermissionError):
        await service.submit(
            repo.assignment, LINK, principal=manager, session=repo
        )
    repo.is_manager = AsyncMock(return_value=True)
    view = await service.submit(
        repo.assignment, LINK, principal=manager, session=repo
    )
    assert view["role"] == "manager" and view["source"] == "manager"
    assert repo.row["submitted_by"] == str(manager.user_id)
    with pytest.raises(PermissionError):
        await service.review(repo.assignment, manager, "accepted", session=repo)
    with pytest.raises(ValueError, match="unavailable"):
        await service.submit(
            repo.assignment, LINK + "2", principal=manager, session=repo
        )


def test_admin_order_form_checks_session_csrf_and_current_order(monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    from ugc_bot.admin.app import (
        _admin_action_token,
        _register_publication_results,
    )
    from ugc_bot.bot.telegram import publication_results

    repo = Results()
    service = repo.service()
    monkeypatch.setattr(
        publication_results, "build_service", lambda *args: service
    )
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-form-check")
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=False))
    config = SimpleNamespace(admin=SimpleNamespace(admin_username="operator"))
    _register_publication_results(app, auth, config, repo)

    @app.get("/order/{order_id}", name="admin_order_detail")
    def detail(request: Request, order_id: str):
        return {"token": _admin_action_token(request)}

    oid = repo.row["order_id"]
    path = f"/admin/orders/{oid}/publication-results/{repo.assignment}"
    with TestClient(app) as client:
        assert client.post(path, data={"url": LINK}).status_code == 401
        auth.authenticate.return_value = True
        assert client.post(path, data={"url": LINK}).status_code == 403
        token = client.get(f"/order/{oid}").json()["token"]
        data = {"url": LINK, "csrf_token": token}
        assert (
            client.post(
                path.replace(str(oid), str(uuid4())), data=data
            ).status_code
            == 404
        )
        assert repo.row["url"] is None
        assert (
            client.post(path, data=data, follow_redirects=False).status_code
            == 303
        )
        assert repo.row["source"] == "admin" and repo.row["url"] == LINK


@pytest.mark.parametrize(
    ("card", "expected"),
    [
        (
            {"title": "  Завтраки в кафе  ", "task": "Снимите меню"},
            "Завтраки в кафе",
        ),
        ({"task": "Снимите меню", "brand": "Мята"}, "Снимите меню"),
        ({"brand": "Мята"}, "Сторис · Мята"),
        ({"client_contact": "@private_brand"}, "Сторис"),
    ],
)
def test_title_uses_only_public_offer_fields(card, expected):
    from ugc_bot.domain.publication_results import publication_title

    assert publication_title(card, OrderType.STORIES) == expected


@pytest.mark.parametrize(
    ("name", "instagram", "expected"),
    [
        (
            "Анна",
            "https://www.instagram.com/anna.food/",
            "Анна · Instagram @anna.food",
        ),
        ("@ANNA.FOOD", "anna.food", "Instagram @anna.food"),
        ("", "anna.food", "Instagram @anna.food"),
        ("Анна", None, "Анна"),
        ("Анна", "https://example.test/anna.food", "Анна"),
    ],
)
def test_author_uses_shared_identity_once(name, instagram, expected):
    from ugc_bot.domain.publication_results import publication_author

    assert (
        publication_author(
            dict(creator_name=name, creator_instagram=instagram, ordinal=2)
        )
        == expected
    )


@pytest.mark.asyncio
async def test_two_orders_and_two_creators_keep_distinct_links_and_notices():
    first, second, third = Results(), Results(), Results()
    # Anna works on two orders. The café also selected a second creator.
    second.creator = first.creator
    second.row.update(
        creator_id=first.creator.user_id,
        creator_offer_card={"title": "Открытие студии"},
    )
    third.client = first.client
    third.row.update(
        client_id=first.client.user_id,
        order_id=first.row["order_id"],
        ordinal=2,
    )
    first.row.update(
        creator_name="Анна",
        creator_instagram="anna.food",
        creator_offer_card={"title": "Завтраки в кафе"},
    )
    second.row.update(creator_name="Анна", creator_instagram="anna.food")
    third.row.update(
        creator_name="Маша",
        creator_instagram="masha.city",
        creator_offer_card=first.row["creator_offer_card"],
    )
    bot = telegram()
    for repo in (first, second, third):
        service = repo.service()
        url = LINK + "/" + repo.assignment.hex
        for _ in range(2):
            await service.submit(
                repo.assignment, url, principal=repo.creator, session=repo
            )
            await deliver_batch(service, bot, repo.client.user_id, BASE)
        repo.at += timedelta(days=30)
        await deliver_batch(service, bot, repo.client.user_id, BASE)
    assert bot.send_message.await_count == 3
    for call, repo in zip(
        bot.send_message.await_args_list, (first, second, third), strict=True
    ):
        assert repo.row["creator_offer_card"]["title"] in call.kwargs["text"]
        assert repo.row["creator_instagram"] in call.kwargs["text"]
        assert (
            call.kwargs["reply_markup"].inline_keyboard[0][0].url
            == repo.row["url"]
        )
        assert (
            call.kwargs["reply_markup"]
            .inline_keyboard[1][0]
            .callback_data.endswith(repo.assignment.hex)
        )
    await first.service().review(
        first.assignment, first.client, "accepted", session=first
    )
    await deliver_batch(first.service(), bot, first.client.user_id, BASE)
    assert bot.send_message.await_count == 3
    assert not second.row["decision"] and not third.row["decision"]
