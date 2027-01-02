"""Tests for admin dashboard routes."""

import asyncio
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from ugc_bot.admin.app import create_admin_app
from ugc_bot.admin.auth import AdminAuth
from ugc_bot.admin.dashboard_service import AdminDashboardService
from ugc_bot.application.errors import OrderCreationError
from ugc_bot.container import Container
from ugc_bot.infrastructure.redis_cache import (
    serialize_admin_payload,
)

# Strong admin credentials for tests (not in config _WEAK_ADMIN_VALUES).
_TEST_ADMIN_PASSWORD = "Str0ng-Test-P@ssw0rd"
_TEST_ADMIN_SECRET = "test-s3cr3t-k3y-min-32-chars-long"


def _paginated(items: list[dict[str, Any]], total: int | None = None) -> dict:
    """Paginated response for list_creators / list_advertisers / list_orders."""
    n = total if total is not None else len(items)
    total_pages = max(1, (n + 24) // 25) if n else 1
    return {
        "items": items,
        "total": n,
        "page": 1,
        "per_page": 25,
        "total_pages": total_pages,
    }


def _build_admin_client(
    monkeypatch,  # type: ignore[no-untyped-def]
    *,
    dashboard_payload: dict[str, Any],
    creators: list[dict[str, Any]],
    advertisers: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    order_card: dict[str, Any],
) -> TestClient:
    """Create admin TestClient with mocked dashboard service."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value=dashboard_payload),
    )
    monkeypatch.setattr(
        AdminDashboardService, "get_dashboard_goals", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated(creators)),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated(advertisers)),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated(orders)),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value=order_card),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_creators_by_city",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_creator_base",
        AsyncMock(
            return_value={
                "registered": 1817,
                "funnel_accounts": 44,
                "sources": [
                    dict(
                        label="Telegram · src_creator_jobs",
                        accounts=44,
                        profiles=23,
                        registered=15,
                        advertisers=7,
                        managers=2,
                    )
                ],
                "funnel_no_agreement": 3,
                "reminded": 8,
                "reminded_twice": 3,
                "registered_after_reminder": 1,
            }
        ),
    )
    app = create_admin_app()
    return TestClient(app)


def test_dashboard_shell_opens_without_loading_metrics(monkeypatch) -> None:
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    metrics = AsyncMock(side_effect=AssertionError("Must load separately"))
    base = AsyncMock(side_effect=AssertionError("Must load separately"))
    counts = AsyncMock(side_effect=AssertionError("Must load separately"))
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", metrics)
    monkeypatch.setattr(AdminDashboardService, "get_creator_base", base)
    monkeypatch.setattr(
        AdminDashboardService, "get_worklist_attention_counts", counts
    )
    response = client.get("/admin/dashboard?period=30d")
    assert response.status_code == 200
    assert "Дашборд" in response.text and "Админка" in response.text
    assert 'href="/admin/order-model/list"' in response.text
    assert 'aria-busy="true"' in response.text
    assert "Загружаем показатели…" in response.text
    assert "dashboard-loader.js?v=" in response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "X-Dashboard-Content"
    metrics.assert_not_awaited()
    base.assert_not_awaited()
    counts.assert_not_awaited()


def test_dashboard_goals_fragment_returns_only_authenticated_counts(
    monkeypatch,
):
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    counts = AsyncMock(
        return_value={
            "completed_creators_count": 37,
            "picked_creators_count": 56,
            "responded_creators_count": 81,
            "managers_count": 9,
        }
    )
    monkeypatch.setattr(AdminDashboardService, "get_dashboard_goals", counts)
    path = "/admin/dashboard?period=30d"
    headers = {"X-Dashboard-Content": "goals"}
    auth = AdminAuth.authenticate
    auth.return_value = False
    assert client.get(path, headers=headers, follow_redirects=False).is_redirect
    counts.assert_not_awaited()

    auth.return_value = True
    counts.side_effect = [TimeoutError, counts.return_value]
    failed = client.get(path, headers=headers)
    assert failed.status_code == 503
    assert failed.headers["cache-control"] == "private, no-store"
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "X-Dashboard-Content"
    assert re.findall(r"<strong>(\d+)</strong>", response.text) == [
        "37",
        "56",
        "81",
        "9",
    ]
    assert "data-dashboard-content" not in response.text
    assert counts.await_count == 2
    AdminDashboardService.get_dashboard.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_fragment", "goals_fail"),
    [("goals", False), ("1", False), ("1", True)],
)
async def test_dashboard_fragments_share_cold_goals(
    monkeypatch, first_fragment, goals_fail
):
    monkeypatch.setenv("USE_REDIS_STORAGE", "false")
    counts = {"completed_creators_count": 37}
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={
            "registrations": {
                "creators": {"count": 0},
                "advertisers": {"count": 0},
            },
            "problems": {"open_complaints": 0},
            **counts,
        },
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    store = client.app.state.dashboard_snapshots
    share_goals = store.goals

    async def observe_goals(calculate):
        if started.is_set():
            joined.set()
        return await share_goals(calculate)

    async def get_goals():
        started.set()
        await release.wait()
        if goals_fail:
            raise TimeoutError
        return counts

    goals_mock = AsyncMock(side_effect=get_goals)
    monkeypatch.setattr(store, "goals", observe_goals)
    monkeypatch.setattr(
        AdminDashboardService, "get_dashboard_goals", goals_mock
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_worklist_attention_counts",
        AsyncMock(return_value={}),
    )
    other = "1" if first_fragment == "goals" else "goals"
    async with (
        client.app.router.lifespan_context(client.app),
        AsyncClient(
            transport=ASGITransport(app=client.app),
            base_url="http://testserver",
        ) as browser,
        asyncio.TaskGroup() as group,
    ):
        first = group.create_task(
            browser.get(
                "/admin/dashboard",
                headers={"X-Dashboard-Content": first_fragment},
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        second = group.create_task(
            browser.get(
                "/admin/dashboard", headers={"X-Dashboard-Content": other}
            )
        )
        await asyncio.wait_for(joined.wait(), timeout=2)
        AdminDashboardService.get_dashboard.assert_not_awaited()
        release.set()

    results = {first_fragment: first.result(), other: second.result()}
    assert results["1"].status_code == 200
    assert "data-dashboard-content" in results["1"].text
    assert 'data-period="7d"' in results["1"].text
    assert AdminDashboardService.get_dashboard.await_args.args == ("7d",)
    assert "<strong>37</strong>" in results["1"].text
    assert results["goals"].status_code == (503 if goals_fail else 200)
    goals_mock.assert_awaited_once()
    assert AdminDashboardService.get_dashboard.await_args.kwargs["goals"] == (
        None if goals_fail else counts
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_period_fails", [False, True])
async def test_dashboard_startup_warms_common_periods(
    monkeypatch, first_period_fails
):
    monkeypatch.setenv("USE_REDIS_STORAGE", "true")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("ADMIN_DASHBOARD_TIMEZONE", "UTC")
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    today = "dashboard-snapshot:v1:UTC:today"
    month = "dashboard-snapshot:v1:UTC:30d"
    goals = {"completed_creators_count": 37}
    saved = {}
    warmed = asyncio.Event()

    async def save(key, value, _ttl):
        saved[key] = value
        if key == "dashboard:snapshot-fresh:v1:UTC:30d":
            warmed.set()

    async def dashboard(period, **kwargs):
        if period == "today" and first_period_fails:
            raise SQLAlchemyError("Temporary synthetic query failure")
        if period == "30d":
            assert (today in saved) == (not first_period_fails)
        return {"period": period, **kwargs["goals"]}

    dashboard_mock = AsyncMock(side_effect=dashboard)
    goal_mock = AsyncMock(return_value=goals)
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", dashboard_mock)
    monkeypatch.setattr(AdminDashboardService, "get_dashboard_goals", goal_mock)
    monkeypatch.setattr(
        AdminDashboardService,
        "get_worklist_attention_counts",
        AsyncMock(return_value={}),
    )
    store = client.app.state.dashboard_snapshots
    store.cache = SimpleNamespace(
        get=AsyncMock(side_effect=saved.get),
        set=AsyncMock(side_effect=save),
    )
    async with client.app.router.lifespan_context(client.app):
        await asyncio.wait_for(warmed.wait(), timeout=3)
        assert month in saved
        assert (await store.read("UTC:30d"))["payload"] == {
            "period": "30d",
            **goals,
        }
    assert [call.args[0] for call in dashboard_mock.await_args_list] == [
        "today",
        "30d",
    ]
    goal_mock.assert_awaited_once()


@pytest.mark.parametrize("days_old", [0, 1])
def test_saved_dashboard_is_visible_without_waiting_for_new_counts(
    monkeypatch, days_old
):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    payload = {
        "registrations": {
            "creators": {"count": 0},
            "advertisers": {"count": 0},
        },
        "problems": {"open_complaints": 0},
        "payout_requests": [],
        "completed_creators_count": 37,
    }
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload=payload,
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    then = datetime.now(ZoneInfo("Europe/Moscow")) - timedelta(days=days_old)
    saved = {
        "payload": payload,
        "creator_base": {},
        "attention_counts": {
            "no_manager": 8,
            "inactive": 0,
            "position_review": 0,
        },
        "calculated_at": then.isoformat(),
        "counts_at": then.isoformat(),
        "period_date": then.date().isoformat(),
        "range_start": then.isoformat(),
    }
    store = client.app.state.dashboard_snapshots
    store.read = AsyncMock(return_value=saved)
    counts = AsyncMock(
        side_effect=AssertionError("Refresh belongs to the background request")
    )
    monkeypatch.setattr(
        AdminDashboardService, "get_worklist_attention_counts", counts
    )
    response = client.get("/admin/dashboard?period=today")
    assert response.status_code == 200
    assert "data-dashboard-content" in response.text
    assert "<strong>37</strong>" in response.text
    assert "Срез рассчитан" in response.text
    assert "Проверяем обновления" in response.text
    counts.assert_not_awaited()
    AdminDashboardService.get_dashboard.assert_not_awaited()
    if days_old:
        assert then.strftime("%d.%m.%Y") in response.text
        assert "Воронка регистрации · Сегодня" not in response.text


def test_admin_dashboard_html(monkeypatch) -> None:
    """HTML dashboard renders clickable worklist counts, including zero."""
    monkeypatch.setattr(
        AdminDashboardService,
        "get_worklist_attention_counts",
        AsyncMock(
            return_value={"no_manager": 3, "inactive": 0, "position_review": 6}
        ),
    )
    delayed = {
        "order_id": "11111111-1111-1111-1111-111111111111",
        "advertiser": "Компания",
        "offer_text": "Подбор креаторов",
        "created_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
        "age_hours": 101,
        "days_since_payment": 4.2,
        "selection_days": 7,
        "days_until_selection_due": 2,
        "selection_due_at": datetime(2026, 11, 12, tzinfo=timezone.utc),
        "selection_target_days": 3,
        "picked_count": 2,
        "needed_count": 10,
        "reasons": ["low_picked"],
    }
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={
            "period": "today",
            "registrations": {
                "creators": {"count": 1, "change_pct": 10.0},
                "advertisers": {"count": 2, "change_pct": -5.0},
            },
            "orders": {"active": 3, "completed": 1, "archived": 0},
            "problems": {"open_complaints": 0, "delays": 0},
            "order_attention": {
                "moderation": [
                    dict(delayed, age_hours=4, reasons=["waiting_moderation"])
                ],
                "delayed": [
                    delayed,
                    dict(delayed, days_until_selection_due=-1.2),
                    dict(
                        delayed,
                        days_since_payment=None,
                        selection_days=None,
                        selection_due_at=None,
                    ),
                ],
            },
            "delayed_orders": [],
            "open_complaints_list": [],
            "turnover_period": 0,
            "paid_orders": 3,
            "payments_by_currency": [
                {
                    "currency": "RUB",
                    "amount": "139000.00",
                    "count": 2,
                    "average_check": "69500.00",
                },
                {
                    "currency": "USD",
                    "amount": "250.10",
                    "count": 1,
                    "average_check": "250.10",
                },
            ],
            "referrals": {
                "referrers": [],
                "total_earned": None,
                "total_balance": None,
            },
            "payout_requests": [],
            "creators_by_city": [],
            "weekly_registrations": {
                "creators": {
                    "count": 8,
                    "previous_count": 4,
                    "change_pct": 100,
                },
                "advertisers": {
                    "count": 3,
                    "previous_count": 0,
                    "change_pct": None,
                },
            },
            "creator_metrics": {
                "profiles": 2128,
                "telegram": 2127,
                "bot_blocked": 207,
                "ever_worked": 195,
                "worked_period": 5,
                "first_period": 3,
                "returning_period": 2,
            },
            "admin_launches": [("usemycontent", 3)],
            "picked_creators_count": 100,
            "completed_creators_count": 37,
            "completed_creators_target": 1000,
            "responded_creators_count": 1205,
            "managers_count": 13,
            "managers_target": 100,
        },
        creators=[],
        advertisers=[],
        orders=[],
        order_card={"order_id": "x"},
    )
    response = client.get(
        "/admin/dashboard?period=today", headers={"X-Dashboard-Content": "1"}
    )
    assert response.status_code == 200
    assert response.headers["vary"] == "X-Dashboard-Content"
    assert response.headers["cache-control"] == "private, no-store"
    assert "4,2 дн. с оплаты" in response.text
    assert "Срок подбора 7 дн." in response.text
    assert "Осталось 2 дн." in response.text
    assert "Просрочено на 1,2 дн." in response.text
    assert response.text.count('class="card kpi') == 8
    assert response.text.count('data-view="') == 3
    assert "Средний чек · RUB" in response.text
    assert "69 500,00" in response.text
    assert "Средний чек · USD" in response.text
    assert "Ориентир админки 3 дн." in response.text
    assert "Дата оплаты неизвестна" in response.text
    assert "Данные о менеджере обновляются" in response.text
    assert "101 ч с создания" not in response.text
    assert "data-dashboard-content" in response.text
    assert 'href="/admin/orders?period=today"' in response.text
    assert "139 000,00" in response.text and "250,10" in response.text
    assert (
        response.text.index("Требует внимания")
        < response.text.index("Показатели за период")
        < response.text.index("Динамика за период")
        < response.text.index("Состояние базы")
        < response.text.index("Дополнительная аналитика")
        < response.text.index('id="dashboard-goals"')
    )
    attention = response.text.split('class="attention-queues"', 1)[1].split(
        "</section>", 1
    )[0]
    labels = [
        "На модерации",
        "Проблемы с подбором",
        "Заявки на вывод",
        "Позиции на проверку",
        "Открытые жалобы",
        "Без менеджера",
        "Давно без активности",
        "Давно без оплаты",
    ]
    assert sorted(labels, key=attention.index) == labels
    for key in ("moderation", "delayed"):
        assert f'attention-queue--{key}">' in attention
    review_link = attention.split(
        'href="http://testserver/admin/order-review?include_unpicked=false">',
        1,
    )[1].split("</a>", 1)[0]
    assert "Позиции на проверку" in review_link
    assert "<strong>6</strong>" in review_link
    for key, label, total, progress, target in (
        ("completed_creators", "Завершили заказ", "37", 37, 1000),
        ("picked_creators", "Получили назначение", "100", 100, 1000),
        ("responded_creators", "Откликнулись на оффер", "1 205", 1000, 1000),
        ("managers", "Менеджеры", "13", 13, 100),
    ):
        goal = response.text.split(f'id="goal-{key}"', 1)[1].split(
            "</section>", 1
        )[0]
        assert goal.startswith(f">{label}</h2>")
        assert f"<strong>{total}</strong>" in goal.split("</span>", 1)[0]
        assert (
            f'aria-labelledby="goal-{key}"\n           '
            f'aria-valuenow="{progress}" aria-valuemin="0" '
            f'aria-valuemax="{target}"'
        ) in goal
    for key, label, count in (
        ("no_manager", "Без менеджера", 3),
        ("inactive", "Давно без активности", 0),
    ):
        link = response.text.split(
            f'href="/admin/order-model/list?group=work&amp;{key}=1">', 1
        )[1].split("</a>", 1)[0]
        assert label in link and f"<strong>{count}</strong>" in link
    assert "Последние 7 дней к предыдущим 7 дням" in response.text
    assert "было 4" in response.text and "+100,0%" in response.text
    assert "было 0" in response.text
    assert "Состояние базы" in response.text
    assert "base_segment=registered" in response.text
    assert "base_segment=archived_registration" in response.text
    assert "base_segment=funnel_archived" in response.text
    assert "base_segment=registered_after_reminder" in response.text
    summary = response.text.split("Напоминания о регистрации · за всё время")[
        1
    ].split("</article>")[0]
    assert 'class="metric__value">11</strong>' in summary
    assert 'class="metric__value">12,5%</strong>' in summary
    assert "1817" in response.text
    assert "base_segment=worked&amp;work_period=today" in response.text
    assert "work_period=90d" not in response.text
    assert "Воронка регистрации · Сегодня" in response.text
    assert "Источники регистраций · Сегодня" in response.text
    assert "Telegram · src_creator_jobs" in response.text
    assert "Заявки менеджеров" in response.text
    assert (
        "base_segment=funnel_no_agreement&amp;work_period=today"
        in response.text
    )
    assert "Участие в заказах · Сегодня" in response.text
    for activity in ("offered", "responded", "registered"):
        assert (
            f"base_segment={activity}_via_telegram&amp;work_period=today"
            in response.text
        )
    assert response.text.count("<summary>Охват MAX</summary>") == 1
    assert "<summary>Как считаем</summary>" not in response.text
    assert "@usemycontent" in response.text and "0 ₽" in response.text
    yesterday = client.get(
        "/admin/dashboard?period=yesterday&work_period=30d",
        headers={"X-Dashboard-Content": "1"},
    )
    assert yesterday.status_code == 200
    assert "Участие в заказах · Вчера" in yesterday.text
    assert "base_segment=worked&amp;work_period=yesterday" in yesterday.text
    legacy = client.get(
        "/admin/dashboard?work_period=7d",
        headers={"X-Dashboard-Content": "1"},
    )
    assert "Участие в заказах · 7 дней" in legacy.text
    assert "из 1 000" in response.text
    assert "progress-bar" in response.text


def test_admin_dashboard_mvp_redirects_to_dashboard(monkeypatch) -> None:
    """dashboard-mvp redirects to /admin/dashboard without intermediate page."""
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={
            "period": "today",
            "registrations": {"creators": {}, "advertisers": {}},
            "orders": {},
            "problems": {},
            "delayed_orders": [],
            "open_complaints_list": [],
            "turnover_period": 0,
            "referrals": {},
            "payout_requests": [],
        },
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    response = client.get("/admin/dashboard-mvp", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers.get("location") == "/admin/dashboard"


def test_admin_creators_page_offers_city_filter(monkeypatch) -> None:
    """Nonempty cities appear as selectable filters."""
    get_creators_by_city_mock = AsyncMock(
        return_value=[
            {"city": "Moscow", "count": 5},
            {"city": "", "count": 2},
        ]
    )
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={"order_id": "x"},
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_creators_by_city",
        get_creators_by_city_mock,
    )
    response = client.get("/admin/users/creators?period=today")
    assert response.status_code == 200
    assert 'name="city"' in response.text
    assert '<option value="moscow">Moscow</option>' in response.text
    get_creators_by_city_mock.assert_called_once()


def test_admin_referrers_html(monkeypatch) -> None:
    """Referrers page renders with mocked data."""
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={
            "registrations": {},
            "orders": {},
            "problems": {},
            "delayed_orders": [],
            "open_complaints_list": [],
            "turnover_period": None,
            "referrals": {
                "referrers": [
                    {
                        "user_id": "u1",
                        "telegram": "@m",
                        "referral_code": "r1",
                        "balance": 10.0,
                        "total_referred": 2,
                        "referred_creators": 1,
                        "referred_advertisers": 1,
                        "new_in_period": 0,
                    }
                ],
                "referrers_total": 1,
                "referrers_page": 1,
                "referrers_per_page": 25,
                "referrers_total_pages": 1,
                "referrers_sort": "balance",
                "referrers_order": "desc",
                "referrers_filter": "all",
                "total_earned": 100.0,
                "total_balance": 50.0,
            },
            "payout_requests": [],
        },
        creators=[],
        advertisers=[],
        orders=[],
        order_card={},
    )
    response = client.get("/admin/referrers?period=today")
    assert response.status_code == 200
    assert "Рефералы" in response.text


def test_admin_creators_html_with_filters(monkeypatch) -> None:
    """Creators page renders with only_new and with_complaints filters."""
    creators = [
        {
            "user_id": "u1",
            "username": "Creator",
            "instagram": "https://instagram.com/u",
            "city": "Moscow",
            "created_at": "2026-01-01",
            "instagram_followers_count": 0,
            "responses": 1,
            "complaints": 1,
            "status": "active",
        }
    ]
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=creators,
        advertisers=[],
        orders=[],
        order_card={},
    )
    response = client.get(
        "/admin/users/creators?period=today&only_new=true&with_complaints=true"
    )
    assert response.status_code == 200
    assert "creators" in response.text.lower() or "Заказчики" in response.text


def test_admin_advertisers_html(monkeypatch) -> None:
    """Advertisers page renders with mocked data."""
    advertisers = [
        {
            "user_id": "a1",
            "name": "Brand",
            "username": "Customer",
            "created_at": "2026-01-01",
            "orders_total": 0,
            "orders_completed": 0,
            "complaints": 0,
        }
    ]
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=advertisers,
        orders=[],
        order_card={},
    )
    response = client.get("/admin/users/advertisers")
    assert response.status_code == 200


def test_admin_orders_html_with_status_filter(monkeypatch) -> None:
    """Orders page renders with status filter."""
    orders = [
        {
            "order_id": "order-1",
            "advertiser": "Brand",
            "status_label": "active",
            "picked_count": 1,
            "needed_count": 3,
            "created_at": "2026-01-01T00:00:00",
            "status_age_hours": 12.0,
            "has_problem": False,
        }
    ]
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=orders,
        order_card={"order_id": "order-1"},
    )
    response = client.get("/admin/orders?period=today&status=active")
    assert response.status_code == 200


def test_admin_order_detail_html(monkeypatch) -> None:
    """Order detail page renders when order exists."""
    from uuid import uuid4

    order_id = uuid4()
    order_card = {
        "order_id": str(order_id),
        "advertiser": "Brand",
        "description": "Test offer",
        "order_type": "ugc_only",
        "bloggers_needed": 3,
        "picked_count": 1,
        "progress": 0.33,
        "created_at": "2026-01-01T00:00:00",
        "completed_at": None,
        "status_label": "active",
        "status_age_hours": 12.0,
        "has_problem": False,
    }
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card=order_card,
    )
    response = client.get(f"/admin/orders/{order_id}")
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("name", "telegram", "show_contact"),
    [
        ("Sh_renetta", "@Sh_renetta", False),
        (" @SH_RENETTA ", "sh_renetta", False),
        (None, "@Sh_renetta", False),
        ("Рената", "@Sh_renetta", True),
        ("Рената", None, False),
    ],
)
def test_order_manager_profile_does_not_repeat_the_same_handle(
    monkeypatch, name, telegram, show_contact
):
    order_id = "11111111-1111-1111-1111-111111111111"
    manager_id = "22222222-2222-2222-2222-222222222222"
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={
            "order_id": order_id,
            "status_label": "active",
            "managers": [
                {"id": manager_id, "name": name, "telegram": telegram}
            ],
        },
    )
    response = client.get(f"/admin/orders/{order_id}")
    assert response.status_code == 200
    manager = response.text.split('class="order-manager"', 1)[1].split(
        "</span>", 1
    )[0]
    assert f"/admin/users/{manager_id}?from_order={order_id}" in manager
    assert manager.count("<a ") == (2 if show_contact else 1)
    assert ("https://t.me/" in manager) is show_contact


def test_admin_creates_browser_link_with_csrf_and_reads_paid_status(
    monkeypatch,
) -> None:
    from uuid import uuid4

    order_id = uuid4()
    checkout = SimpleNamespace(
        can_create=True,
        view=AsyncMock(return_value={"state": "available"}),
        switch_to_browser=AsyncMock(),
    )
    monkeypatch.setenv("YOOKASSA_BROWSER_SHOP_ID", "123")
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "@synthetic_bot")
    monkeypatch.setattr(
        Container, "build_browser_checkout", lambda self: checkout
    )
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={"order_id": str(order_id), "status_label": "new"},
    )
    assert client.app.state.browser_checkout is checkout
    url = f"/admin/orders/{order_id}/browser-payment"
    form = client.get(f"/admin/orders/{order_id}")
    assert "Переключить на оплату в браузере" in form.text
    assert "receipt_email" not in form.text
    assert form.headers["cache-control"] == "private, no-store"
    token = re.search(r'name="csrf_token" value="([^"]+)"', form.text)[1]
    assert client.post(url, data={}).status_code == 403
    checkout.switch_to_browser.assert_not_awaited()
    response = client.post(
        url,
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    checkout.switch_to_browser.assert_awaited_once_with(order_id)
    link = f"https://bot.example.test/miniapp/browser-payment.html#{uuid4()}"
    checkout.view.return_value = {
        "state": "available",
        "url": link,
        "telegram_disabled": True,
    }
    detail = client.get(f"/admin/orders/{order_id}").text
    assert link in detail
    assert "Скопировать сообщение клиенту" in detail
    assert "введите email для чека" in detail
    checkout.view.return_value["state"] = "pending"
    pending = client.get(f"/admin/orders/{order_id}").text
    assert link in pending and "Перейти в ЮKassa" in pending
    assert "введите email для чека" not in pending
    checkout.view.return_value["state"] = "review"
    review = client.get(f"/admin/orders/{order_id}").text
    assert "Мы сверяем результат оплаты" in review
    assert "Перейти в ЮKassa" not in review
    assert "Переключить на оплату в браузере" not in detail
    review_link = (
        f"https://t.me/synthetic_bot?startapp=payreview_{order_id.hex}"
    )
    assert review_link not in client.get(f"/admin/orders/{order_id}").text
    checkout.view.return_value = {"state": "telegram_pending", "url": link}
    detail = client.get(f"/admin/orders/{order_id}").text
    assert review_link in detail
    assert link not in detail
    checkout.switch_to_browser.side_effect = OrderCreationError(
        "browser_payment_paused"
    )
    response = client.post(url, data={"csrf_token": token})
    assert "Создание платёжных ссылок приостановлено" in response.text
    checkout.switch_to_browser.side_effect = LookupError("missing order")
    response = client.post(url, data={"csrf_token": token})
    assert response.status_code == 404
    client.app.state.browser_checkout = None
    assert client.post(url, data={"csrf_token": token}).status_code == 503
    assert client.get(url).json() is None
    client.app.state.browser_checkout = checkout
    checkout.view.return_value = {"state": "paid", "url": None}
    assert client.get(url).json() == {"state": "paid", "url": None}
    paid = client.get(f"/admin/orders/{order_id}")
    assert 'class="badge badge--ok" role="status">Оплачен</span>' in paid.text
    assert 'id="browser-payment"' not in paid.text
    assert "Переключить на оплату в браузере" not in paid.text
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    assert client.get(url).status_code == 401


def test_admin_dashboard_api(monkeypatch) -> None:
    """Dashboard API returns payload."""
    payload = {
        "period": "today",
        "registrations": {"creators": {"count": 0, "change_pct": None}},
        "orders": {"active": 0, "completed": 0, "archived": 0},
        "problems": {"open_complaints": 0, "delays": 0},
        "delayed_orders": [],
        "open_complaints_list": [],
        "turnover_period": 0,
        "referrals": {
            "referrers": [],
            "total_earned": None,
            "total_balance": None,
        },
        "payout_requests": [],
    }
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload=payload,
        creators=[],
        advertisers=[],
        orders=[],
        order_card={"order_id": "x"},
    )
    response = client.get("/admin/api/dashboard?period=today")
    assert response.status_code == 200
    assert response.json() == payload


@pytest.mark.timeout(15)
def test_admin_orders_api(monkeypatch) -> None:
    """Orders API returns paginated list."""
    orders = [
        {
            "order_id": "order-1",
            "advertiser": "Brand",
            "status_label": "active",
            "picked_count": 1,
            "needed_count": 3,
            "created_at": "2026-01-01T00:00:00",
            "status_age_hours": 12.0,
            "has_problem": False,
        }
    ]
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=orders,
        order_card={"order_id": "order-1"},
    )
    response = client.get("/admin/api/orders?period=today")
    assert response.status_code == 200
    data = response.json()
    assert data["items"] == orders
    assert data["total"] == 1
    assert "page" in data
    assert "per_page" in data
    assert "total_pages" in data


def test_admin_api_returns_401_when_not_authenticated(monkeypatch) -> None:
    """API routes return 401 when admin session is missing."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get("/admin/api/dashboard")
    assert response.status_code == 401


def test_dashboard_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second request returns cached response; get_dashboard called once."""
    cached_payload = {"period": "today", "cached": True, "orders": {}}
    serialized = serialize_admin_payload(cached_payload)

    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()

    get_dashboard_mock = AsyncMock(
        return_value={"period": "today", "orders": {}}
    )
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        get_dashboard_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )

    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)

    r1 = client.get("/admin/api/dashboard?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/dashboard?period=today")
    assert r2.status_code == 200
    assert r2.json() == cached_payload
    assert get_dashboard_mock.call_count == 1


def test_dashboard_charts_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Charts API cache hit; get_dashboard_charts called once."""
    cached_charts = {"series": [], "labels": []}
    serialized = serialize_admin_payload(cached_charts)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    get_charts_mock = AsyncMock(return_value={"series": [], "labels": []})
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard_charts",
        get_charts_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/api/dashboard/charts?period=7d")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/dashboard/charts?period=7d")
    assert r2.status_code == 200
    assert r2.json() == cached_charts
    assert get_charts_mock.call_count == 1


