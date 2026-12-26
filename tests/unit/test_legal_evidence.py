from asyncio import gather
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from aiogram import Dispatcher
from aiogram.types import CallbackQuery, Message, Update
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.helpers.fakes import FakeFSMContext, FakeMessengerClient
from ugc_bot.app import _install_legal_evidence
from ugc_bot.bot.telegram.handlers.advertiser_registration import (
    AdvertiserRegistrationStates,
    _advertiser_start_impl,
)
from ugc_bot.bot.telegram.handlers.keyboards import (
    CALLBACK_BLOGGER_AGREE,
    CALLBACK_BLOGGER_RESUME,
    CALLBACK_ORDER_AGREE,
    CALLBACK_PROFILE_AGREE,
)
from ugc_bot.bot.telegram.handlers.legal_consent import (
    PENDING,
    PREFIX,
    RegistrationConsentMiddleware,
    grant_registration_consent,
    prompt_for_consent,
)
from ugc_bot.bot.telegram.handlers.payments import (
    pay_order,
    pay_order_callback,
    prompt_for_offer,
    start_pay_order_link,
)
from ugc_bot.config import DocsConfig
from ugc_bot.domain.checkout import CheckoutActor
from ugc_bot.domain.enums import OrderStatus, UserStatus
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
from ugc_bot.miniapp.checkout_api import _assert_offer, _offer_view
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


def test_consent_router_and_evidence_install_together_when_enabled():
    dispatcher = Dispatcher()
    transactions = object()
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    _install_legal_evidence(dispatcher, config, transactions, True)
    assert dispatcher["legal_evidence"].transactions is transactions
    assert any(
        router.name == "explicit_registration_consent"
        for router in dispatcher.sub_routers
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["advertiser", "blogger"])
async def test_old_profile_confirmation_is_preserved_until_a_new_choice(role):
    database = create_async_engine("sqlite+aiosqlite://")
    metadata = sa.MetaData()
    profiles = {
        name: sa.Table(
            name + "_profiles",
            metadata,
            sa.Column("user_id", sa.Uuid(), primary_key=True),
            sa.Column("agreement_confirmed_at", sa.DateTime(timezone=True)),
        )
        for name in ("advertiser", "blogger")
    }
    user = uuid4()
    try:
        async with database.begin() as connection:
            await connection.run_sync(LEGAL_EVIDENCE.create)
            await connection.run_sync(metadata.create_all)
            await connection.execute(
                profiles[role]
                .insert()
                .values(
                    user_id=user,
                    agreement_confirmed_at=datetime.now(timezone.utc),
                )
            )
        store = LegalEvidence(
            SessionTransactionManager(async_sessionmaker(database))
        )
        assert await registration_allowed(store, user)
        assert not await store.history(user)
        await store.record(
            user, "registration", REGISTRATION_VERSION, "telegram"
        )
        await store.withdraw_registration(user)
        assert not await registration_allowed(store, user)
    finally:
        await database.dispose()


def _private_callback(data, *, chat_id=42):
    return CallbackQuery.model_validate(
        {
            "id": "test-callback",
            "chat_instance": "test-chat",
            "from": {"id": 42, "is_bot": False, "first_name": "Test"},
            "message": {
                "message_id": 7,
                "date": 1796389200,
                "chat": {"id": chat_id, "type": "private"},
            },
            "data": data,
        }
    )


