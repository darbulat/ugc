"""Operational signals only. Never read a payload or put IDs into labels."""

import time
from contextlib import asynccontextmanager, suppress

from fastapi import HTTPException
from prometheus_client import Counter, Gauge, Histogram

from ugc_bot.metrics.collector import record_http_request

_SIGNALS = Counter(
    "ugc_flow_events",
    "Attempts and processing outcomes, including retries",
    ("channel", "interface", "step", "outcome"),
)
_WAITING = Gauge(
    "ugc_telegram_waiting_updates", "Updates waiting for a worker slot"
)
_WAIT = Histogram(
    "ugc_telegram_queue_wait_seconds", "Time until a worker slot is available"
)
_API = {
    "me": "entry",
    "legal/registration": "consent",
    "register/blogger": "creator_save",
    "register/blogger/confirm-agreement": "creator_agreement",
    "register/advertiser": "customer_save",
    "register/advertiser/confirm-agreement": "customer_agreement",
    "blogger/instagram-verification/start": "code",
    "blogger/instagram-verification/status": "verification_status",
    "manager/application/view": "manager_form",
    "manager/application/answer": "manager_answer",
    "financial/orders": "order",
    "orders": "order",
    "financial/orders/{order_id}/invoice": "invoice",
    "financial/orders/{order_id}/invoice/retry": "invoice_retry",
    "browser-payment/start": "checkout",
    "browser-payment/status": "checkout_status",
    "browser-payment/help": "checkout_help",
}


def initialize(channel: str) -> None:
    """Give sparse counters a baseline before their first increment."""
    with suppress(Exception):
        for status in ("2xx", "4xx", "5xx"):
            _SIGNALS.labels(channel, "webhook", "delivery", status)
        if channel == "instagram":
            for step in ("creator_processing", "manager_verify", "dispatch"):
                _SIGNALS.labels(channel, "webhook", step, "error")
            for outcome in (
                "verified",
                "unconfirmed",
                "unavailable",
                "mismatch",
                "review",
            ):
                _SIGNALS.labels(channel, "webhook", "creator_verify", outcome)
            return
        _SIGNALS.labels(channel, "bot", "entry", "attempt")
        _SIGNALS.labels(channel, "bot", "dispatch", "error")
        _SIGNALS.labels(channel, "bot", "handler", "error")
        for result in ("error", "rate_limit"):
            _SIGNALS.labels(channel, "api", "send", result)
        for step in set(_API.values()):
            for status in ("2xx", "4xx", "5xx"):
                _api_series(channel, step, status)


def _api_series(channel: str, step: str, status: str):
    # The receipt page runs in an ordinary browser, without signed init data.
    if step in ("checkout", "checkout_status", "checkout_help"):
        return _SIGNALS.labels("web", "browser", step, status)
    return _SIGNALS.labels(channel, "miniapp", step, status)


def signal(
    channel: str, interface: str, step: str, outcome: str = "attempt"
) -> None:
    with suppress(Exception):
        _SIGNALS.labels(channel, interface, step, outcome).inc()


@asynccontextmanager
async def worker_slot(semaphore):
    start = waiting()
    acquired = False
    try:
        async with semaphore:
            acquired = True
            dequeued(start)
            yield
    finally:
        if not acquired:
            dequeued(start)


def waiting() -> float:
    with suppress(Exception):
        _WAITING.inc()
    return time.monotonic()


def dequeued(start: float) -> None:
    with suppress(Exception):
        _WAITING.dec()
        _WAIT.observe(time.monotonic() - start)


def _observe(request, channel, status, duration, recorder):
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if not isinstance(path, str):
        path = "/static" if request.scope.get("endpoint") else "/unmatched"
    method = request.method
    if method not in (
        "GET",
        "POST",
        "HEAD",
        "OPTIONS",
        "DELETE",
        "PUT",
        "PATCH",
    ):
        method = "OTHER"
    if method == "POST":
        step = _API.get(path.removeprefix("/miniapp/api/"))
        if path == "/webhook/" + channel:
            signal(channel, "webhook", "delivery", f"{status // 100}xx")
        elif step and path.startswith("/miniapp/api/"):
            platform = request.scope.get("ugc_platform", channel)
            if platform in ("telegram", "max"):
                _api_series(platform, step, f"{status // 100}xx").inc()
    recorder(
        method=method, path=path, status_code=status, duration_seconds=duration
    )


async def observe_http(
    request, call_next, channel, recorder=record_http_request
):
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        with suppress(Exception):
            _observe(
                request, channel, status, time.perf_counter() - start, recorder
            )