def test_creators_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creators API cache hit on second request; list_creators called once."""
    cached = _paginated([{"user_id": "u1", "nickname": "c1"}])
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    list_creators_mock = AsyncMock(return_value=_paginated([]))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        list_creators_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/api/users/creators?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/users/creators?period=today")
    assert r2.status_code == 200
    assert r2.json() == cached
    assert list_creators_mock.call_count == 1


def test_search_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Search API cache hit on second request; search_users called once."""
    cached = {"query": "x", "users": []}
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    search_mock = AsyncMock(return_value=[])
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "search_users",
        search_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/api/search?q=x")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/search?q=x")
    assert r2.status_code == 200
    assert r2.json() == cached
    assert search_mock.call_count == 1


def test_orders_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Orders API cache hit on second request; list_orders called once."""
    cached = _paginated([{"order_id": "o1", "status_label": "active"}])
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    list_orders_mock = AsyncMock(return_value=_paginated([]))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        list_orders_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/api/orders?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/orders?period=today")
    assert r2.status_code == 200
    assert r2.json() == cached
    assert list_orders_mock.call_count == 1


def test_dashboard_html_uses_cache_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Historical metrics use the cache and worklist counts stay current."""
    payload = {
        "period": "today",
        "registrations": {
            "creators": {"count": 0, "change_pct": 0.0},
            "advertisers": {"count": 0, "change_pct": 0.0},
        },
        "orders": {"active": 0, "completed": 0, "archived": 0},
        "problems": {"open_complaints": 0, "delays": 0},
        "delayed_orders": [],
        "open_complaints_list": [],
        "turnover_period": 0,
        "referrals": {
            "referrers": [],
            "total_earned": None,
            "total_balance": None,
        },
        "payout_requests": [],
    }
    values = {}
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=lambda key: values.get(key))

    async def put(key, value, _ttl):
        values[key] = value

    mock_cache.set = AsyncMock(side_effect=put)
    get_dashboard_mock = AsyncMock(return_value=payload)
    counts_mock = AsyncMock(
        side_effect=[
            {"no_manager": 4, "inactive": 2, "position_review": 1},
            {"no_manager": 3, "inactive": 2, "position_review": 0},
        ]
    )
    monkeypatch.setattr(
        AdminDashboardService, "get_worklist_attention_counts", counts_mock
    )
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        get_dashboard_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService, "get_creator_base", AsyncMock(return_value={})
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get(
        "/admin/dashboard?period=today", headers={"X-Dashboard-Content": "1"}
    )
    assert r1.status_code == 200
    assert "data-dashboard-content" in r1.text
    r2 = client.get(
        "/admin/dashboard?period=today", headers={"X-Dashboard-Content": "1"}
    )
    assert r2.status_code == 200
    assert get_dashboard_mock.call_count == 1
    assert counts_mock.await_count == 2
    href = 'href="/admin/order-model/list?group=work&amp;no_manager=1">'
    assert "<strong>4</strong>" in r1.text.split(href, 1)[1].split("</a>", 1)[0]
    assert "<strong>3</strong>" in r2.text.split(href, 1)[1].split("</a>", 1)[0]
    href = 'href="http://testserver/admin/order-review?include_unpicked=false">'
    assert "<strong>1</strong>" in r1.text.split(href, 1)[1].split("</a>", 1)[0]
    assert "<strong>0</strong>" in r2.text.split(href, 1)[1].split("</a>", 1)[0]