def _private_message(text, *, chat_id=42):
    return Message.model_validate(
        {
            "message_id": 7,
            "date": 1796389200,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Test"},
            "text": text,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        "other_update",
        "outside_form",
        "command",
        "consent_button",
        "group",
        "no_user",
        "no_id",
        "returning",
    ],
)
async def test_chat_gate_passes_through_updates_outside_new_registration(
    event_type,
):
    state = FakeFSMContext()
    user = SimpleNamespace(user_id=uuid4(), country="ru")
    if event_type == "no_id":
        user.user_id = None
    elif event_type == "no_user":
        user = None
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    messenger = FakeMessengerClient()
    data = {
        "state": state,
        "raw_state": None
        if event_type == "outside_form"
        else AdvertiserRegistrationStates.name.state,
        "config": SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True)),
        "user_role_service": roles,
        "messenger_client": messenger,
        "event_adapter": TelegramEventAdapter(),
        "legal_evidence": SimpleNamespace(
            has=AsyncMock(return_value=event_type == "returning")
        ),
    }
    if event_type == "other_update":
        event = _private_message("direct dispatcher event")
    elif event_type == "consent_button":
        event = Update(
            update_id=1, callback_query=_private_callback(PREFIX + "choice")
        )
    else:
        message = _private_message(
            "/start" if event_type == "command" else "Ответ",
            chat_id=43 if event_type == "group" else 42,
        )
        event = Update(update_id=1, message=message)
    original = AsyncMock(return_value=object())
    assert (
        await RegistrationConsentMiddleware()(original, event, data)
        is original.return_value
    )
    original.assert_awaited_once_with(event, data)
    assert not messenger.sent_text
    assert not await state.get_data()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_state", "existing", "next_action"),
    [
        ("AdvertiserRegistrationStates:name", {}, "resume"),
        ("AdvertiserRegistrationStates:agreements", {}, "finish_advertiser"),
        ("BloggerRegistrationStates:agreements", {}, "finish_blogger"),
        (
            "AdvertiserRegistrationStates:agreements",
            {"flow_type": "order_creation"},
            "finish_order",
        ),
        (
            "BloggerRegistrationStates:agreements",
            {"profile_view_role": "blogger"},
            "finish_profile",
        ),
    ],
)
async def test_old_telegram_draft_answers_are_retained_before_confirming(
    raw_state, existing, next_action
):
    state = FakeFSMContext()
    await state.set_state(raw_state)
    await state.update_data(name="Анна", **existing)
    user = SimpleNamespace(user_id=uuid4(), country="ru")
    evidence = SimpleNamespace(
        has=AsyncMock(return_value=False),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
    )
    messenger = FakeMessengerClient()
    original = AsyncMock()
    await RegistrationConsentMiddleware()(
        original,
        Update(update_id=1, message=_private_message("Ответ")),
        {
            "raw_state": raw_state,
            "state": state,
            "config": SimpleNamespace(
                docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True)
            ),
            "user_role_service": SimpleNamespace(
                get_user=AsyncMock(return_value=user)
            ),
            "messenger_client": messenger,
            "event_adapter": TelegramEventAdapter(),
            "legal_evidence": evidence,
        },
    )
    original.assert_not_awaited()
    pending = await state.get_data()
    assert pending[PENDING]["action"] == next_action
    assert pending["name"] == "Анна"
    assert (await state.get_state()) == raw_state
    assert "/consent" in messenger.sent_text[-1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "route"),
    [
        ("blogger", "blogger_registration.start_registration_inline"),
        (
            "finish_advertiser",
            "advertiser_registration.handle_advertiser_agreements_callback",
        ),
        ("finish_blogger", "blogger_registration.handle_agreements_callback"),
        ("manager", "manager_application.show_manager_entry"),
        ("resume", None),
    ],
)
async def test_telegram_consent_restores_the_original_form(
    monkeypatch, action, route
):
    answer = AsyncMock()
    edit = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(Message, "edit_reply_markup", edit)
    finish = AsyncMock()
    if route:
        monkeypatch.setattr(f"ugc_bot.bot.telegram.handlers.{route}", finish)
    user = SimpleNamespace(
        user_id=uuid4(), country="ru", status=UserStatus.ACTIVE
    )
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    evidence = SimpleNamespace(record=AsyncMock())
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    state = FakeFSMContext()
    button = f"{PREFIX}{REGISTRATION_VERSION}:choice"
    await state.update_data(**{PENDING: {"button": button, "action": action}})

    await grant_registration_consent(
        _private_callback(button),
        state,
        config,
        roles,
        None,
        None,
        None,
        None,
        FakeMessengerClient(),
        TelegramEventAdapter(),
        evidence,
    )
    evidence.record.assert_awaited_once_with(
        user.user_id, "registration", REGISTRATION_VERSION, "telegram"
    )
    assert (await state.get_data()).get(PENDING) is None
    if route:
        finish.assert_awaited_once()
    else:
        answer.assert_awaited_once()
        edit.assert_awaited_once_with(reply_markup=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["group", "blocked", "service"])
async def test_telegram_consent_cannot_advance_without_a_valid_subject(
    monkeypatch, unavailable
):
    response = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", response)
    user = SimpleNamespace(
        user_id=uuid4(), country="ru", status=UserStatus.ACTIVE
    )
    if unavailable == "blocked":
        user.status = UserStatus.BLOCKED
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    state = FakeFSMContext()
    await state.update_data(
        **{PENDING: {"nonce": "choice", "action": "manager"}}
    )
    evidence = SimpleNamespace(record=AsyncMock())
    callback = _private_callback(
        PREFIX + "choice", chat_id=43 if unavailable == "group" else 42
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
        legal_evidence=None if unavailable == "service" else evidence,
    )
    evidence.record.assert_not_awaited()
    response.assert_awaited_once()
    assert (await state.get_data())[PENDING]["action"] == "manager"


@pytest.mark.asyncio
async def test_new_chat_form_waits_if_evidence_store_is_unavailable():
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    state = FakeFSMContext()
    messenger = FakeMessengerClient()
    user = SimpleNamespace(user_id=uuid4(), country="ru")
    assert await prompt_for_consent(
        "42", state, user, config, None, messenger, "blogger"
    )
    assert "Попробуйте позже" in messenger.sent_text[-1]["text"]
    assert PENDING not in await state.get_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["menu", "start", "command"])
