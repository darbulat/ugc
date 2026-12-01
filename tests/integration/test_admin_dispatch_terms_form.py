import re
from unittest.mock import AsyncMock

from sqlalchemy.orm import Session

from tests.integration.test_admin_order_worklist import _login, worklist
from ugc_bot.admin import app as admin
from ugc_bot.domain.enums import OrderStatus
from ugc_bot.infrastructure.db.models import OrderModel

__all__ = ["worklist"]


def test_dispatch_terms_form_requires_admin_and_csrf(worklist, monkeypatch):
    client, engine, ids = worklist
    order_id = ids["Financial example"]
    with Session(engine) as session, session.begin():
        order = session.get(OrderModel, order_id)
        order.status = OrderStatus.PENDING_MODERATION
        order.geography = "Казань"

    action = f"/admin/orders/{order_id}/dispatch-terms"
    payload = {
        "geography": "Россия",
        "previous_geography": "Казань",
        "barter_only": "yes",
    }
    save = AsyncMock()
    monkeypatch.setattr(admin, "save_dispatch_terms", save)
    assert client.post(action, data=payload).status_code == 401
    _login(client)
    edit = client.get(f"/admin/order-model/edit/{order_id}")
    assert edit.status_code == 200 and action in edit.text
    assert "Только бартер · 0 ₽ автору" in edit.text
    token = re.search(r'name="csrf_token" value="([^"]+)"', edit.text)
    assert token
    assert client.post(action, data=payload).status_code == 403
    save.assert_not_awaited()

    response = client.post(
        action, data={**payload, "csrf_token": token[1]}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith(
        "dispatch_terms_status=saved#order-dispatch-terms"
    )
    save.assert_awaited_once()
    assert save.await_args.args[1] == order_id
    assert save.await_args.kwargs["geography"] == "Россия"
    assert save.await_args.kwargs["previous_geography"] == "Казань"
    assert save.await_args.kwargs["barter_only"] is True

    invalid = client.post(
        action, data={"csrf_token": token[1]}, follow_redirects=False
    )
    assert invalid.headers["location"].endswith(
        "dispatch_terms_status=geography#order-dispatch-terms"
    )
    with monkeypatch.context() as unavailable:
        unavailable.setattr(admin, "_get_admin_container", lambda: None)
        failed = client.post(
            action,
            data={**payload, "csrf_token": token[1]},
            follow_redirects=False,
        )
    assert failed.headers["location"].endswith(
        "dispatch_terms_status=unavailable#order-dispatch-terms"
    )
    save.assert_awaited_once()