def test_referrers_html_uses_cache_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Referrers HTML cache hit on second request; get_dashboard called once."""
    payload = {
        "period": "today",
        "registrations": {
            "creators": {"count": 0, "change_pct": 0.0},
            "advertisers": {"count": 0, "change_pct": 0.0},
        },
        "orders": {"active": 0, "completed": 0, "archived": 0},
        "problems": {"open_complaints": 0, "delays": 0},
        "delayed_orders": [],
        "open_complaints_list": [],
        "turnover_period": 0,
        "referrals": {
            "referrers": [],
            "referrers_total": 0,
            "referrers_page": 1,
            "referrers_per_page": 25,
            "referrers_total_pages": 1,
            "total_earned": None,
            "total_balance": None,
        },
        "payout_requests": [],
    }
    serialized = serialize_admin_payload(payload)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    get_dashboard_mock = AsyncMock(return_value=payload)
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        get_dashboard_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/referrers?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/referrers?period=today")
    assert r2.status_code == 200
    assert get_dashboard_mock.call_count == 1


def test_advertisers_api_returns_cached_response_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advertisers API cache hit on second request; list_advertisers once."""
    cached = _paginated([{"user_id": "a1", "nickname": "adv1"}])
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    list_adv_mock = AsyncMock(return_value=_paginated([]))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        list_adv_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/api/users/advertisers")
    assert r1.status_code == 200
    r2 = client.get("/admin/api/users/advertisers")
    assert r2.status_code == 200
    assert r2.json() == cached
    assert list_adv_mock.call_count == 1


