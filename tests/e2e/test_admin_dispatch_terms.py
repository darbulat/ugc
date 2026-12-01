"""Use the real order editor on a synthetic, in-process admin server."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect
from sqlalchemy.orm import Session

from tests.integration.test_admin_order_worklist import _login, worklist
from ugc_bot.admin import app as admin
from ugc_bot.domain.enums import OrderStatus
from ugc_bot.infrastructure.db.models import OrderModel

__all__ = ["worklist"]
pytestmark = [pytest.mark.e2e, pytest.mark.timeout(30)]


def test_admin_saves_country_and_barter_without_activating(
    page, worklist, monkeypatch
):
    client, engine, ids = worklist
    order_id = ids["Financial example"]
    _login(client)
    with Session(engine) as session, session.begin():
        order = session.get(OrderModel, order_id)
        order.status = OrderStatus.PENDING_MODERATION
        order.geography = "Казань"
        order.barter_description = "Шампунь"

    calls = []

    async def save(
        _container,
        target,
        *,
        geography,
        previous_geography,
        barter_only,
        resolve_geometry,
    ):
        calls.append((target, geography, previous_geography, barter_only))
        with Session(engine) as session, session.begin():
            order = session.get(OrderModel, target)
            order.geography = geography
            order.price = 0 if barter_only else order.price

    monkeypatch.setattr(admin, "save_dispatch_terms", save)

    def bridge(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "testserver":
            route.abort()
            return
        headers = {}
        if content_type := request.headers.get("content-type"):
            headers["content-type"] = content_type
        response = client.request(
            request.method,
            url.path + ("?" + url.query if url.query else ""),
            headers=headers,
            content=request.post_data_buffer,
            follow_redirects=False,
        )
        # A fulfilled redirect in Playwright can leave the in-process bridge.
        if response.status_code == 303:
            response = client.get(response.headers["location"])
        route.fulfill(
            status=response.status_code,
            headers=dict(response.headers),
            body=response.content,
        )

    page.route("**/*", bridge)
    page.goto(f"http://testserver/admin/order-model/edit/{order_id}")
    page.get_by_role("link", name="Изменить географию и бартер").click()
    form = page.locator("#order-dispatch-terms")
    form.get_by_label("Город, регион или страна").fill("Россия")
    form.get_by_role("checkbox", name="Только бартер · 0 ₽ автору").check()
    form.get_by_role("button", name="Сохранить условия подбора").click()
    expect(form.get_by_role("status")).to_have_text(
        "Условия подбора сохранены."
    )
    expect(form.get_by_label("Город, регион или страна")).to_have_value(
        "Россия"
    )
    expect(form.get_by_text("Только бартер · 0 ₽ автору")).to_be_visible()
    assert calls == [(order_id, "Россия", "Казань", True)]
    with Session(engine) as session:
        assert (
            session.get(OrderModel, order_id).status
            == OrderStatus.PENDING_MODERATION
        )
