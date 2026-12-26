from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ugc_bot.application.errors import OrderCreationError
from ugc_bot.config import AppConfig
from ugc_bot.infrastructure.db.legal_evidence import OFFER_VERSION
from ugc_bot.miniapp.api import router
from ugc_bot.telegram_webhook_app import _init_browser_checkout


@pytest.mark.parametrize("service", [None, "consultation"])
@pytest.mark.parametrize(
    "route, failure, status, state",
    [
        ("status", None, 200, "available"),
        ("status", LookupError(), 200, "unavailable"),
        ("start", None, 200, "pending"),
        ("start", LookupError(), 200, "unavailable"),
        (
            "start",
            OrderCreationError("browser_receipt_email_required"),
            422,
            None,
        ),
        (
            "start",
            OrderCreationError("telegram_payment_pending"),
            200,
            "telegram_pending",
        ),
        (
            "start",
            OrderCreationError("browser_payment_quote_expiring"),
            200,
            "unavailable",
        ),
    ],
)
def test_bearer_link_checkout_does_not_require_messenger_session(
    route,
    service,
    failure,
    status,
    state,
):
    token = uuid4()
    checkout = SimpleNamespace(
        start=AsyncMock(side_effect=failure if route == "start" else None),
        buyer_view=AsyncMock(
            side_effect=failure if route == "status" else None,
            return_value={
                "state": state if state != "unavailable" else "available"
            },
        ),
    )
    app = FastAPI()
    app.include_router(router, prefix="/miniapp")
    container = SimpleNamespace(
        build_browser_checkout=Mock(return_value=None if service else checkout),
        build_consultation_checkout=Mock(
            return_value=checkout if service else None
        ),
    )
    config = AppConfig.model_validate(
        {"BOT_TOKEN": "synthetic", "YOOKASSA_BROWSER_SHOP_ID": "123"}
    )
    _init_browser_checkout(app, {"container": container}, config)
    client = TestClient(app)
    response = client.post(
        f"/miniapp/api/browser-payment/{route}",
        json={
            "token": str(token),
            "email": "buyer@example.test",
            "service": service,
        },
    )
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    if state is None:
        assert response.json() == {
            "error": "Укажите корректный email для чека."
        }
    else:
        assert response.json() == {"state": state}
    if route == "start":
        checkout.start.assert_awaited_once_with(token, "buyer@example.test")
    else:
        checkout.start.assert_not_awaited()


@pytest.mark.parametrize("route", ["status", "start"])
def test_browser_payment_unavailable_without_merchant_configuration(route):
    app = FastAPI()
    app.include_router(router, prefix="/miniapp")
    _init_browser_checkout(
        app, {}, AppConfig.model_validate({"BOT_TOKEN": "synthetic"})
    )
    client = TestClient(app)
    response = client.post(
        f"/miniapp/api/browser-payment/{route}",
        json={"token": str(uuid4()), "email": "buyer@example.test"},
    )
    assert response.json() == {"state": "unavailable"}


def test_new_buyer_must_accept_offer_before_browser_payment():
    token, buyer, order = uuid4(), uuid4(), uuid4()
    evidence = SimpleNamespace(
        has_registration_record=AsyncMock(return_value=True),
        has=AsyncMock(return_value=False),
        record=AsyncMock(),
    )
    checkout = SimpleNamespace(
        legal_subject=AsyncMock(return_value=(buyer, order)),
        buyer_view=AsyncMock(return_value={"state": "available"}),
        start=AsyncMock(),
    )

    async def record(*_):
        evidence.has.return_value = True

    evidence.record.side_effect = record
    app = FastAPI()
    app.include_router(router, prefix="/miniapp")
    app.state.config = AppConfig.model_validate({"BOT_TOKEN": "synthetic"})
    app.state.config.docs.explicit_consent = True
    app.state.dispatcher = {"legal_evidence": evidence}
    app.state.browser_checkout = checkout
    client = TestClient(app)
    path = "/miniapp/api/browser-payment"
    payload = {"token": str(token), "email": "buyer@example.test"}

    status = client.post(path + "/status", json=payload)
    assert status.json()["offer_version_required"] == OFFER_VERSION
    assert status.json()["offer_url"].endswith("/offer")
    for fields in ({}, {"offer_version": "ru-offer-6"}):
        missing = client.post(path + "/start", json=payload | fields)
        assert missing.status_code == 409
    evidence.record.assert_not_awaited()
    checkout.start.assert_not_awaited()

    paid = client.post(
        path + "/start", json=payload | {"offer_version": OFFER_VERSION}
    )
    assert paid.status_code == 200 and paid.json() == {"state": "available"}
    evidence.record.assert_awaited_once_with(
        buyer, "offer", OFFER_VERSION, "browser_payment", str(order)
    )
    checkout.start.assert_awaited_once_with(token, payload["email"])
    app.state.dispatcher = {}
    status = client.post(path + "/status", json=payload)
    assert status.json() == {"state": "available"}


@pytest.mark.parametrize("valid", [False, True])
def test_browser_help_logs_only_verified_order_number(valid, caplog):
    token, client_id, order_id = uuid4(), uuid4(), uuid4()
    checkout = SimpleNamespace(
        legal_subject=AsyncMock(
            return_value=(client_id, order_id),
            side_effect=None if valid else LookupError(),
        )
    )
    app = FastAPI()
    app.include_router(router, prefix="/miniapp")
    app.state.browser_checkout = checkout
    response = TestClient(app).post(
        "/miniapp/api/browser-payment/help", json={"token": str(token)}
    )
    assert response.status_code == 200 and response.json() == {}
    assert (
        f"order={order_id.hex[:8].upper()} reason=buyer_report" in caplog.text
    ) is valid
    assert str(token) not in caplog.text and str(client_id) not in caplog.text