def test_admin_search_html_uses_cache_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Search HTML cache hit on second request; search_users called once."""
    cached = {"query": "q", "users": [{"user_id": "u1", "nickname": "u1"}]}
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    search_mock = AsyncMock(return_value=[])
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "search_users",
        search_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/search?q=q")
    assert r1.status_code == 200
    r2 = client.get("/admin/search?q=q")
    assert r2.status_code == 200
    assert search_mock.call_count == 1


def test_admin_creators_html_uses_cache_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creators list HTML cache hit on second request; list_creators once."""
    cached = _paginated([])
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    list_creators_mock = AsyncMock(return_value=_paginated([]))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        list_creators_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_creators_by_city",
        AsyncMock(return_value=[]),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/users/creators?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/users/creators?period=today")
    assert r2.status_code == 200
    assert list_creators_mock.call_count == 1


def test_admin_orders_html_uses_cache_on_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Orders list HTML cache hit on second request; list_orders once."""
    cached = _paginated([{"order_id": "o1", "status_label": "active"}])
    serialized = serialize_admin_payload(cached)
    mock_cache = MagicMock()
    mock_cache.get = AsyncMock(side_effect=[None, serialized])
    mock_cache.set = AsyncMock()
    list_orders_mock = AsyncMock(return_value=_paginated([]))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        list_orders_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )
    with patch(
        "ugc_bot.admin.app.AdminCache",
        MagicMock(return_value=mock_cache),
    ):
        app = create_admin_app()
    client = TestClient(app)
    r1 = client.get("/admin/orders?period=today")
    assert r1.status_code == 200
    r2 = client.get("/admin/orders?period=today")
    assert r2.status_code == 200
    assert list_orders_mock.call_count == 1


def test_admin_advertisers_redirect_when_not_authenticated(monkeypatch) -> None:
    """Advertisers page redirects to login when not authenticated."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get("/admin/users/advertisers", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert "/admin/login" in response.headers.get("location", "")


