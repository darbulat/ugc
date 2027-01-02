"""E2E tests for Admin UI with Playwright."""

import json
import os
import re

import pytest

requires_postgres = pytest.mark.skipif(
    not os.environ.get("E2E_BASE_URL"),
    reason="Dashboard/creators need PostgreSQL; run via make e2e-docker",
)


def _login(
    page,
    base_url: str,
    username: str | None = None,
    password: str | None = None,
) -> None:
    """Perform admin login via form.

    Uses E2E_ADMIN_USERNAME / E2E_ADMIN_PASSWORD from env when not passed.
    """
    user = (
        username
        if username is not None
        else os.environ.get("E2E_ADMIN_USERNAME", "test_admin")
    )
    pwd = (
        password
        if password is not None
        else os.environ.get("E2E_ADMIN_PASSWORD", "test_pass")
    )
    page.goto(f"{base_url}/admin/login")
    page.locator('input[name="username"]').fill(user)
    page.locator('input[name="password"]').fill(pwd)
    page.get_by_role("button", name="Login").click()


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_login_redirects_unauthenticated(admin_server: str, page) -> None:
    """GET /admin/dashboard without session redirects to /admin/login."""
    page.goto(f"{admin_server}/admin/dashboard")
    page.wait_for_url(f"{admin_server}/admin/login", timeout=5000)
    assert "login" in page.url.lower()


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_login_success(admin_server: str, page) -> None:
    """POST login with valid credentials redirects to dashboard."""
    _login(page, admin_server)
    page.wait_for_url(
        lambda url: "login" not in url,
        timeout=5000,
    )
    assert "login" not in page.url


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_login_invalid_credentials(admin_server: str, page) -> None:
    """Invalid password keeps user on login page."""
    _login(page, admin_server, password="wrong_password")
    page.wait_for_load_state("networkidle")
    assert "login" in page.url.lower()


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_dashboard_loads(admin_server: str, page) -> None:
    """After login, the authenticated dashboard loads."""
    from playwright.sync_api import expect

    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)
    page.goto(f"{admin_server}/admin/dashboard")
    expect(
        page.get_by_role("heading", name="Дашборд", exact=True)
    ).to_be_visible()


def _seed_dashboard_panel(page, html: str) -> None:
    # The document becomes interactive before its deferred loader runs.
    # Keep real navigation so Chromium knows the page's network address space.
    page.add_init_script(
        f"""document.addEventListener("readystatechange", () => {{
          if (document.readyState !== "interactive") return;
          const panel = document.querySelector("#dashboard-panel");
          if (panel) panel.innerHTML = {json.dumps(html)};
        }});"""
    )


@pytest.mark.e2e
@pytest.mark.timeout(30)
@pytest.mark.parametrize("goals_response", ["early", "unavailable", "late"])
def test_dashboard_opens_while_metrics_load_and_retries(
    admin_server, page, goals_response
):
    """Cold requests start together and a late preview preserves full data."""
    from playwright.sync_api import expect

    _login(page, admin_server)
    requests = []
    goal_requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def full_fragment(request):
        return request.headers.get("x-dashboard-content") == "1"

    def goals_fragment(request):
        return request.headers.get("x-dashboard-content") == "goals"

    def hold_metrics(route):
        if full_fragment(route.request):
            requests.append(route)
        elif goals_fragment(route.request):
            goal_requests.append(route)
        else:
            route.continue_()

    _seed_dashboard_panel(page, "")
    page.route("**/admin/dashboard?period=30d", hold_metrics)
    with (
        page.expect_request(goals_fragment, timeout=2500),
        page.expect_request(full_fragment, timeout=2500),
    ):
        response = page.goto(f"{admin_server}/admin/dashboard?period=30d")
    assert response is not None and response.ok
    expect(
        page.get_by_role("heading", name="Дашборд", exact=True)
    ).to_be_visible()
    expect(page.get_by_role("link", name="Открыть заказы")).to_be_visible()
    expect(page.get_by_role("status")).to_have_text("Загружаем показатели…")
    expect(page.locator("#dashboard-panel")).to_have_attribute(
        "aria-busy", "true"
    )
    goals = page.locator("#dashboard-goals")
    early_html = '<section id="dashboard-goals">Завершили заказ: 36</section>'
    assert len(goal_requests) == 1
    if goals_response == "early":
        goal_requests[0].fulfill(content_type="text/html", body=early_html)
        expect(goals).to_have_text("Завершили заказ: 36")
    else:
        if goals_response == "unavailable":
            goal_requests[0].fulfill(status=503, body="Temporarily unavailable")
        expect(goals).to_have_count(0)
    assert len(requests) == 1
    requests[0].fulfill(status=503, body="Temporarily unavailable")
    retry = page.get_by_role("button", name="Повторить обновление")
    expect(retry).to_be_visible()
    if goals_response == "early":
        expect(goals).to_have_text("Завершили заказ: 36")
    with page.expect_request(full_fragment):
        retry.click()
    expect(page.get_by_role("status")).to_have_text("Загружаем показатели…")
    assert len(requests) == 2
    requests[1].fulfill(
        content_type="text/html",
        body="<div data-dashboard-content><h1>Дашборд</h1>"
        '<section id="dashboard-goals">Завершили заказ: 37</section></div>',
    )
    expect(page.locator("#dashboard-goals")).to_have_text("Завершили заказ: 37")
    if goals_response == "late":
        assert len(goal_requests) == 1
        goal_requests[0].fulfill(
            content_type="text/html",
            body=early_html,
            headers={"Server-Timing": "late-goals;dur=0"},
        )
        page.wait_for_function(
            """performance.getEntriesByType('resource').some(
              entry => entry.serverTiming.some(t => t.name === 'late-goals'))"""
        )
        expect(goals).to_have_text("Завершили заказ: 37")
        expect(page.locator("[data-dashboard-content]")).to_have_count(1)
    expect(page.locator("#dashboard-panel")).to_have_attribute(
        "aria-busy", "false"
    )
    expect(retry).to_be_hidden()
    assert errors == []


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_dashboard_saved_snapshot_remains_visible_during_refresh(
    admin_server, page
):
    """Old figures survive a failed refresh and are replaced after retry."""
    from playwright.sync_api import expect

    _login(page, admin_server)
    requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    old = (
        "<div data-dashboard-content "
        'data-calculated-at="2026-11-16T12:00:00+00:00" '
        'data-counts-at="2026-11-16T12:00:00+00:00">'
        '<details id="dashboard-extra"><summary>Подробности</summary>'
        '<section id="dashboard-goals">Завершили заказ: 37</section>'
        "</details></div>"
    )

    def saved_page(route):
        if route.request.headers.get("x-dashboard-content") == "1":
            requests.append(route)
        else:
            route.continue_()

    _seed_dashboard_panel(page, old)
    page.route("**/admin/dashboard?period=7d", saved_page)
    page.goto(f"{admin_server}/admin/dashboard?period=7d")
    expect(page.locator("#dashboard-goals")).to_have_text("Завершили заказ: 37")
    page.locator("#dashboard-extra summary").click()
    expect(page.get_by_role("status")).to_contain_text("16.11.2026")
    assert len(requests) == 1
    requests[0].fulfill(status=503, body="Unavailable")
    retry = page.get_by_role("button", name="Повторить обновление")
    expect(retry).to_be_visible()
    expect(page.locator("#dashboard-goals")).to_have_text("Завершили заказ: 37")
    expect(page.get_by_role("status")).to_contain_text("Не удалось обновить")
    retry.click()
    expect(page.get_by_role("status")).to_contain_text("Проверяем обновления")
    assert len(requests) == 2
    requests[1].fulfill(
        content_type="text/html",
        body=old.replace("37", "38").replace("16T12", "17T12"),
    )
    expect(page.locator("#dashboard-goals")).to_have_text("Завершили заказ: 38")
    expect(page.locator("#dashboard-goals")).to_be_visible()
    expect(page.get_by_role("status")).to_contain_text("17.11.2026")
    expect(retry).to_be_hidden()
    assert errors == []


