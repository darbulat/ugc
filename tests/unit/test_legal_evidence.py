from asyncio import gather
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aiogram.types import CallbackQuery, Update
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.helpers.fakes import FakeFSMContext, FakeMessengerClient
from ugc_bot.bot.telegram.handlers.advertiser_registration import (
    AdvertiserRegistrationStates,
    _advertiser_start_impl,
)
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_ORDER_AGREE,
    CALLBACK_PROFILE_AGREE,
)
from ugc_bot.bot.telegram.handlers.legal_consent import (
    PENDING,
    RegistrationConsentMiddleware,
    grant_registration_consent,
)
from ugc_bot.config import DocsConfig
from ugc_bot.domain.checkout import CheckoutActor
from ugc_bot.domain.enums import UserStatus
from ugc_bot.infrastructure.db.legal_evidence import (
    LEGAL_EVIDENCE,
    OFFER_VERSION,
    REGISTRATION_VERSION,
    LegalEvidence,
)
from ugc_bot.infrastructure.db.session import SessionTransactionManager
from ugc_bot.infrastructure.messenger.telegram.adapter import (
    TelegramEventAdapter,
)
from ugc_bot.legal import explicit_for, registration_allowed
from ugc_bot.miniapp.api import _registration_gate
from ugc_bot.miniapp.checkout_api import _assert_offer
from ugc_bot.miniapp.website_legal_api import router


def test_registration_can_activate_after_both_replicas_are_updated():
    now = datetime.now(timezone.utc)
    config = SimpleNamespace(
        docs=DocsConfig(
            DOCS_EXPLICIT_CONSENT=True,
            DOCS_EXPLICIT_CONSENT_FROM=now + timedelta(hours=1),
        )
    )
    assert not explicit_for(config, "ru")
    config.docs.explicit_consent_from = now - timedelta(seconds=1)
    assert explicit_for(config, "ru")
    assert not explicit_for(config, "ru", "max")


@pytest.mark.asyncio
async def test_concurrent_retries_keep_one_record_and_withdrawal_keeps_history(
    tmp_path,
):
    database = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}"
    )
    try:
        async with database.begin() as connection:
            await connection.run_sync(LEGAL_EVIDENCE.create)
        store = LegalEvidence(
            SessionTransactionManager(async_sessionmaker(database))
        )
        user = uuid4()
        await gather(
            *(
                store.record(
                    user, "registration", REGISTRATION_VERSION, channel
                )
                for channel in ("telegram", "miniapp", "telegram")
            )
        )
        assert await registration_allowed(store, user)
        assert len(await store.history(user)) == 1
        await store.withdraw_registration(user)
        assert not await registration_allowed(store, user)
        await store.record(
            user, "registration", REGISTRATION_VERSION, "miniapp"
        )
        newest, original = await store.history(user)
        assert newest.withdrawn_at is None
        assert original.withdrawn_at is not None
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_registration_gate_preserves_legacy_and_active_consent():
    store = SimpleNamespace(
        has=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
    )
    dispatcher = {
        "legal_evidence": store,
        "user_role_service": SimpleNamespace(
            get_user=AsyncMock(return_value=SimpleNamespace(country="ru"))
        ),
    }
    state = SimpleNamespace(
        dispatcher=dispatcher,
        config=SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True)),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    user = uuid4()
    with pytest.raises(HTTPException, match="registration_consent_required"):
        await _registration_gate(request, user, "9", "telegram")
    store.legacy_confirmed.return_value = True
    assert await _registration_gate(request, user, "9", "telegram") == (
        True,
        False,
    )
    store.legacy_confirmed.return_value = False
    store.has.return_value = True
    assert await _registration_gate(request, user, "9", "telegram") == (
        True,
        False,
    )
    assert await _registration_gate(request, user, "9", "max") == (False, False)


@pytest.mark.asyncio
async def test_chat_starts_asking_fields_only_after_shared_consent():
    store = SimpleNamespace(
        has=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
    )
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    messenger = FakeMessengerClient()
    state = FakeFSMContext()
    user = SimpleNamespace(user_id=uuid4(), country="ru", username="")
    profiles = SimpleNamespace(
        get_advertiser_profile=AsyncMock(return_value=None)
    )
    args = ("42", state, user, messenger, profiles, {}, config, store)
    await _advertiser_start_impl(*args)
    assert state.state is None
    keyboard = messenger.sent_text[-1]["keyboard"]
    assert len(keyboard.rows) == 1
    assert (
        keyboard.rows[0][0].text
        == "Даю согласие на обработку персональных данных"
    )
    store.has.return_value = True
    await _advertiser_start_impl(*args)
    assert state.state == AdvertiserRegistrationStates.name.state