def test_admin_orders_redirect_when_not_authenticated(monkeypatch) -> None:
    """Orders page redirects to login when not authenticated."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get("/admin/orders", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert "/admin/login" in response.headers.get("location", "")


@pytest.mark.timeout(15)
def test_admin_orders_with_status_filter(monkeypatch) -> None:
    """Orders API passes status filter to list_orders."""
    orders = [
        {
            "order_id": "order-1",
            "advertiser": "Brand",
            "status_label": "closed",
            "picked_count": 1,
            "needed_count": 3,
            "created_at": "2026-01-01T00:00:00",
            "status_age_hours": 12.0,
            "has_problem": False,
        }
    ]
    list_orders_mock = AsyncMock(return_value=_paginated(orders))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        list_orders_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )

    app = create_admin_app()
    client = TestClient(app)
    response = client.get("/admin/api/orders?period=today&status=closed")
    assert response.status_code == 200
    list_orders_mock.assert_called_once_with(
        period="today",
        status_filter="closed",
        page=1,
        per_page=25,
        sort="created_at",
        order="desc",
    )


def test_admin_order_detail_redirect_when_not_authenticated(
    monkeypatch,
) -> None:
    """Order detail page redirects to login when not authenticated."""
    from uuid import uuid4

    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(
        f"/admin/orders/{uuid4()}",
        follow_redirects=False,
    )
    assert response.status_code in (302, 307)
    assert "/admin/login" in response.headers.get("location", "")


def test_order_model_edit_redirects_when_not_authenticated(
    monkeypatch,
) -> None:
    """SQLAdmin order-model edit redirects to login when not authenticated."""
    from uuid import uuid4

    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    order_id = uuid4()
    response = client.get(
        f"/admin/order-model/edit/{order_id}",
        follow_redirects=False,
    )
    assert response.status_code in (302, 307)
    assert "/admin/login" in response.headers.get("location", "")


def test_admin_order_detail_404_when_not_found(monkeypatch) -> None:
    """Order detail page returns 404 when order not found."""
    from uuid import uuid4

    order_id = uuid4()
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(f"/admin/orders/{order_id}")
    assert response.status_code == 404


@pytest.mark.parametrize("with_history", [False, True])
def test_admin_user_card_html(monkeypatch, with_history) -> None:
    """User card page renders with mocked user data."""
    from uuid import uuid4

    user_id = uuid4()
    user_card = {
        "user_id": str(user_id),
        "username": "john",
        "telegram": "@john",
        "external_id": "ext1",
        "status": "active",
        "blogger_profile": None,
        "advertiser_profile": None,
    }
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_user_card",
        AsyncMock(return_value=user_card),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )

    if with_history:

        async def consent_history(subject_id, *, website=False):
            return [
                {
                    "kind": "website_lead" if website else "registration",
                    "channel": "website" if website else "telegram",
                    "form": "business_brief" if website else None,
                    "version": "ru-consent-5",
                    "recorded_at": datetime(2026, 12, 4, tzinfo=timezone.utc),
                    "withdrawn_at": None,
                }
            ]

        record_withdrawal = AsyncMock()
        monkeypatch.setattr(
            AdminDashboardService,
            "legal_evidence",
            lambda _: SimpleNamespace(
                history=consent_history, withdraw_registration=record_withdrawal
            ),
        )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(f"/admin/users/{user_id}")
    assert response.status_code == 200
    assert "Карточка пользователя" in response.text
    assert "@john" in response.text
    assert "Согласия и документы" in response.text
    if with_history:
        assert "ru-consent-5" in response.text
        lead = client.get("/admin/consents", params={"lead": str(uuid4())})
        assert lead.status_code == 200 and "business_brief" in lead.text
        missing = client.get("/admin/consents", params={"lead": "invalid"})
        assert missing.status_code == 200
        assert "Подтверждение по этому номеру не найдено" in missing.text
        path = f"/admin/users/{user_id}/registration-consent/withdraw"
        assert client.post(path).status_code == 403
        record_withdrawal.assert_not_called()
        token = re.search(r'name="csrf_token" value="([^"]+)"', response.text)[
            1
        ]
        withdrawal = client.post(
            path, data={"csrf_token": token}, follow_redirects=False
        )
        assert withdrawal.status_code == 303
        assert withdrawal.headers["location"].endswith("#legal-evidence")
        record_withdrawal.assert_awaited_once_with(user_id)


def test_admin_user_card_redirect_when_not_authenticated(
    monkeypatch,
) -> None:
    """User card page redirects to login when not authenticated."""
    from uuid import uuid4

    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(
        f"/admin/users/{uuid4()}",
        follow_redirects=False,
    )
    assert response.status_code in (302, 307)
    assert "/admin/login" in response.headers.get("location", "")
    history = client.get("/admin/consents", follow_redirects=False)
    withdrawal = client.post(
        f"/admin/users/{uuid4()}/registration-consent/withdraw",
        follow_redirects=False,
    )
    assert "/admin/login" in history.headers["location"]
    assert "/admin/login" in withdrawal.headers["location"]


def test_admin_user_card_404_when_not_found(monkeypatch) -> None:
    """User card page returns 404 when user not found."""
    from uuid import uuid4

    user_id = uuid4()
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_user_card",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(f"/admin/users/{user_id}")
    assert response.status_code == 404


def test_admin_creators_api_with_complaints_filter(monkeypatch) -> None:
    """Creators API passes with_complaints to list_creators."""
    creators = [
        {
            "user_id": "u1",
            "instagram_url": "https://instagram.com/u",
            "created_at": "2026-01-01",
            "has_complaints": True,
        }
    ]
    list_creators_mock = AsyncMock(return_value=_paginated(creators))
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        list_creators_mock,
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value={}),
    )

    app = create_admin_app()
    client = TestClient(app)
    response = client.get(
        "/admin/api/users/creators?period=today&with_complaints=true"
    )
    assert response.status_code == 200
    assert response.json()["items"] == creators
    list_creators_mock.assert_called_once_with(
        period="today",
        only_new=False,
        only_with_complaints=True,
        page=1,
        per_page=25,
        q=None,
        sort="created_at",
        order="desc",
    )


def test_admin_advertisers_api(monkeypatch) -> None:
    """Advertisers API returns paginated list."""
    advertisers = [
        {"user_id": "a1", "brand": "Brand", "created_at": "2026-01-01"}
    ]
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=advertisers,
        orders=[],
        order_card={},
    )
    response = client.get("/admin/api/users/advertisers")
    assert response.status_code == 200
    data = response.json()
    assert data["items"] == advertisers
    assert data["total"] == 1
    assert "page" in data
    assert "per_page" in data
    assert "total_pages" in data


def test_admin_order_api_404_when_not_found(monkeypatch) -> None:
    """Order API returns 404 when order not found."""
    from uuid import uuid4

    order_id = uuid4()
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )

    app = create_admin_app()
    client = TestClient(app)

    response = client.get(f"/admin/api/orders/{order_id}")
    assert response.status_code == 404


def test_admin_dashboard_charts_api(monkeypatch) -> None:
    """Charts API returns time-series data as JSON."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    charts_data = {
        "registrations_creators": [{"date": "2026-02-01", "count": 5}],
        "registrations_advertisers": [{"date": "2026-02-01", "count": 2}],
        "orders": [{"date": "2026-02-01", "count": 3}],
        "turnover": [{"date": "2026-02-01", "amount": 100.0}],
    }
    monkeypatch.setattr(
        AdminDashboardService,
        "get_dashboard_charts",
        AsyncMock(return_value=charts_data),
    )
    app = create_admin_app()
    client = TestClient(app)
    response = client.get("/admin/api/dashboard/charts?period=7d")
    assert response.status_code == 200
    data = response.json()
    assert "registrations_creators" in data
    assert data["orders"][0]["count"] == 3