@pytest.mark.e2e
@pytest.mark.timeout(30)
@requires_postgres
def test_custom_dashboard_with_kpi(admin_server: str, page) -> None:
    """Custom dashboard loads with KPI cards (needs PostgreSQL)."""
    from playwright.sync_api import expect

    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)
    response = page.goto(f"{admin_server}/admin/dashboard?period=all")
    assert response is not None and response.ok
    assert page.get_by_role("heading", name="Дашборд", exact=True).is_visible()
    extra = page.locator("#dashboard-extra")
    expect(extra).to_be_visible()
    expect(page.locator("#dashboard-goals")).to_be_hidden()
    extra.locator(":scope > summary").click()
    expect(page.locator("#dashboard-goals")).to_be_visible()
    expect(
        page.get_by_text("Последние 7 дней к предыдущим 7 дням")
    ).to_be_visible()
    assert page.get_by_role(
        "heading", name="Запуски админом без оплаты"
    ).is_visible()
    cohorts = page.get_by_role("region", name="Активация и повторные заказы")
    expect(cohorts.get_by_text("За всё время", exact=True)).to_be_visible()
    assert cohorts.get_by_text("Первый заказ за 30 дней").is_visible()
    assert cohorts.get_by_text("Первая оплата за 30 дней").is_visible()
    assert cohorts.get_by_text("Создали второй заказ").is_visible()
    assert cohorts.get_by_text("Оплатили второй заказ").is_visible()
    assert cohorts.get_by_text("Оплатили второй за 90 дней").is_visible()

    week = page.get_by_role("navigation", name="Период аналитики").get_by_role(
        "link", name="7 дней"
    )
    week.click()
    expect(week).to_have_attribute("aria-current", "page")
    extra.locator(":scope > summary").click()
    expect(cohorts.get_by_text("За всё время", exact=True)).to_be_visible()
    expect(cohorts.get_by_text("Первый заказ за 30 дней")).to_be_visible()

    cohorts.get_by_role("link").filter(has_text="плативших").click()
    assert page.get_by_role("heading", name="Повторные заявки").is_visible()
    group = page.get_by_role("navigation", name="Группы заказов")
    assert (
        group.get_by_role("link", name="Повторные", exact=True).get_attribute(
            "aria-current"
        )
        == "page"
    )


@pytest.mark.e2e
@pytest.mark.timeout(30)
@requires_postgres
def test_dashboard_attention_layout(admin_server: str, page) -> None:
    from playwright.sync_api import expect

    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)
    page.set_viewport_size({"width": 1440, "height": 900})
    response = page.goto(f"{admin_server}/admin/dashboard?period=7d")
    assert response is not None and response.ok
    expect(page.locator("#dashboard-panel")).to_have_attribute(
        "aria-busy", "false"
    )

    attention = page.get_by_role("region", name="Требует внимания")
    cards = attention.locator(".attention-queues > .attention-queue")
    expect(cards).to_have_count(8)
    coordinates = (
        "cards => cards.map(card => [card.offsetLeft, card.offsetTop])"
    )
    desktop = cards.evaluate_all(coordinates)
    assert len(desktop) == 8
    for left, right in zip(desktop[::2], desktop[1::2], strict=True):
        assert left[1] == right[1]
        assert left[0] < right[0]

    for index in (0, 1):
        card = cards.nth(index)
        assert card.get_attribute("open") is None
        card.locator("summary").click()
        assert card.get_attribute("open") is not None
    page.reload()
    expect(page.locator("#dashboard-panel")).to_have_attribute(
        "aria-busy", "false"
    )
    for index in (0, 1):
        assert cards.nth(index).get_attribute("open") is None

    page.set_viewport_size({"width": 375, "height": 812})
    mobile = cards.evaluate_all(coordinates)
    assert len({x for x, _ in desktop}) == 4
    assert len({x for x, _ in mobile}) == 2
    assert len({y for _, y in mobile}) == 4

    attention.get_by_role("link", name="Позиции на проверку").click()
    assert page.get_by_role("heading", name="Позиции на проверку").is_visible()
    assert page.url.endswith("?include_unpicked=false")