async def test_telegram_offer_is_saved_before_checkout(monkeypatch, entry):
    user = SimpleNamespace(
        user_id=uuid4(), country="ru", status=UserStatus.ACTIVE
    )
    order_id = uuid4()
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    profiles = SimpleNamespace(
        get_advertiser_profile=AsyncMock(return_value=True)
    )
    payments = SimpleNamespace(
        get_order=AsyncMock(
            return_value=SimpleNamespace(
                advertiser_id=user.user_id, status=OrderStatus.NEW
            )
        )
    )
    evidence = SimpleNamespace(
        has_registration_record=AsyncMock(return_value=True),
        has=AsyncMock(return_value=False),
        record=AsyncMock(),
    )
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    messenger = FakeMessengerClient()
    texts = SimpleNamespace(get_many=AsyncMock(return_value={}))

    async def open_checkout(*_, **__):
        evidence.record.assert_awaited_once_with(
            user.user_id, "offer", OFFER_VERSION, "telegram"
        )
        return True

    checkout = AsyncMock(side_effect=open_checkout)
    monkeypatch.setattr(
        "ugc_bot.bot.telegram.handlers.payments.send_checkout_if_v1", checkout
    )
    handlers = {
        "menu": (
            pay_order_callback,
            _private_callback(f"pay_order:{order_id}"),
        ),
        "start": (
            start_pay_order_link,
            _private_message(f"/start pay_{order_id}"),
        ),
        "command": (
            pay_order,
            _private_message(f"/pay_order {order_id}"),
        ),
    }

    async def invoke(handler, event):
        await handler(
            event,
            roles,
            profiles,
            payments,
            config,
            texts,
            messenger_client=messenger,
            event_adapter=TelegramEventAdapter(),
            legal_evidence=evidence,
        )

    await invoke(*handlers[entry])
    checkout.assert_not_awaited()
    evidence.record.assert_not_awaited()
    keyboard = messenger.sent_text[-1]["keyboard"]
    assert keyboard.rows[0][0].url.endswith("/offer")
    accept = keyboard.rows[1][0].callback_data
    assert accept == f"offer:ru-offer-7:{order_id}"
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    old = _private_callback(f"offer:ru-offer-6:{order_id}")
    await invoke(pay_order_callback, old)
    assert answer.await_args.kwargs["show_alert"]
    evidence.record.assert_not_awaited()
    checkout.assert_not_awaited()
    await invoke(pay_order_callback, _private_callback(accept, chat_id=43))
    evidence.record.assert_not_awaited()
    await invoke(pay_order_callback, _private_callback(accept))
    checkout.assert_awaited_once()