def test_admin_search_api(monkeypatch) -> None:
    """Search API returns users as JSON."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "search_users",
        AsyncMock(return_value=[{"user_id": "u1", "username": "john"}]),
    )
    app = create_admin_app()
    client = TestClient(app)
    response = client.get("/admin/api/search?q=john")
    assert response.status_code == 200
    data = response.json()
    assert data["query"] == "john"
    assert len(data["users"]) == 1
    assert data["users"][0]["username"] == "john"


def test_admin_search_page_html(monkeypatch) -> None:
    """Search page renders with query and users."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "search_users",
        AsyncMock(return_value=[{"user_id": "u1", "username": "jane"}]),
    )
    app = create_admin_app()
    client = TestClient(app)
    response = client.get("/admin/search?q=jane")
    assert response.status_code == 200
    assert "jane" in response.text or "search" in response.text.lower()


@pytest.mark.parametrize("headers", [{}, {"X-Dashboard-Content": "1"}])
def test_admin_dashboard_redirects_to_login_when_not_authenticated(
    monkeypatch,
    headers,
) -> None:
    """Dashboard HTML redirects to /admin/login when auth fails."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", AsyncMock())
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(AdminDashboardService, "get_order_card", AsyncMock())
    app = create_admin_app()
    client = TestClient(app, follow_redirects=False)
    response = client.get("/admin/dashboard?period=today", headers=headers)
    assert response.status_code in (302, 307)
    assert "/admin/login" in (response.headers.get("location") or "")


def test_admin_referrers_redirects_to_login_when_not_authenticated(
    monkeypatch,
) -> None:
    """Referrers HTML redirects to /admin/login when auth fails."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", AsyncMock())
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(AdminDashboardService, "get_order_card", AsyncMock())
    app = create_admin_app()
    client = TestClient(app, follow_redirects=False)
    response = client.get(
        "/admin/referrers?period=today&referrers_page=1&referrers_per_page=25"
    )
    assert response.status_code in (302, 307)
    assert "/admin/login" in (response.headers.get("location") or "")