@pytest.mark.e2e
@pytest.mark.timeout(30)
@requires_postgres
def test_dashboard_chart_range_and_values(admin_server: str, page) -> None:
    """Show all 30 calendar days and let the operator zoom in and reset."""
    from playwright.sync_api import expect

    # The daily table also works if the chart CDN is unavailable.
    page.route(
        "https://cdn.jsdelivr.net/npm/chart.js@*/**",
        lambda route: route.abort(),
    )
    _login(page, admin_server)
    response = page.goto(f"{admin_server}/admin/dashboard?period=30d")
    assert response is not None and response.ok
    page.get_by_role("button", name="Заказы", exact=True).click()
    page.locator('[data-chart="orders"] .chart-expand').click()
    detail = page.get_by_role("dialog")
    expect(detail).to_be_visible()
    rows = detail.locator("tbody tr")
    expect(rows).to_have_count(30)
    detail.get_by_role("button", name="Последние 7 дней").click()
    expect(rows).to_have_count(7)
    detail.get_by_role("button", name="Весь период").click()
    expect(rows).to_have_count(30)
    page.keyboard.press("Escape")
    expect(detail).not_to_be_visible()
    payouts = page.locator("#payout-requests")
    expect(
        page.locator("summary").filter(has_text="Заявки на вывод")
    ).to_have_count(1)
    if payouts.get_attribute("open") is None:
        payouts.locator("summary").click()
    expect(payouts).to_have_attribute("open", "")
    expect(
        payouts.get_by_role("link", name="Реферальные выплаты")
    ).to_be_visible()


@pytest.mark.e2e
@pytest.mark.timeout(30)
@requires_postgres
def test_navigation_creators(admin_server: str, page) -> None:
    """Creators page loads (requires PostgreSQL, blogger_profiles)."""
    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)
    page.goto(f"{admin_server}/admin/users/creators")
    page.wait_for_load_state("networkidle")
    assert "creators" in page.url or "Креаторы" in page.content()


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_navigation_advertisers_orders(admin_server: str, page) -> None:
    """Navigate between advertisers and orders sections."""
    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)

    page.goto(f"{admin_server}/admin/users/advertisers")
    page.wait_for_load_state("networkidle")
    assert "advertisers" in page.url

    page.goto(f"{admin_server}/admin/orders")
    page.wait_for_load_state("networkidle")
    assert "orders" in page.url


@pytest.mark.e2e
@pytest.mark.timeout(30)
def test_sqladmin_list_views(admin_server: str, page) -> None:
    """Access SQLAdmin list views after login."""
    _login(page, admin_server)
    page.wait_for_url(lambda url: "login" not in url, timeout=5000)

    response = page.goto(f"{admin_server}/admin/user-model/list")
    assert response is not None
    assert response.status in (200, 304)