@pytest.mark.asyncio
async def test_chat_consent_callback_records_once_and_opens_first_field(
    monkeypatch,
):
    chat_id = 42
    user = SimpleNamespace(
        user_id=uuid4(), country="ru", username="", status=UserStatus.ACTIVE
    )
    store = SimpleNamespace(
        has=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
    )

    async def record(*_):
        store.has.return_value = True

    store.record = AsyncMock(side_effect=record)
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    messenger = FakeMessengerClient()
    state = FakeFSMContext()
    profiles = SimpleNamespace(
        get_advertiser_profile=AsyncMock(return_value=None)
    )
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    texts = SimpleNamespace(
        get_many=AsyncMock(
            return_value={"msg_whats_your_name": "Как вас зовут?"}
        )
    )
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    await _advertiser_start_impl(
        str(chat_id), state, user, messenger, profiles, {}, config, store
    )
    action = messenger.sent_text[-1]["keyboard"].rows[0][0].callback_data
    actor = {"id": chat_id, "is_bot": False, "first_name": "Test"}
    callback = CallbackQuery.model_validate(
        {
            "id": "test-callback",
            "chat_instance": "test-chat",
            "from": actor,
            "message": {
                "message_id": 7,
                "date": 1796389200,
                "chat": {
                    "id": chat_id,
                    "type": "private",
                    "first_name": "Test",
                },
            },
            "data": action,
        }
    )
    args = (
        callback,
        state,
        config,
        roles,
        profiles,
        texts,
        None,
        None,
        messenger,
        TelegramEventAdapter(),
        store,
    )
    await grant_registration_consent(*args)
    assert state.state == AdvertiserRegistrationStates.name.state
    assert (await state.get_data()).get(PENDING) is None
    await grant_registration_consent(*args)
    store.record.assert_awaited_once_with(
        user.user_id, "registration", REGISTRATION_VERSION, "telegram"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("legacy_action", "handler_path"),
    [
        (CALLBACK_ORDER_AGREE, "order_creation.handle_order_agree_callback"),
        (CALLBACK_PROFILE_AGREE, "profile.handle_profile_agree_callback"),
    ],
)
async def test_chat_consent_resumes_original_legacy_flow(
    monkeypatch, legacy_action, handler_path
):
    user = SimpleNamespace(
        user_id=uuid4(), country="ru", status=UserStatus.ACTIVE
    )
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    store = SimpleNamespace(
        has=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
        record=AsyncMock(),
    )
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    state = FakeFSMContext()
    await state.set_state(AdvertiserRegistrationStates.agreements.state)
    messenger = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    finish = AsyncMock()
    monkeypatch.setattr(f"ugc_bot.bot.telegram.handlers.{handler_path}", finish)
    event = Update.model_validate(
        {
            "update_id": 1,
            "callback_query": {
                "id": "test-callback",
                "chat_instance": "test-chat",
                "from": {"id": 42, "is_bot": False, "first_name": "Test"},
                "message": {
                    "message_id": 7,
                    "date": 1796389200,
                    "chat": {"id": 42, "type": "private", "first_name": "Test"},
                },
                "data": legacy_action,
            },
        }
    )
    original_handler = AsyncMock()
    await RegistrationConsentMiddleware()(
        original_handler,
        event,
        {
            "raw_state": state.state,
            "state": state,
            "config": config,
            "user_role_service": roles,
            "legal_evidence": store,
            "messenger_client": messenger,
            "event_adapter": adapter,
        },
    )
    original_handler.assert_not_awaited()
    callback = event.callback_query.model_copy(
        update={
            "data": messenger.sent_text[-1]["keyboard"].rows[0][0].callback_data
        }
    )
    await grant_registration_consent(
        callback,
        state,
        config,
        roles,
        None,
        None,
        None,
        None,
        messenger,
        adapter,
        store,
    )
    finish.assert_awaited_once()
    store.record.assert_awaited_once_with(
        user.user_id, "registration", REGISTRATION_VERSION, "telegram"
    )


@pytest.mark.asyncio
async def test_checkout_keeps_old_clients_and_requires_explicit_offer_for_new():
    evidence = SimpleNamespace(
        has_registration_record=AsyncMock(return_value=False),
        has=AsyncMock(return_value=False),
        record=AsyncMock(),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                config=SimpleNamespace(
                    docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True)
                ),
                dispatcher={
                    "legal_evidence": evidence,
                    "user_role_service": SimpleNamespace(
                        get_user=AsyncMock(
                            return_value=SimpleNamespace(country="ru")
                        )
                    ),
                },
            )
        )
    )
    buyer = CheckoutActor(uuid4(), "telegram", "42")
    checkout = SimpleNamespace(
        status=AsyncMock(
            return_value={
                "order_open_for_payment": True,
                "capture_state": "missing",
            }
        )
    )
    order_id = uuid4()
    await _assert_offer(
        request, checkout, order_id, buyer, SimpleNamespace(offer_version=None)
    )
    evidence.record.assert_not_called()
    evidence.has_registration_record.return_value = True
    with pytest.raises(HTTPException, match="offer_acceptance_required"):
        await _assert_offer(
            request,
            checkout,
            order_id,
            buyer,
            SimpleNamespace(offer_version=None),
        )
    await _assert_offer(
        request,
        checkout,
        order_id,
        buyer,
        SimpleNamespace(offer_version=OFFER_VERSION),
    )
    evidence.record.assert_awaited_once_with(
        buyer.user_id, "offer", OFFER_VERSION, "miniapp"
    )


@pytest.mark.asyncio
async def test_website_evidence_requires_ledger_key_and_known_revision():
    app = FastAPI()
    app.include_router(router)
    app.state.config = SimpleNamespace(
        docs=DocsConfig(LEGAL_WEB_CONSENT_KEY=SecretStr("local-test-key"))
    )
    recorder = AsyncMock()
    app.state.dispatcher = {"legal_evidence": SimpleNamespace(record=recorder)}
    lead = uuid4()
    body = {
        "lead_id": str(lead),
        "version": REGISTRATION_VERSION,
        "form": "business_brief",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local.test"
    ) as client:
        path = "/legal/web-lead"
        assert (await client.post(path, json=body)).status_code == 403
        headers = {"Authorization": "Bearer local-test-key"}
        invalid = await client.post(
            path, json=body | {"version": "old"}, headers=headers
        )
        assert invalid.status_code == 409
        valid = await client.post(path, json=body, headers=headers)
        assert valid.status_code == 200
    recorder.assert_awaited_once_with(
        lead, "website_lead", REGISTRATION_VERSION, "website", "business_brief"
    )