def test_admin_creators_redirects_to_login_when_not_authenticated(
    monkeypatch,
) -> None:
    """Creators list HTML redirects to /admin/login when auth fails."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(AdminDashboardService, "get_order_card", AsyncMock())
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", AsyncMock())
    app = create_admin_app()
    client = TestClient(app, follow_redirects=False)
    response = client.get(
        "/admin/users/creators?period=today&page=1&per_page=25&only_new=false&with_complaints=false"
    )
    assert response.status_code in (302, 307)
    assert "/admin/login" in (response.headers.get("location") or "")


def test_admin_search_page_redirects_to_login_when_not_authenticated(
    monkeypatch,
) -> None:
    """Search page redirects to /admin/login when auth fails."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(AdminDashboardService, "search_users", AsyncMock())
    monkeypatch.setattr(AdminDashboardService, "get_dashboard", AsyncMock())
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(AdminDashboardService, "get_order_card", AsyncMock())
    app = create_admin_app()
    client = TestClient(app, follow_redirects=False)
    response = client.get("/admin/search?q=test")
    assert response.status_code in (302, 307)
    assert "/admin/login" in (response.headers.get("location") or "")


def test_admin_order_api_returns_order_when_found(monkeypatch) -> None:
    """Order API returns 200 and order dict when order exists."""
    from uuid import uuid4

    order_id = uuid4()
    order_card = {
        "order_id": str(order_id),
        "status": "active",
        "title": "Test",
    }
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setattr(AdminAuth, "authenticate", AsyncMock(return_value=True))
    monkeypatch.setattr(
        AdminDashboardService,
        "get_order_card",
        AsyncMock(return_value=order_card),
    )
    monkeypatch.setattr(
        AdminDashboardService, "get_dashboard", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_creators",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_advertisers",
        AsyncMock(return_value=_paginated([])),
    )
    monkeypatch.setattr(
        AdminDashboardService,
        "list_orders",
        AsyncMock(return_value=_paginated([])),
    )
    app = create_admin_app()
    client = TestClient(app)
    response = client.get(f"/admin/api/orders/{order_id}")
    assert response.status_code == 200
    assert response.json() == order_card