@pytest.mark.asyncio
async def test_offer_callback_does_not_record_acceptance_for_another_buyer():
    buyer = SimpleNamespace(user_id=uuid4(), country="ru")
    order_id = uuid4()
    evidence = SimpleNamespace(
        has_registration_record=AsyncMock(return_value=True),
        has=AsyncMock(return_value=False),
        record=AsyncMock(),
    )
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    messenger = FakeMessengerClient()
    payment = SimpleNamespace(
        get_order=AsyncMock(
            return_value=SimpleNamespace(
                advertiser_id=uuid4(), status=OrderStatus.NEW
            )
        )
    )
    assert not await prompt_for_offer(
        order_id,
        buyer.user_id,
        buyer.country,
        SimpleNamespace(chat_id="42"),
        messenger,
        payment,
        config,
        evidence,
        accepted=True,
    )
    evidence.record.assert_not_awaited()
    assert not messenger.sent_text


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
@pytest.mark.parametrize("platform", ["telegram", "max"])
async def test_registration_gate_preserves_legacy_and_active_consent(platform):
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
        await _registration_gate(request, user, "9", platform)
    store.legacy_confirmed.return_value = True
    assert await _registration_gate(request, user, "9", platform) == (
        True,
        False,
    )
    store.legacy_confirmed.return_value = False
    store.has.return_value = True
    assert await _registration_gate(request, user, "9", platform) == (
        True,
        False,
    )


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
@pytest.mark.parametrize("initial", ["expired", "agreements", "old_prompt"])
async def test_reminder_consent_reopens_documents_without_accepting_them(
    initial,
):
    from ugc_bot.application.services.bot_texts_service import BotTextsService

    user = SimpleNamespace(
        user_id=uuid4(), country="ru", status=UserStatus.ACTIVE
    )
    roles = SimpleNamespace(get_user=AsyncMock(return_value=user))
    profiles = SimpleNamespace(
        get_blogger_profile=AsyncMock(
            return_value=SimpleNamespace(agreement_confirmed_at=None)
        )
    )
    evidence = SimpleNamespace(
        has=AsyncMock(return_value=False),
        record=AsyncMock(),
        legacy_confirmed=AsyncMock(return_value=False),
        has_registration_record=AsyncMock(return_value=False),
    )
    state = FakeFSMContext()
    if initial != "expired":
        await state.set_state("BloggerRegistrationStates:agreements")
    config = SimpleNamespace(docs=DocsConfig(DOCS_EXPLICIT_CONSENT=True))
    messenger = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    if initial == "old_prompt":
        await state.update_data(
            **{PENDING: {"action": "resume", "nonce": "old"}, "draft": "saved"}
        )
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
            await grant_registration_consent(
                _private_callback(PREFIX + "old"),
                state,
                config,
                roles,
                profiles,
                None,
                None,
                None,
                messenger,
                adapter,
                evidence,
            )
        evidence.record.assert_not_awaited()
        assert (await state.get_data())["draft"] == "saved"
        choice = messenger.sent_text[-1]["keyboard"].rows[0][0].callback_data
        assert choice.startswith("legal_reg:ru-consent-6:")
    else:
        original = AsyncMock()
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
            await RegistrationConsentMiddleware()(
                original,
                Update(
                    update_id=1,
                    callback_query=_private_callback(CALLBACK_BLOGGER_RESUME),
                ),
                dict(
                    state=state,
                    raw_state=state.state,
                    config=config,
                    user_role_service=roles,
                    messenger_client=messenger,
                    event_adapter=adapter,
                    legal_evidence=evidence,
                ),
            )
        original.assert_not_awaited()
        choice = messenger.sent_text[-1]["keyboard"].rows[0][0].callback_data
    registration = AsyncMock()
    await grant_registration_consent(
        _private_callback(choice),
        state,
        config,
        roles,
        profiles,
        BotTextsService(AsyncMock()),
        None,
        registration,
        messenger,
        adapter,
        evidence,
    )
    evidence.record.assert_awaited_once()
    registration.confirm_blogger_agreement.assert_not_awaited()
    assert state.state == "BloggerRegistrationStates:agreements"
    assert (await state.get_data())["user_id"] == str(user.user_id)
    assert (
        messenger.sent_text[-1]["keyboard"].rows[0][0].callback_data
        == CALLBACK_BLOGGER_AGREE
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
    for stale in (None, "ru-offer-6"):
        with pytest.raises(HTTPException, match="offer_acceptance_required"):
            await _assert_offer(
                request,
                checkout,
                order_id,
                buyer,
                SimpleNamespace(offer_version=stale),
            )
    evidence.record.assert_not_awaited()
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
    assert (
        await _offer_view(
            request, checkout, order_id, buyer, {"capture_state": "confirmed"}
        )
        is None
    )
    assert (
        await _offer_view(
            request,
            checkout,
            order_id,
            buyer,
            {"order_open_for_payment": False},
        )
        is None
    )
    evidence.has.return_value = True
    assert await _offer_view(request, checkout, order_id, buyer) is None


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
            path, json=body | {"version": "ru-consent-5"}, headers=headers
        )
        assert invalid.status_code == 409
        valid = await client.post(path, json=body, headers=headers)
        assert valid.status_code == 200
    recorder.assert_awaited_once_with(
        lead, "website_lead", REGISTRATION_VERSION, "website", "business_brief"
    )


@pytest.mark.asyncio
async def test_revisions_keep_original_evidence_and_withdrawals():
    assert (REGISTRATION_VERSION, OFFER_VERSION) == (
        "ru-consent-6",
        "ru-offer-7",
    )
    database = create_async_engine("sqlite+aiosqlite://")
    try:
        async with database.begin() as connection:
            await connection.run_sync(LEGAL_EVIDENCE.create)
        store = LegalEvidence(
            SessionTransactionManager(async_sessionmaker(database))
        )
        user, lead = uuid4(), uuid4()
        await store.record(user, "registration", "ru-consent-5", "telegram")
        await store.record(user, "offer", "ru-offer-6", "browser_payment")
        await store.record(lead, "website_lead", "ru-consent-5", "website")
        before = await store.history(user)
        original = await store.history(lead, website=True)
        assert not await registration_allowed(store, user)
        assert not await store.has(user, "offer", OFFER_VERSION)
        await store.record(
            user, "registration", REGISTRATION_VERSION, "miniapp"
        )
        await store.record(user, "offer", OFFER_VERSION, "telegram")
        assert await registration_allowed(store, user)
        assert len(await store.history(user)) == 4
        for row in before:
            assert row in await store.history(user)
        await store.withdraw_registration(user)
        assert not await registration_allowed(store, user)
        assert not await store.has(user, "registration", "ru-consent-5")
        assert await store.has(user, "offer", "ru-offer-6")
        assert await store.history(lead, website=True) == original
    finally:
        await database.dispose()
