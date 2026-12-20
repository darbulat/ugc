"""Non-interference and diagnostic boundaries, without external services."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry, generate_latest

from ugc_bot import instagram_webhook_app as instagram
from ugc_bot.metrics import funnel_exporter, traffic
from ugc_bot.metrics.funnel import window_end


def test_window_is_exclusive_with_lag_in_moscow():
    now = datetime(2026, 1, 1, 21, 4, 50, tzinfo=timezone.utc)
    assert window_end(now).isoformat() == "2026-01-01T23:59:00+03:00"
    assert window_end(now + timedelta(days=1)) - window_end(now) == timedelta(
        days=1
    )
    with pytest.raises(ValueError):
        window_end(now.replace(tzinfo=None))


def test_refresh_failure_discards_stale_snapshot_and_recovers(
    monkeypatch, caplog
):
    exporter = funnel_exporter.Exporter()
    registry = CollectorRegistry()
    registry.register(exporter)
    empty = CollectorRegistry()
    funnel_exporter._counts(empty, [])
    monkeypatch.setattr(
        funnel_exporter,
        "snapshot",
        Mock(
            side_effect=[
                empty,
                RuntimeError("sensitive-placeholder"),
                CollectorRegistry(),
            ]
        ),
    )
    exporter.refresh(None)
    assert b"ugc_funnel_unique" in generate_latest(registry)
    exporter.refresh(None)
    result = generate_latest(registry)
    assert b"ugc_funnel_unique" not in result
    assert b"ugc_funnel_snapshot_ok 0.0" in result
    assert "sensitive-placeholder" not in caplog.text
    exporter.refresh(None)
    assert b"ugc_funnel_snapshot_ok 1.0" in generate_latest(registry)


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_http_labels_and_metrics_failure(channel, monkeypatch):
    app = FastAPI()
    observe = Mock()
    emit = Mock()
    monkeypatch.setattr(traffic, "_SIGNALS", emit)

    @app.middleware("http")
    async def record(request: Request, call_next):
        return await traffic.observe_http(request, call_next, channel, observe)

    @app.post("/miniapp/api/financial/orders/{order_id}/invoice")
    async def checkout(order_id: str):
        return {"ok": True}

    @app.post("/miniapp/api/browser-payment/start")
    async def browser():
        return {"ok": True}

    @app.post("/webhook/" + channel)
    async def reject():
        raise HTTPException(403)

    path = "/miniapp/api/financial/orders/private-placeholder/invoice"
    with TestClient(app) as client:
        assert client.post(path).json() == {"ok": True}
        emit.labels.assert_called_with(channel, "miniapp", "invoice", "2xx")
        assert client.post("/webhook/" + channel).status_code == 403
        emit.labels.assert_called_with(channel, "webhook", "delivery", "4xx")
        assert (
            client.post("/miniapp/api/browser-payment/start").status_code == 200
        )
        emit.labels.assert_called_with("web", "browser", "checkout", "2xx")
        assert client.get("/private-placeholder").status_code == 404
        assert "private-placeholder" not in str(observe.call_args_list)
        assert "private-placeholder" not in str(emit.mock_calls)
        emit.labels.side_effect = RuntimeError
        observe.side_effect = RuntimeError
        assert client.post(path).json() == {"ok": True}
        assert client.post("/webhook/" + channel).status_code == 403


@pytest.mark.asyncio
async def test_queue_is_balanced_even_on_cancellation():
    slots = asyncio.Semaphore(0)
    before = traffic._WAITING._value.get()

    async def blocked():
        async with traffic.worker_slot(slots):
            pytest.fail("unavailable slot")

    task = asyncio.create_task(blocked())
    await asyncio.sleep(0)
    assert traffic._WAITING._value.get() == before + 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert traffic._WAITING._value.get() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [True, False])
async def test_api_unavailable_differs_from_unconfirmed(
    monkeypatch, unavailable
):
    signal = Mock()
    monkeypatch.setattr(instagram, "signal", signal)
    monkeypatch.setattr(instagram, "_dispatch_verification_result", AsyncMock())
    result = (
        instagram.VerificationApiUnavailable(uuid4()) if unavailable else None
    )
    service = SimpleNamespace(
        verify_code_by_instagram_sender=AsyncMock(return_value=result)
    )
    assert await instagram._process_single_messaging_event(
        {"sender": {"id": "sender"}, "message": {"text": "synthetic"}},
        service,
        Mock(),
    )
    signal.assert_called_once_with(
        "instagram",
        "webhook",
        "creator_verify",
        "unavailable" if unavailable else "unconfirmed",
    )