@pytest.mark.e2e
@pytest.mark.timeout(90)
def test_order_worklist_search_hide_and_restore(
    admin_server: str, page, test_database
):
    """Check the layout, saved edits, and confirmed actions on isolated data."""
    from datetime import datetime, timedelta, timezone
    from urllib.parse import parse_qs, urlsplit
    from uuid import uuid4

    from playwright.sync_api import expect
    from sqlalchemy import create_engine, insert
    from sqlalchemy.orm import Session

    from ugc_bot.domain.enums import (
        MessengerType,
        OrderStatus,
        RejectionReason,
        UserStatus,
    )
    from ugc_bot.infrastructure.db.dispatch_control import CLAIMS, CONTROLS
    from ugc_bot.infrastructure.db.messenger_attribution import OFFER_CHANNELS
    from ugc_bot.infrastructure.db.models import (
        AdvertiserProfileModel,
        ManagerOrderModel,
        OfferDispatchModel,
        OrderModel,
        UserModel,
    )
    from ugc_bot.infrastructure.db.social_models import SocialAccountModel

    if not test_database:
        pytest.skip("Requires the isolated local browser test database")

    engine = create_engine(test_database)
    now = datetime.now(timezone.utc)
    user_id, order_id, managed_id, creator_id, manager_id = (
        uuid4() for _ in range(5)
    )
    counteroffer_id, failed_id, pending_id = (uuid4() for _ in range(3))
    brand = f"Workbench-{order_id.hex[:8]}"
    managed_title = f"Отклик и работа менеджера {managed_id.hex[:8]}"
    handle = "browser_manager_" + manager_id.hex[:9]
    customer_name = f"Анна Петрова {order_id.hex[:8]}"
    geography = "Новосибирская область, Свердловская область, " * 20
    with Session(engine) as session, session.begin():
        # SQLite fixture omits PostGIS models. Preview uses an empty directory.
        session.connection().exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS blogger_profiles ("
            "user_id CHAR(32) PRIMARY KEY, confirmed BOOLEAN NOT NULL, "
            "instagram_user_id VARCHAR)"
        )
        session.add(
            UserModel(
                user_id=user_id,
                username=customer_name,
                messenger_type=MessengerType.TELEGRAM,
                status=UserStatus.ACTIVE,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            AdvertiserProfileModel(
                user_id=user_id,
                contact="test-contact",
                brand=brand,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            OrderModel(
                order_id=order_id,
                advertiser_id=user_id,
                status=OrderStatus.NEW,
                offer_text="Браузерный тест черновика",
                product_link="https://example.com",
                geography=geography,
                price=1850,
                bloggers_needed=5,
                created_at=now - timedelta(days=8),
                updated_at=now - timedelta(days=8),
            )
        )
        session.add_all(
            UserModel(
                user_id=uid,
                username=name,
                telegram=telegram,
                messenger_type=MessengerType.TELEGRAM,
                status=UserStatus.ACTIVE
                if uid == manager_id
                else UserStatus.BOT_BLOCKED,
                created_at=now,
                updated_at=now,
            )
            for uid, name, telegram in (
                (creator_id, "Тестовый креатор", "browser_creator"),
                (manager_id, "Тестовый менеджер", handle),
                (counteroffer_id, "Автор со встречной ценой", None),
                (failed_id, "Недоступный автор", None),
                (pending_id, "Автор из очереди", None),
            )
        )
        session.add(
            OrderModel(
                order_id=managed_id,
                advertiser_id=user_id,
                status=OrderStatus.ACTIVE,
                offer_text=managed_title,
                product_link="https://example.test/product",
                brief_link="https://example.test/brief",
                price=1850,
                bloggers_needed=5,
                created_at=now - timedelta(days=7),
                updated_at=now - timedelta(days=7),
            )
        )
        session.add(
            ManagerOrderModel(
                user_id=manager_id,
                order_id=managed_id,
                created_at=now,
            )
        )
        session.add(
            OfferDispatchModel(
                order_id=managed_id,
                blogger_id=creator_id,
                accepted=True,
                in_offer=True,
                created_at=now,
                ugc_video_url="https://example.test/ugc",
            )
        )
        session.add(
            OfferDispatchModel(
                order_id=managed_id,
                blogger_id=counteroffer_id,
                accepted=False,
                in_offer=False,
                created_at=now,
                rejection_reason=RejectionReason.LOW_PRICE,
                desired_price=5000,
            )
        )
        session.flush()
        session.execute(
            insert(OFFER_CHANNELS).values(
                order_id=managed_id,
                blogger_id=counteroffer_id,
                telegram_sent_at=now,
                max_sent_at=now,
            )
        )
        session.execute(
            insert(CONTROLS).values(
                order_id=managed_id, run=1, paused=False, audience_ready=True
            )
        )
        session.execute(
            insert(CLAIMS),
            [
                {
                    "order_id": managed_id,
                    "blogger_id": uid,
                    "run": 0 if uid == pending_id else 1,
                    "rejected": uid == failed_id,
                }
                for uid in (creator_id, counteroffer_id, failed_id, pending_id)
            ],
        )
        session.add(
            SocialAccountModel(
                account_id=uuid4(),
                user_id=creator_id,
                platform="instagram",
                url="https://www.instagram.com/browser_creator/",
                handle="browser_creator",
                work_format="ugc_only",
                created_at=now,
                updated_at=now,
            )
        )
    engine.dispose()

    # This job has no external server or assets. The admin's assets are local.
    activity_url = f"{admin_server}/admin/orders/{managed_id}/offer-activity"
    assert page.request.get(activity_url).status == 401
    page.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(f"{admin_server}/")
            else route.abort()
        ),
    )
    _login(page, admin_server)
    legacy = page.request.get(
        f"{admin_server}/admin/orders/{order_id}/offer-activity"
    )
    assert legacy.ok and "Не доставлено" in legacy.text()
    assert "<strong>—</strong>" in legacy.text()
    assert legacy.headers["cache-control"] == "private, no-store"
    page.goto(f"{admin_server}/admin/order-model/list")
    group_nav = page.get_by_role("navigation", name="Группы заказов")
    menu = group_nav.locator(".order-worklist-more")
    summary = menu.locator("summary")
    expect(group_nav.locator(":scope > :last-child")).to_have_text("Все")
    expect(menu.get_by_role("link", name="Скрытые")).to_be_hidden()
    summary.click()
    expect(menu.get_by_role("link", name="Скрытые")).to_be_visible()
    summary.press("Escape")
    expect(menu.get_by_role("link", name="Скрытые")).to_be_hidden()

    def open_group(label):
        summary.click()
        menu.get_by_role("link", name=label, exact=True).click()

    partial_brand = brand.removeprefix("Work")
    page.get_by_label("Поиск", exact=True).fill(f"Петрова {partial_brand}")
    page.locator(".order-worklist").get_by_role("button", name="Найти").click()
    expect(page.get_by_role("row").filter(has_text=brand)).to_have_count(2)
    page.get_by_label("Поиск", exact=True).fill(brand)
    page.locator(".order-worklist").get_by_role("button", name="Найти").click()
    expect(page.get_by_role("row").filter(has_text=brand)).to_have_count(2)
    page.get_by_role("link", name="По компаниям", exact=True).click()
    company = page.get_by_role("link", name=f"{brand} Заказов: 2")
    expect(company).to_have_attribute("aria-expanded", "false")
    expect(page.get_by_role("row").filter(has_text=brand)).to_have_count(0)
    company.click()
    expect(company).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_role("row").filter(has_text=brand)).to_have_count(2)
    expect(page.get_by_label("Поиск", exact=True)).to_have_value(brand)
    expanded_list = page.url
    page.get_by_role("row").filter(has_text=managed_title).get_by_role(
        "link", name="Открыть", exact=True
    ).click()
    page.get_by_role("link", name="Назад к списку").click()
    assert page.url.split("#", 1)[0] == expanded_list.split("#", 1)[0]
    expect(company).to_have_attribute("aria-expanded", "true")
    company.click()
    expect(company).to_have_attribute("aria-expanded", "false")
    page.get_by_role("link", name="Списком", exact=True).click()
    expect(page.get_by_label("Поиск", exact=True)).to_have_value(brand)
    matching_rows = page.get_by_role("row").filter(has_text=brand)
    expect(matching_rows).to_have_count(2)
    quick = page.get_by_role("navigation", name="Быстрые фильтры")
    no_manager = quick.get_by_role("link", name="Без менеджера")
    inactive = quick.get_by_role("link", name="Давно без активности")
    no_manager.click()
    page.get_by_role("link", name="По компаниям", exact=True).click()
    filtered_company = page.get_by_role("link", name=f"{brand} Заказов: 1")
    filtered_company.click()
    expect(matching_rows).to_have_count(1)
    expect(matching_rows).to_contain_text("Браузерный тест черновика")
    page.get_by_role("link", name="Списком", exact=True).click()
    expect(matching_rows).to_have_count(1)
    expect(matching_rows).to_contain_text("Браузерный тест черновика")
    inactive.click()
    expect(matching_rows).to_have_count(1)
    expect(no_manager).to_contain_text("снять фильтр")
    expect(inactive).to_contain_text("снять фильтр")
    expect(page.get_by_label("Поиск", exact=True)).to_have_value(brand)
    page.get_by_label("Статус").select_option("active")
    page.locator(".order-worklist").get_by_role("button", name="Найти").click()
    expect(matching_rows).to_have_count(0)
    expect(no_manager).to_contain_text("снять фильтр")
    expect(inactive).to_contain_text("снять фильтр")
    page.get_by_role("link", name="Сбросить", exact=True).click()
    assert not {"inactive", "no_manager"} & set(
        parse_qs(urlsplit(page.url).query)
    )
    expect(matching_rows).to_have_count(2)
    page.get_by_label("Поиск", exact=True).fill("черновика")
    page.locator(".order-worklist").get_by_role("button", name="Найти").click()
    row = page.get_by_role("row").filter(has_text="Браузерный тест черновика")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("1 850,00 RUB")
    filtered_list = page.url
    row.get_by_role("link", name="Открыть", exact=True).click()
    expect(
        page.get_by_role("heading", name="Браузерный тест черновика")
    ).to_be_visible()
    page.get_by_role("link", name="Назад к списку").click()
    assert page.url == filtered_list
    expect(page.get_by_label("Поиск", exact=True)).to_have_value("черновика")
    for width in (1440, 820):
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_function(
            """() => {
              const cell = document.querySelector(
                ".order-worklist-table tbody tr td .order-clamp"
              );
              return cell && getComputedStyle(cell).webkitLineClamp === "2" &&
                cell.scrollHeight > cell.clientHeight &&
                document.documentElement.scrollWidth <= window.innerWidth;
            }"""
        )
    hide = row.get_by_role("button", name="Убрать из списка")
    page.once("dialog", lambda dialog: dialog.dismiss())
    hide.click()
    expect(row).to_be_visible()
    messages = []

    def confirm(dialog):
        messages.append(dialog.message)
        dialog.accept()

    page.once("dialog", confirm)
    hide.click()
    expect(page.get_by_role("status")).to_have_text("Заказ убран из списка.")
    assert messages and order_id.hex[:8] in messages[0]
    expect(page.get_by_label("Поиск", exact=True)).to_have_value("черновика")
    expect(page.get_by_text("Заказы не найдены")).to_be_visible()

    open_group("Скрытые")
    expect(page.get_by_label("Поиск", exact=True)).to_have_value("черновика")
    restore = row.get_by_role("button", name="Вернуть в список")
    page.once("dialog", lambda dialog: dialog.dismiss())
    restore.click()
    expect(row).to_be_visible()
    page.once("dialog", confirm)
    restore.click()
    expect(page.get_by_role("status")).to_have_text("Заказ возвращён в список.")
    assert len(messages) == 2 and order_id.hex[:8] in messages[1]
    expect(row).to_have_count(0)
    page.get_by_role("link", name="В работе").click()
    expect(row).to_be_visible()

    audience_requests = []
    audience_path = f"**/admin/api/orders/{order_id}/audience*"
    page.route(audience_path, lambda route: audience_requests.append(route))
    with page.expect_request(audience_path):
        row.get_by_role("link", name="Редактировать", exact=True).click()
    expect(page.get_by_role("heading", name="Бриф заказа")).to_be_visible()
    expect(page.locator("#order-audience-saved-caption")).to_have_text(
        "Считаем выборку…"
    )
    assert len(audience_requests) == 1
    audience_requests[0].fulfill(json={"count": 42})
    expect(page.locator("#order-audience-saved-count")).to_have_text("42")
    page.unroute(audience_path)
    expect(page.get_by_role("heading", name="Подбор креаторов")).to_be_visible()
    expect(page.get_by_role("link", name=brand)).to_be_visible()
    expect(page.get_by_role("link", name="Нет ссылки на ТЗ")).to_be_visible()
    expect(page.get_by_role("link", name="Нет фото")).to_be_visible()
    copy_prompt = page.get_by_role("button", name="Скопировать промпт")
    page.context.grant_permissions(
        ["clipboard-read", "clipboard-write"], origin=admin_server
    )
    copy_prompt.click()
    expect(page.get_by_text("Промпт скопирован.")).to_be_visible()
    assert "Браузерный тест черновика" in page.evaluate(
        "navigator.clipboard.readText()"
    )
    page.get_by_text("Посмотреть текст промпта", exact=True).click()
    prompt = page.get_by_label("Промпт для обложки в Telegram")
    expect(prompt).to_have_value(re.compile("Браузерный тест черновика"))
    page.get_by_text("Идентификатор фото в Telegram", exact=True).click()
    page.locator("#product_photo_file_id").fill("local-test-photo")
    expect(page.get_by_role("link", name="Нет фото")).to_be_hidden()
    expect(copy_prompt).to_be_visible()
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.get_by_role("button", name="Запустить рассылку").click()
    expect(page.get_by_label("Статус", exact=True)).to_have_value("new")
    geo = page.get_by_label("География", exact=True)
    geo.fill("любом")
    expect(page.locator("#order-audience-hint")).to_contain_text(
        "Укажите город"
    )
    geo.fill("")
    preview_count = page.locator("#order-audience-count")
    expect(preview_count).to_have_text("0")
    expect(preview_count).to_have_class(
        re.compile("order-editor__audience-value--short")
    )
    with Session(engine) as session:
        assert session.get(OrderModel, order_id).geography == geography
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 800})
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        layout = page.locator(".order-editor").evaluate(
            """editor => {
              const [top, nav, brief] = ['.order-editor__top',
                '.order-editor__bar', '#order-edit-brief'].map(
                part => editor.querySelector(part).getBoundingClientRect()
              );
              return { topBottom: top.bottom, navTop: nav.top,
                navBottom: nav.bottom, briefTop: brief.top,
                topWidth: top.width, briefWidth: brief.width,
                documentWidth: document.documentElement.scrollWidth };
            }"""
        )
        assert layout["topBottom"] <= layout["navTop"], layout
        assert layout["navBottom"] <= layout["briefTop"], layout
        assert abs(layout["topWidth"] - layout["briefWidth"]) <= 1, layout
        assert layout["documentWidth"] <= width, layout
    page.set_viewport_size({"width": 1440, "height": 800})
    expect(
        page.get_by_role("region", name="Действия с заказом").get_by_role(
            "link", name="Создать копию заказа"
        )
    ).to_have_accessible_description(
        "Копия откроется как новый заказ с сохранёнными данными этой карточки."
    )
    barter = page.get_by_label("Описание бартера", exact=True)
    barter.fill("я" * 4001)
    expect(page.locator("#barter_description-count")).to_contain_text(
        "4001 / 4000"
    )
    assert barter.evaluate("(field) => !field.validity.valid")
    barter.fill("Билеты")
    page.get_by_label("География", exact=True).fill("Казань")
    expect(page.locator("#order-audience-preview")).to_be_visible()
    page.get_by_role("button", name="Сохранить и остаться", exact=True).click()
    expect(page.get_by_label("География", exact=True)).to_have_value("Казань")
    expect(page.locator("#order-audience-preview")).to_be_hidden()
    expect(page.get_by_label("Статус", exact=True)).to_have_value("new")
    expect(copy_prompt).to_be_visible()
    expect(page.get_by_role("link", name="Нет фото")).to_be_hidden()
    page.get_by_role("button", name="Сохранить и выйти", exact=True).click()
    marker = row.get_by_role("button", name="Служебный заказ", exact=True)
    page.once("dialog", confirm)
    marker.click()
    expect(row).to_have_count(0)
    open_group("Служебные")
    expect(row).to_be_visible()
    row.get_by_role("link", name="Открыть", exact=True).click()
    delete = page.get_by_role("button", name="Удалить заказ", exact=True)
    page.once("dialog", lambda dialog: dialog.dismiss())
    delete.click()
    expect(delete).to_be_visible()
    page.once("dialog", confirm)
    delete.click()
    expect(page.get_by_role("status")).to_have_text("Служебный заказ удалён.")
    expect(row).to_have_count(0)

    page.goto(f"{admin_server}/admin/order-model/list?search={managed_id}")
    managed_row = page.get_by_role("row").filter(has_text=managed_title)
    expect(managed_row).to_contain_text("Тестовый менеджер")
    expect(managed_row).to_contain_text("Подобрано по плану 1 из 5")
    expect(managed_row).to_contain_text("Осталось 4")
    expect(managed_row).to_contain_text("Мало подобрано")
    expect(managed_row).to_contain_text("Активность")
    managed_row.get_by_role("link", name="Открыть", exact=True).click()
    expect(page.get_by_role("link", name="Тестовый креатор")).to_be_visible()
    expect(
        page.get_by_role("link", name="Instagram @browser_creator")
    ).to_have_attribute("href", "https://www.instagram.com/browser_creator")
    expect(
        page.get_by_role("link", name="Telegram @browser_creator")
    ).to_have_attribute("href", "https://t.me/browser_creator")
    expect(page.get_by_role("link", name="Открыть ТЗ")).to_have_attribute(
        "href", "https://example.test/brief"
    )
    expect(page.get_by_role("link", name="Открыть видео")).to_have_attribute(
        "href", "https://example.test/ugc"
    )
    activity = page.get_by_role("region", name="Креаторы, отклики и резерв")

    def offer_counter(label):
        return (
            activity.locator("article")
            .filter(has=page.get_by_role("heading", name=label, exact=True))
            .locator("strong")
        )

    for label, count in (
        ("Отправлено", "2 из 4"),
        ("Не доставлено", "1"),
        ("Согласились", "1"),
        ("Отказ / новая цена", "1"),
        ("Начали отклик", "0"),
        ("Подтвердили отклик", "0"),
        ("Было действие", "2"),
        ("Действий не зафиксировано", "0"),
        ("Нажали «Бриф» / «Полное ТЗ»", "0 / 0"),
        ("Открыли пропуск", "0"),
    ):
        expect(offer_counter(label)).to_have_text(count)
    expect(activity).to_contain_text("Авторов без результата отправки — 1")
    counteroffer = activity.get_by_role("row").filter(
        has_text="Автор со встречной ценой"
    )
    expect(counteroffer).to_contain_text("Низкая цена")
    expect(counteroffer).to_contain_text("5 000 ₽")
    activity.get_by_label("Найти креатора").fill("несуществующий автор")
    expect(counteroffer).to_be_hidden()
    with Session(engine) as session, session.begin():
        session.add(
            OfferDispatchModel(
                order_id=managed_id,
                blogger_id=pending_id,
                accepted=False,
                in_offer=False,
                created_at=now,
                rejection_reason=RejectionReason.WRONG_FORMAT,
            )
        )
    engine.dispose()
    expect(offer_counter("Отправлено")).to_have_text("3 из 4", timeout=25_000)
    expect(offer_counter("Отказ / новая цена")).to_have_text("2")
    expect(offer_counter("Было действие")).to_have_text("3")
    expect(activity).to_contain_text("Рассылка завершена")
    expect(counteroffer).to_be_hidden()
    activity.get_by_label("Найти креатора").fill("")
    activity.get_by_role("button", name="Отказы 1", exact=True).click()
    expect(
        activity.get_by_role("row").filter(has_text="Автор из очереди")
    ).to_contain_text("Не подходит формат")
    page.set_viewport_size({"width": 390, "height": 800})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    page.set_viewport_size({"width": 1440, "height": 800})
    page.get_by_role("link", name="Назад к списку").click()
    page.once("dialog", confirm)
    managed_row.get_by_role(
        "button", name="Служебный заказ", exact=True
    ).click()
    open_group("Служебные")
    expect(managed_row).to_contain_text(
        "Нельзя удалить: есть рассылка или отклики"
    )
    expect(
        managed_row.get_by_role("button", name="Удалить заказ", exact=True)
    ).to_have_count(0)
    archive = managed_row.get_by_role(
        "button", name="Удалить из списка", exact=True
    )
    page.once("dialog", lambda dialog: dialog.dismiss())
    archive.click()
    expect(managed_row).to_be_visible()
    page.once("dialog", confirm)
    archive.click()
    expect(page.get_by_role("status")).to_contain_text(
        "Заказ удалён из списка."
    )
    expect(managed_row).to_have_count(0)
    open_group("Удалённые")
    expect(managed_row).to_contain_text("Активный")
    page.once("dialog", confirm)
    managed_row.get_by_role("button", name="Вернуть заказ в список").click()
    expect(page.get_by_role("status")).to_have_text(
        "Заказ возвращён из удалённых."
    )
    expect(managed_row).to_have_count(0)
    open_group("Служебные")
    expect(managed_row).to_be_visible()

    # A separate unmanaged order keeps the existing deletion scenario intact.
    assign_id = uuid4()
    assign_title = f"Назначение менеджера {assign_id.hex[:8]}"
    engine = create_engine(test_database)
    try:
        with Session(engine) as session, session.begin():
            session.add(
                OrderModel(
                    order_id=assign_id,
                    advertiser_id=user_id,
                    status=OrderStatus.NEW,
                    offer_text=assign_title,
                    product_link="https://example.test",
                    price=100,
                    bloggers_needed=1,
                    created_at=now,
                    updated_at=now,
                )
            )
    finally:
        engine.dispose()

    page.goto(
        f"{admin_server}/admin/order-model/list?no_manager=1&search={assign_id}"
    )
    assign_row = page.get_by_role("row").filter(has_text=assign_title)
    expect(
        assign_row.get_by_text("Назначить менеджера", exact=True)
    ).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 800})
    assign_row.get_by_text("Назначить менеджера", exact=True).click()
    field = assign_row.get_by_label("Telegram-ник менеджера")
    expect(field).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    expect(
        page.locator(f'#worklist-managers option[value="@{handle}"]')
    ).to_have_count(1)
    field.fill("@" + handle.upper())
    assign_row.get_by_role("button", name="Назначить", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text(
        f"Менеджер @{handle} назначен."
    )
    expect(assign_row).to_have_count(0)
    expect(page.get_by_label("Поиск", exact=True)).to_have_value(str(assign_id))
    page.get_by_role("link", name="Без менеджера").click()
    expect(
        assign_row.get_by_role("link", name="Тестовый менеджер")
    ).to_be_visible()

    replacement = "browser_new_" + assign_id.hex[:8]
    engine = create_engine(test_database)
    try:
        with Session(engine) as session, session.begin():
            session.add(
                UserModel(
                    user_id=uuid4(),
                    username="Новый тестовый менеджер",
                    telegram=replacement,
                    messenger_type=MessengerType.TELEGRAM,
                    status=UserStatus.ACTIVE,
                    created_at=now,
                    updated_at=now,
                )
            )
    finally:
        engine.dispose()

    css = page.locator('link[href*="order-worklist.css"]')
    expect(css).to_have_count(1)
    page.wait_for_function(
        "Array.from(document.styleSheets).some(sheet => "
        "sheet.href?.includes('order-worklist.css'))"
    )
    assign_row.get_by_text("Сменить менеджера", exact=True).click()
    field.fill("@" + replacement)
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    )
    replace = assign_row.get_by_role("button", name="Заменить", exact=True)
    page.once("dialog", lambda dialog: dialog.dismiss())
    replace.click()
    expect(
        assign_row.get_by_role("link", name="Тестовый менеджер", exact=True)
    ).to_be_visible()
    prompts = []

    def confirm_replacement(dialog):
        prompts.append(dialog.message)
        dialog.accept()

    page.once("dialog", confirm_replacement)
    field.press("Enter")
    expect(page.get_by_role("status")).to_contain_text(
        f"Менеджер заменён на @{replacement}."
    )
    assert prompts == [
        f"Заменить менеджера «Тестовый менеджер» на @{replacement}?"
    ]
    expect(
        assign_row.get_by_role(
            "link", name="Новый тестовый менеджер", exact=True
        )
    ).to_be_visible()
    expect(page.get_by_label("Поиск", exact=True)).to_have_value(str(assign_id))