@pytest.mark.parametrize(
    "path",
    [
        "/admin/orders/00000000-0000-0000-0000-000000000123",
        "/admin/order-model/edit/00000000-0000-0000-0000-000000000123",
    ],
)
def test_order_deep_link_survives_login(monkeypatch, path) -> None:
    """Both card entry points return to the requested order after login."""
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    client = TestClient(create_admin_app())
    response = client.get(path, follow_redirects=False)
    assert response.status_code in (302, 307)
    login = client.post(
        "/admin/login",
        data={"username": "admin", "password": _TEST_ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert login.status_code == 302
    assert login.headers["location"] == path


@pytest.mark.parametrize(
    "target", ["https://evil.test/steal", "//evil.test/steal", "/admin/%5cevil"]
)
def test_login_rejects_external_return_target(monkeypatch, target) -> None:
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("ADMIN_SECRET", _TEST_ADMIN_SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    client = TestClient(create_admin_app())
    login = client.post(
        "/admin/login",
        params={"return_to": target},
        data={"username": "admin", "password": _TEST_ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert login.status_code == 302
    assert login.headers["location"] in ("/admin/", "http://testserver/admin/")


def test_closed_order_bank_transfer_action(monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4

    order_id = uuid4()
    receipt = {"amount_minor": 500000, "recorded_at": None}
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card={
            "order_id": str(order_id),
            "status_label": "closed",
            "bank_transfer": receipt,
        },
    )
    action = AsyncMock(return_value=True)
    monkeypatch.setattr(AdminDashboardService, "confirm_bank_transfer", action)
    path = f"/admin/orders/{order_id}"
    url = path + "/bank-transfer"
    page = client.get(path).text
    assert "Получен банковский перевод" in page and "Учесть 5 000 ₽" in page
    assert client.post(url, data={"amount_minor": "500000"}).status_code == 403
    token = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    data = {"csrf_token": token, "amount_minor": "500000"}
    assert (
        client.post(url, data=data | {"amount_minor": "-1"}).status_code == 422
    )
    action.assert_not_awaited()
    response = client.post(url, data=data, follow_redirects=False)
    assert response.status_code == 303 and response.headers[
        "location"
    ].endswith("#bank-transfer")
    assert action.await_args.args[:2] == (order_id, 500000)
    assert action.await_args.args[2]
    action.return_value = False
    assert client.post(url, data=data).status_code == 409
    receipt.update(
        recorded_at=datetime.now(timezone.utc), recorded_by="operator"
    )
    page = client.get(path).text
    assert (
        "Оплачено переводом · 5 000 ₽" in page and "Учесть 5 000 ₽" not in page
    )
    monkeypatch.setattr(
        AdminAuth, "authenticate", AsyncMock(return_value=False)
    )
    assert client.post(url, data=data).status_code == 401
    assert action.await_count == 2


def test_bank_transfer_requires_explicit_confirmation(monkeypatch):
    from uuid import uuid4

    oid = uuid4()
    client = _build_admin_client(
        monkeypatch,
        dashboard_payload={},
        creators=[],
        advertisers=[],
        orders=[],
        order_card=dict(
            order_id=str(oid),
            status_label="active",
            bank_transfer=dict(
                manual=True, recorded_at=None, today="2026-12-17"
            ),
        ),
    )
    action = AsyncMock(return_value=True)
    monkeypatch.setattr(AdminDashboardService, "confirm_bank_transfer", action)
    path = f"/admin/orders/{oid}"
    page = client.get(path).text
    assert "Подтверждаю поступление" in page
    token = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    form = dict(
        csrf_token=token,
        amount="1200,70",
        paid_on="2025-01-02",
        document_number="001-b",
    )
    assert client.post(path + "/bank-transfer", data=form).status_code == 422
    action.assert_not_awaited()
    assert (
        client.post(
            path + "/bank-transfer",
            data=form | dict(confirmed="yes"),
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert action.await_args.args[:2] == (oid, 120070)
    assert action.await_args.kwargs["document_number"] == "001-b"
