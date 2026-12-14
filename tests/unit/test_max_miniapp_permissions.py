"""Exercise real platform signatures without a live account or message."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.e2e.miniapp_helpers import generate_init_data
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.creator_invite_service import (
    CreatorInviteService,
)
from ugc_bot.bot.max.miniapp import open_registration_if_needed
from ugc_bot.config import DocsConfig
from ugc_bot.domain.enums import MessengerType
from ugc_bot.miniapp.api import (
    _ensure_recent_user_and_get_id,
    _get_username_from_init_data,
)
from ugc_bot.miniapp.financial_principal import resolve_financial_principal
from ugc_bot.miniapp.manager_application_api import (
    create_manager_application_router,
)
from ugc_bot.miniapp.manager_invites import register_manager_invites
from ugc_bot.miniapp.manager_position_queue import (
    create_manager_position_queue_router,
)


@pytest.mark.asyncio
async def test_max_existing_user_and_wrong_platform_do_not_share_a_contact():
    account = uuid4()
    user = SimpleNamespace(
        user_id=account, max_id="42", telegram_id="55", status="active"
    )
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    principal = AuthenticatedMessengerPrincipal(account, "max", "42")
    assert await CreatorInviteService._owner(db, principal) is user
    user.max_id = "55"
    user.telegram_id = "42"
    with pytest.raises(ValueError, match="financial_principal_changed"):
        await CreatorInviteService._owner(db, principal)
    user.max_id = "42"
    user.status = "blocked"
    with pytest.raises(PermissionError):
        await CreatorInviteService._owner(db, principal)


@pytest.mark.parametrize("role", ["advertiser", "blogger"])
@pytest.mark.asyncio
async def test_max_registration_uses_shared_consent_without_collecting_fields(
    role,
):
    messenger = SimpleNamespace(send_text=AsyncMock())
    user = SimpleNamespace(user_id=uuid4(), country="ru")
    evidence = SimpleNamespace(
        has=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
    )
    deps = {
        "messenger_client": messenger,
        "config": SimpleNamespace(
            docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True),
            referral=SimpleNamespace(max_referral_bot_username="@example_bot"),
        ),
        "legal_evidence": evidence,
    }
    assert await open_registration_if_needed(deps, user, "42", role)
    button = messenger.send_text.await_args.kwargs["keyboard"].rows[0][0]
    assert (button.web_app_url, button.max_app_payload) == (
        "example_bot",
        "register-" + role,
    )
    evidence.has.return_value = True
    assert not await open_registration_if_needed(deps, user, "42", role)
    evidence.has.return_value = False
    user.country = "kz"
    assert not await open_registration_if_needed(deps, user, "42", role)
    assert messenger.send_text.await_count == 1


def test_platform_bound_manager_reads_and_invites(monkeypatch):
    app = FastAPI()
    uid = uuid4()
    tg_uid = uuid4()
    order = uuid4()
    max_user = SimpleNamespace(user_id=uid, max_id="42", country="ru")
    tg_user = SimpleNamespace(user_id=tg_uid, telegram_id="42", country="ru")

    async def get_user(external_id, messenger_type):
        assert external_id == "42"
        return max_user if messenger_type == MessengerType.MAX else tg_user

    fake = SimpleNamespace(get_user=get_user)
    app.state.config = SimpleNamespace(
        max_bot=SimpleNamespace(token="synthetic-max"),
        bot=SimpleNamespace(
            bot_token="synthetic-telegram", bot_username="test_bot"
        ),
        db=SimpleNamespace(database_url="postgresql://test"),
        order=SimpleNamespace(customer_workflows_enabled=True),
        financial=SimpleNamespace(core_enabled=True),
        instagram=SimpleNamespace(admin_instagram_username="example"),
    )
    row = {
        "user_id": uid,
        "state": "draft",
        "answers": {},
        "instagram_verified_at": None,
    }
    manager = SimpleNamespace(open=AsyncMock(return_value=row))
    app.state.dispatcher = {
        "user_role_service": fake,
        "manager_applications": manager,
        "container": SimpleNamespace(get_admin_engine=lambda: None),
    }
    app.include_router(
        create_manager_application_router(resolve_financial_principal)
    )
    app.include_router(
        create_manager_position_queue_router(resolve_financial_principal)
    )
    register_manager_invites(app, _ensure_recent_user_and_get_id)
    actors = []

    def queue(engine, order_id, actor, stage):
        assert order_id == order
        actors.append(actor)
        return []

    def invites(engine, actor, order_id, body, bot):
        assert order_id == order
        actors.append(actor)
        return {"positions": []}

    monkeypatch.setattr("ugc_bot.miniapp.manager_position_queue._read", queue)
    monkeypatch.setattr(
        "ugc_bot.miniapp.manager_invites.manager_invite_data", invites
    )
    auth = {
        "platform": "max",
        "init_data": generate_init_data("synthetic-max", 42, "max_user"),
    }
    assert (
        _get_username_from_init_data(None, auth["init_data"], platform="max")
        is None
    )
    with TestClient(app) as web:
        for path in (
            "/manager/application/view",
            f"/manager/orders/{order}/position-queue",
            f"/manager/orders/{order}/creator-invites",
        ):
            assert (
                web.post(path, json=auth | {"platform": "telegram"}).status_code
                == 401
            )
            assert (
                web.post(path, json=auth | {"platform": "fake"}).status_code
                == 422
            )
            response = web.post(path, json=auth)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
    manager.open.assert_awaited_once_with(uid)
    assert actors == [uid, uid]