@pytest.mark.e2e
@pytest.mark.timeout(60)
def test_order_editor_can_save_brief_with_locked_terms(
    admin_server, page, test_database
):
    from datetime import datetime, timezone
    from uuid import uuid4

    from playwright.sync_api import expect
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from ugc_bot.domain.enums import (
        MessengerType,
        OrderStatus,
        OrderType,
        UserStatus,
    )
    from ugc_bot.infrastructure.db.models import OrderModel, UserModel

    if not test_database:
        pytest.skip("Requires the isolated local browser test database")
    engine = create_engine(test_database)
    now = datetime.now(timezone.utc)
    user_id, order_id = uuid4(), uuid4()
    try:
        with Session(engine) as session, session.begin():
            session.add(
                UserModel(
                    user_id=user_id,
                    username="synthetic_order_editor",
                    messenger_type=MessengerType.TELEGRAM,
                    status=UserStatus.ACTIVE,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                OrderModel(
                    order_id=order_id,
                    advertiser_id=user_id,
                    status=OrderStatus.ACTIVE,
                    order_type=OrderType.UGC_PLUS_PLACEMENT,
                    offer_text="Тестовый бриф " * 30,
                    creator_offer_card={
                        "title": "Съёмка",
                        "task": "Снять видео",
                        "deadline": "7 дней",
                        "usage": "Публикация",
                    },
                    product_photo_file_id="saved_photo",
                    product_link="https://example.com",
                    price=1200,
                    bloggers_needed=4,
                    financial_version="v1",
                    created_at=now,
                    updated_at=now,
                )
            )

        _login(page, admin_server)
        edit = f"{admin_server}/admin/order-model/edit/{order_id}"
        page.route(
            f"**/admin/order-images/{order_id}",
            lambda route: route.fulfill(status=404),
        )
        page.goto(edit)
        expect(page.locator(".chars-count-label")).to_have_count(0)
        expect(page.locator("#offer_text-count")).to_contain_text("/ 4000")
        expect(page.get_by_label("Пол креатора", exact=True)).to_be_visible()
        expect(page.get_by_label("Возраст креатора от, лет")).to_be_visible()
        expect(page.get_by_label("Возраст креатора до, лет")).to_be_visible()
        expect(
            page.get_by_label("Где и как используют контент")
        ).to_be_visible()
        for width in (390, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.locator(".order-editor h1").evaluate(
                "el => el.offsetHeight <= 2 * "
                "parseFloat(getComputedStyle(el).lineHeight) + 1"
            )
        page.get_by_role("link", name="Что увидит креатор").click()
        expect(page.locator("#creator-offer-card-title")).to_be_in_viewport()
        page.context.grant_permissions(
            ["clipboard-read", "clipboard-write"], origin=admin_server
        )
        page.get_by_role("button", name="Скопировать команду").click()
        expect(page.get_by_text("Команда скопирована.")).to_be_visible()
        assert page.evaluate("navigator.clipboard.readText()") == (
            f"/preview_offer {order_id}"
        )
        page.locator("#order-edit-files").scroll_into_view_if_needed()
        expect(page.locator("#order-photo-unavailable")).to_be_visible()
        for name in ("order_type", "price", "bloggers_needed"):
            expect(page.locator(f"#{name}")).to_be_disabled()
        expect(page.locator("#order_type")).to_have_value(
            OrderType.UGC_PLUS_PLACEMENT.value
        )
        expect(page.locator("#order-locked-terms")).to_be_visible()
        page.locator("#offer_text").fill("Обновлённый тестовый бриф")
        with page.expect_response(
            lambda response: (
                response.url.startswith(edit)
                and response.request.method == "POST"
            )
        ) as submitted:
            page.get_by_role("button", name="Сохранить изменения").click()
        assert submitted.value.status == 302
        page.goto(edit)
        expect(page.locator("#offer_text")).to_have_value(
            "Обновлённый тестовый бриф"
        )
        with Session(engine) as session:
            saved = session.get(OrderModel, order_id)
            assert saved.product_photo_file_id == "saved_photo"
            assert saved.creator_offer_card["title"] == "Съёмка"
            assert saved.status == OrderStatus.ACTIVE
    finally:
        engine.dispose()


@pytest.mark.e2e
@pytest.mark.timeout(60)
def test_manual_order_closure_requires_and_displays_reason(
    admin_server: str, page, test_database
):
    from datetime import datetime, timezone
    from uuid import uuid4

    from playwright.sync_api import expect
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from ugc_bot.domain.enums import MessengerType, OrderStatus, UserStatus
    from ugc_bot.infrastructure.db.models import OrderModel, UserModel

    if not test_database:
        pytest.skip("Requires the isolated local browser test database")

    engine = create_engine(test_database)
    now = datetime.now(timezone.utc)
    user_id, quick_id, editor_id = (uuid4() for _ in range(3))
    try:
        with Session(engine) as session, session.begin():
            session.add(
                UserModel(
                    user_id=user_id,
                    username="Тестовый заказчик",
                    messenger_type=MessengerType.TELEGRAM,
                    status=UserStatus.ACTIVE,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add_all(
                OrderModel(
                    order_id=order_id,
                    advertiser_id=user_id,
                    status=OrderStatus.ACTIVE,
                    offer_text=title,
                    product_link="https://example.test",
                    price=100,
                    bloggers_needed=1,
                    created_at=now,
                    updated_at=now,
                )
                for order_id, title in (
                    (quick_id, "Проверка закрытия из списка"),
                    (editor_id, "Проверка закрытия из редактора"),
                )
            )
    finally:
        engine.dispose()

    _login(page, admin_server)
    listing = f"{admin_server}/admin/order-model/list"
    page.goto(f"{admin_server}/admin/orders/{quick_id}")
    page.locator("#order-closure").get_by_role(
        "button", name="Закрыть", exact=True
    ).click()
    card_dialog = page.get_by_role("dialog", name="Закрыть заказ")
    expect(card_dialog.get_by_label("Причина закрытия")).to_be_focused()
    card_dialog.get_by_role("button", name="Отмена").click()
    expect(card_dialog).to_be_hidden()
    page.goto(f"{listing}?search={quick_id}")
    row = page.get_by_role("row").filter(has_text="Проверка закрытия из списка")
    close = row.get_by_role("button", name="Закрыть", exact=True)
    close.click()
    dialog = page.get_by_role("dialog", name="Закрыть заказ")
    reason = dialog.get_by_label("Причина закрытия")
    expect(reason).to_be_focused()
    dialog.get_by_role("button", name="Закрыть заказ").click()
    assert reason.evaluate("(field) => field.validity.valueMissing")
    dialog.get_by_role("button", name="Отмена").click()
    expect(dialog).to_be_hidden()
    expect(row.get_by_text("Активный", exact=True)).to_be_visible()
    close.click()
    reason.fill("Клиент перенёс запуск")
    dialog.get_by_role("button", name="Закрыть заказ").click()
    expect(row.get_by_text("Закрытый", exact=True)).to_be_visible()
    expect(row.get_by_text("Клиент перенёс запуск", exact=True)).to_be_visible()
    expect(page).to_have_url(f"{listing}?group=closed&search={quick_id}")
    row.get_by_role("link", name="Открыть", exact=True).click()
    closure = page.locator("#order-closure")
    note = closure.get_by_label("Причина закрытия")
    saved_reason = closure.locator(".order-detail__closure-text")
    expect(saved_reason).to_have_text("Клиент перенёс запуск")
    expect(note).to_be_hidden()
    closure.get_by_text("Изменить причину", exact=True).click()
    expect(note).to_have_value("Клиент перенёс запуск")
    note.fill("Задержка из-за согласования брифа")
    page.get_by_role("button", name="Сохранить причину").click()
    expect(closure.get_by_role("status")).to_contain_text(
        "Причина закрытия сохранена."
    )
    expect(saved_reason).to_have_text("Задержка из-за согласования брифа")
    expect(note).to_be_hidden()
    closure.get_by_role("link", name="Вернуться к списку").click()
    expect(
        row.get_by_text("Задержка из-за согласования брифа", exact=True)
    ).to_be_visible()

    page.goto(f"{admin_server}/admin/order-model/edit/{editor_id}")
    reason = page.get_by_label("Причина закрытия")
    expect(reason).to_be_hidden()
    page.locator("#status").select_option("closed")
    expect(reason).to_be_visible()
    assert reason.evaluate("(field) => field.validity.valueMissing")
    reason.fill("Клиент отменил заказ")
    page.get_by_role("button", name="Сохранить изменения", exact=True).click()
    expect(page.get_by_text("Клиент отменил заказ", exact=True)).to_be_visible()
    page.goto(f"{listing}?group=closed&search={editor_id}")
    row = page.get_by_role("row").filter(
        has_text="Проверка закрытия из редактора"
    )
    expect(row.get_by_text("Клиент отменил заказ", exact=True)).to_be_visible()
