"""Private report ingress and separate creator/client callback identities."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.types import Message
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from ugc_bot.admin import contact_checks as admin
from ugc_bot.application.contact_buttons import ContactCard, report_button
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.notice_delivery_ports import (
    DeliveryFailure,
    ReceiptCallback,
)
from ugc_bot.application.services import contact_checks as checks
from ugc_bot.bot.telegram import contact_checks as bot
from ugc_bot.infrastructure.messenger.notice_receipts import _card
from ugc_bot.miniapp.publication_results_api import (
    create_order_work_results_router,
)


def test_reject_other_receipt_callbacks():
    with pytest.raises(DeliveryFailure):
        _card(
            SimpleNamespace(
                card=ContactCard(callbacks=(ReceiptCallback("x", "support"),))
            )
        )


@pytest.mark.asyncio
async def test_private_callback_routing(monkeypatch):
    creator, order, case = uuid4(), uuid4(), uuid4()
    principal = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "7")
    monkeypatch.setattr(bot, "_principal", AsyncMock(return_value=principal))
    service = object()
    save = AsyncMock(return_value="OK")
    reply = AsyncMock(return_value="OK")
    monkeypatch.setattr(bot, "report", save)
    monkeypatch.setattr(bot, "answer", reply)
    message = Mock(spec=Message)
    message.chat = SimpleNamespace(id=8)
    cb = SimpleNamespace(
        message=message,
        from_user=SimpleNamespace(id=7),
        answer=AsyncMock(),
        data=report_button(order, creator).data,
    )
    await bot.handle_contact(cb, None, service)
    save.assert_not_awaited()
    message.chat.id = 7
    await bot.handle_contact(cb, None, service)
    save.assert_awaited_once_with(service, order, creator, principal=principal)
    cb.data = f"cc:final:no:{case.hex}"
    await bot.handle_contact(cb, None, service)
    reply.assert_awaited_once_with(service, principal, case, "final", "no")
    cb.data = "cc:open:invalid"
    await bot.handle_contact(cb, None, service)
    assert "недоступна" in cb.answer.call_args.args[0]


def test_admin_requires_authorization_before_starting_check(monkeypatch):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key=uuid4().hex)
    app.state.order_work_results = object()
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=False))
    csrf = AsyncMock(side_effect=HTTPException(403))
    save = AsyncMock(return_value="OK")
    monkeypatch.setattr(admin, "report", save)
    admin.register_contact_checks(app, auth, csrf)

    @app.get("/order/{order_id}")
    def admin_order_detail(order_id):
        return {}

    oid, cid = uuid4(), uuid4()
    path = f"/admin/orders/{oid}/creators/{cid}/contact"
    with TestClient(app, follow_redirects=False) as client:
        assert client.post(path).status_code == 307
        auth.authenticate.return_value = True
        assert client.post(path).status_code == 403
        save.assert_not_awaited()
        csrf.side_effect = None
        assert client.post(path, data={"note": "internal"}).status_code == 303
        save.assert_awaited_once_with(
            app.state.order_work_results, oid, cid, admin=True, note="internal"
        )
        save.side_effect = PermissionError
        assert client.post(path).status_code == 409
        app.state.order_work_results = None
        assert client.post(path).status_code == 503


def test_signed_contact_action_has_no_work_answer(monkeypatch):
    principal = AuthenticatedMessengerPrincipal(uuid4(), "telegram", "42")
    app = FastAPI()
    app.include_router(
        create_order_work_results_router(AsyncMock(return_value=principal))
    )
    service = object()
    app.state.dispatcher = {"order_work_results_service": service}
    save = AsyncMock(return_value="ok")
    monkeypatch.setattr(checks, "report", save)
    oid, cid = uuid4(), uuid4()
    path = f"/work-results/{oid}/{cid}/contact"
    with TestClient(app) as client:
        payload = {"init_data": "signed"}
        assert (
            client.post(path, json=payload | {"admin": True}).status_code == 422
        )
        assert client.post(path, json=payload).json() == {"message": "ok"}
        save.assert_awaited_once_with(service, oid, cid, principal=principal)
        save.side_effect = PermissionError
        assert client.post(path, json=payload).status_code == 403


@pytest.mark.asyncio
async def test_max_contact_reply_uses_sender_identity_and_shared_buttons(
    monkeypatch,
):
    from ugc_bot.bot.max import work_results

    service = object()
    user = SimpleNamespace(user_id=uuid4())
    case = uuid4()
    send = AsyncMock()
    save = AsyncMock(return_value="OK")
    monkeypatch.setattr(work_results, "send_private", send)
    monkeypatch.setattr(work_results, "answer", save)
    text, markup = bot.notice("final", case, "Тест", "Автор")
    await work_results.send_contact(None, "77", text, markup)
    payload = send.await_args.args[-1].rows[0][0].callback_data
    cb = SimpleNamespace(
        callback_id="cb", user=SimpleNamespace(external_id="77"), data=payload
    )
    messenger = AsyncMock()
    deps = dict(
        order_work_results_service=service,
        user_role_service=SimpleNamespace(
            get_user=AsyncMock(return_value=user)
        ),
        messenger_client=messenger,
    )
    await work_results.contact_reply(cb, deps)
    save.assert_awaited_once_with(
        service,
        AuthenticatedMessengerPrincipal(user.user_id, "max", "77"),
        case,
        "final",
        "yes",
    )
    messenger.answer_callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_max_requires_private_notice_receipt():
    from ugc_bot.infrastructure.messenger.max.client import MaxMessengerClient

    client = MaxMessengerClient(token="", session=Mock())
    request = AsyncMock(
        return_value={
            "message": {"body": {"mid": "m"}, "recipient": {"user_id": 99}}
        }
    )
    client._request = request
    with pytest.raises(ValueError):
        await client.send_private_notice("77", "test", None)
    request.return_value = {
        "message": {"body": {"mid": "m"}, "recipient": {"user_id": 77}}
    }
    assert await client.send_private_notice("77", "test", None) == "m"
    assert request.await_args.kwargs == dict(
        params={"user_id": "77"}, attempts=1
    )


def test_manual_review_requires_admin_and_action_token():
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=False))
    csrf = AsyncMock(side_effect=HTTPException(403))
    service = AsyncMock()
    app.state.order_work_results = service
    admin.register_work_reviews(
        app,
        auth,
        csrf,
        None,
        SimpleNamespace(admin=SimpleNamespace(admin_username="admin")),
    )

    @app.get("/admin/orders/{order_id}")
    def admin_order_detail(order_id):
        return {}

    oid, cid, cycle = uuid4(), uuid4(), uuid4()
    path = f"/admin/orders/{oid}/creators/{cid}/review/{cycle}"
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/admin/work-reviews").status_code == 307
        assert client.post(path).status_code == 307
        auth.authenticate.return_value = True
        assert client.post(path).status_code == 403
        service.review.assert_not_awaited()
        csrf.side_effect = None
        assert (
            client.post(
                path, data=dict(decision="retry", note="checked")
            ).status_code
            == 303
        )
        service.review.assert_awaited_once_with(
            oid, cid, cycle, "retry", "checked", "admin:admin"
        )
