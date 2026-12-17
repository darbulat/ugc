"""Tests for Instagram webhook application."""

import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers.fakes import FakeMessengerClient
from tests.helpers.legacy_verification import MemoryVerificationTransaction
from ugc_bot.application.services.instagram_verification_service import (
    InstagramVerificationService,
    VerificationApiUnavailable,
    VerificationLinkConflict,
    VerificationLinkSuccess,
    VerificationLinkUnavailable,
    VerificationMismatch,
)
from ugc_bot.config import AppConfig
from ugc_bot.domain.entities import BloggerProfile, User
from ugc_bot.domain.enums import (
    AudienceGender,
    MessengerType,
    UserStatus,
    WorkFormat,
)
from ugc_bot.infrastructure.memory_repositories import (
    InMemoryBloggerProfileRepository,
    InMemoryInstagramGraphApiClient,
    InMemoryInstagramVerificationRepository,
    InMemoryUserRepository,
)
from ugc_bot.instagram_webhook_app import (
    _dispatch_verification_result,
    _get_chat_id_and_messenger_factory,
    _notify_max_user_mismatch,
    _notify_user_account_linked,
    _notify_user_verification_api_unavailable,
    _notify_user_verification_mismatch,
    _notify_user_verification_success,
    _unhandled_exception_handler,
    _verify_signature,
    app,
    main,
)


@pytest.fixture
def test_config() -> AppConfig:
    """Create test configuration."""
    return AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "INSTAGRAM_WEBHOOK_VERIFY_TOKEN": "test_verify_token",
            "INSTAGRAM_APP_SECRET": "test_app_secret",
            "ADMIN_INSTAGRAM_USERNAME": "admin_test",
        }
    )


@pytest.fixture
def client() -> TestClient:
    """Create test client."""
    return TestClient(app)


def _create_signature(payload: bytes, secret: str) -> str:
    """Create webhook signature for testing."""
    computed = hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return f"sha256={computed}"


def test_webhook_health(client: TestClient) -> None:
    """Health endpoint returns ok."""

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_unhandled_exception_handler_webhook_path_returns_200() -> None:
    """Unhandled exception on webhook path returns 200 with generic message."""
    request = MagicMock()
    request.url.path = "/webhook/instagram"
    exc = ValueError("Unhandled in handler")
    response = await _unhandled_exception_handler(request, exc)
    assert response.status_code == 200
    assert response.body == b'{"status":"error","message":"Internal error"}'


@pytest.mark.asyncio
async def test_unhandled_exception_handler_non_webhook_returns_500() -> None:
    """Unhandled exception on non-webhook path returns 500."""
    request = MagicMock()
    request.url.path = "/health"
    exc = ValueError("Unhandled")
    response = await _unhandled_exception_handler(request, exc)
    assert response.status_code == 500
    assert b"Internal server error" in response.body


def test_verify_signature_rejects_non_prefixed() -> None:
    """Reject signatures without sha256 prefix."""

    assert _verify_signature(b"payload", "invalid", "secret") is False


@pytest.mark.asyncio
async def test_notify_user_verification_user_missing(
    test_config: AppConfig,
) -> None:
    """No notification when user is missing."""

    service = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_verification_success(uuid4(), service, test_config)


@pytest.mark.asyncio
async def test_notify_user_verification_missing_telegram_user(
    test_config: AppConfig,
) -> None:
    """No notification when Telegram user record is missing."""

    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        max_id="external",
        messenger_type=MessengerType.MAX,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_verification_success(user.user_id, service, test_config)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup", "completed"),
    [("off", False), ("found", False), ("found", True), ("timeout", True)],
)
async def test_notify_user_verification_success(
    test_config: AppConfig, lookup: str, completed: bool
) -> None:
    """Send notification when user and telegram record exist."""

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="12345",
        messenger_type=MessengerType.TELEGRAM,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    await blogger_repo.save(
        BloggerProfile(
            user_id=user.user_id,
            instagram_url="https://instagram.com/test_user",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["fitness"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=None,
        )
    )
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )

    if lookup != "off":
        test_config.db.database_url = "postgresql://testserver/test"
    test_config.bot.bot_username = "test_bot"
    test_config.webhook.webhook_base_url = "https://example.test"
    invite = uuid4()
    resume = AsyncMock(
        return_value=invite,
        side_effect=TimeoutError if lookup == "timeout" else None,
    )
    sent = AsyncMock()

    @asynccontextmanager
    async def messenger():
        yield type("Messenger", (), {"send_text": sent})()

    with (
        patch(
            "ugc_bot.instagram_webhook_app._get_chat_id_and_messenger_factory",
            return_value=("12345", messenger()),
        ),
        patch(
            "ugc_bot.infrastructure.db.repositories.invite_handoff.recent_invitation",
            resume,
        ),
    ):
        await _notify_user_verification_success(
            user.user_id, service, test_config, registration_completed=completed
        )

    sent.assert_awaited_once()
    keyboard = sent.call_args.kwargs["keyboard"].rows
    urls = [button.url for row in keyboard for button in row if button.url]
    if lookup == "off":
        resume.assert_not_awaited()
    else:
        resume.assert_awaited_once()
    if lookup == "found":
        assert urls == [f"https://t.me/test_bot?start=oi_{invite.hex}"]
        assert keyboard[0][0].url == urls[0]
    else:
        assert not urls
    if completed:
        assert any(
            button.web_app_url
            == "https://example.test/miniapp/app.html?view=socials"
            for row in keyboard
            for button in row
        )


@pytest.mark.asyncio
async def test_notify_user_verification_mismatch_user_missing(
    test_config: AppConfig,
) -> None:
    """No mismatch notification when user is missing."""
    service = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_verification_mismatch(uuid4(), service, test_config)


@pytest.mark.asyncio
async def test_notify_user_verification_mismatch_missing_telegram_user(
    test_config: AppConfig,
) -> None:
    """No mismatch notification when external_id is not Telegram chat id."""
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        max_id="external",
        messenger_type=MessengerType.MAX,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_verification_mismatch(user.user_id, service, test_config)


@pytest.mark.asyncio
async def test_notify_user_verification_mismatch_success(
    test_config: AppConfig,
) -> None:
    """Mismatch notification sent when user has Telegram chat id."""
    sent: list = []

    class DummySession:
        async def close(self) -> None:
            return None

    class DummyBot:
        def __init__(self, token: str) -> None:
            self.token = token
            self.session = DummySession()

        async def send_message(self, chat_id: int, text: str, **kwargs) -> None:  # type: ignore[no-untyped-def]
            sent.append((chat_id, text, kwargs))

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="12345",
        messenger_type=MessengerType.TELEGRAM,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    await blogger_repo.save(
        BloggerProfile(
            user_id=user.user_id,
            instagram_url="https://instagram.com/test_user",
            confirmed=False,
            city="Moscow",
            topics={"selected": ["fitness"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=None,
        )
    )
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )

    with patch("aiogram.Bot", DummyBot):
        await _notify_user_verification_mismatch(
            user.user_id, service, test_config
        )

    assert len(sent) == 1
    chat_id, text, kwargs = sent[0]
    assert chat_id == 12345
    assert "не совпадает" in text
    assert "Мой профиль" in text
    assert "корректный Instagram" in text
    assert "reply_markup" in kwargs or "keyboard" in kwargs


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_verification_success(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test successful webhook verification."""
    mock_load_config.return_value = test_config
    response = client.get(
        "/webhook/instagram",
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "1234567890",
            "hub.verify_token": "test_verify_token",
        },
    )
    assert response.status_code == 200
    assert response.text == "1234567890"


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_verification_invalid_mode(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook verification with invalid mode."""
    mock_load_config.return_value = test_config
    response = client.get(
        "/webhook/instagram",
        params={
            "hub.mode": "invalid",
            "hub.challenge": "1234567890",
            "hub.verify_token": "test_verify_token",
        },
    )
    assert response.status_code == 400


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_verification_invalid_token(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook verification with invalid token."""
    mock_load_config.return_value = test_config
    response = client.get(
        "/webhook/instagram",
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "1234567890",
            "hub.verify_token": "wrong_token",
        },
    )
    assert response.status_code == 403


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_verification_missing_challenge(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook verification with missing challenge."""
    mock_load_config.return_value = test_config
    response = client.get(
        "/webhook/instagram",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "test_verify_token",
        },
    )
    assert response.status_code == 400


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_event_processing_success(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
    link_notice_messengers,
) -> None:
    """Test successful webhook event processing."""
    mock_load_config.return_value = test_config

    # Setup repositories
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    verification_repo = InMemoryInstagramVerificationRepository()

    user = User(
        user_id=uuid4(),
        telegram_id="123456",
        messenger_type=MessengerType.TELEGRAM,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)

    await blogger_repo.save(
        BloggerProfile(
            user_id=user.user_id,
            instagram_url="https://instagram.com/test_user",
            confirmed=False,
            city="Moscow",
            topics={"selected": ["fitness"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=None,
        )
    )

    verification_service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=verification_repo,
        instagram_api_client=InMemoryInstagramGraphApiClient(
            username_map={"instagram_user_id": "test_user"}
        ),
        transaction_manager=MemoryVerificationTransaction(
            user_repo, blogger_repo, verification_repo
        ),
    )
    verification = await verification_service.generate_code(user.user_id)

    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = verification_service

    # Create webhook payload
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page_id",
                "time": 1234567890,
                "messaging": [
                    {
                        "sender": {"id": "instagram_user_id"},
                        "recipient": {"id": "page_id"},
                        "timestamp": 1234567890,
                        "message": {
                            "mid": "message_id",
                            "text": verification.code,
                        },
                    }
                ],
            }
        ],
    }

    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )

    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

    # Verify profile was confirmed
    profile = await blogger_repo.get_by_user_id(user.user_id)
    assert profile is not None
    assert profile.confirmed is True


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_event_invalid_signature(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook event with invalid signature."""
    mock_load_config.return_value = test_config

    payload = {"object": "instagram", "entry": []}
    payload_bytes = json.dumps(payload).encode("utf-8")

    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": "sha256=invalid_signature"},
    )

    assert response.status_code == 403


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_event_missing_signature_header(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook event with missing signature header."""

    mock_load_config.return_value = test_config
    payload = {"object": "instagram", "entry": []}
    response = client.post("/webhook/instagram", json=payload)
    assert response.status_code == 400


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_event_non_instagram_object(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook event with non-Instagram object."""
    mock_load_config.return_value = test_config

    payload = {"object": "facebook", "entry": []}
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )

    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@patch("ugc_bot.instagram_webhook_app.load_config")
def test_webhook_event_invalid_json(
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook event with invalid JSON."""
    mock_load_config.return_value = test_config

    payload_bytes = b"invalid json"
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )

    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )

    assert response.status_code == 400


@patch("ugc_bot.instagram_webhook_app._notify_user_verification_success")
@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app._process_webhook_events")
@patch("ugc_bot.instagram_webhook_app.Container")
def test_webhook_event_processing_exception(
    mock_container_cls: MagicMock,
    mock_process_events: MagicMock,
    mock_load_config: MagicMock,
    mock_notify: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Test webhook event handling when processing raises exception."""
    mock_load_config.return_value = test_config
    mock_process_events.side_effect = ValueError("Test exception")

    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page_id",
                "time": 1234567890,
                "messaging": [
                    {
                        "sender": {"id": "instagram_user_id"},
                        "recipient": {"id": "page_id"},
                        "timestamp": 1234567890,
                        "message": {
                            "mid": "message_id",
                            "text": "SOMECODE",
                        },
                    }
                ],
            }
        ],
    }

    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )

    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )

    # Should still return 200 to prevent retries
    assert response.status_code == 200
    assert response.json() == {"status": "error", "message": "Internal error"}
    mock_notify.assert_not_called()


@patch("ugc_bot.instagram_webhook_app.log_startup_info")
@patch("ugc_bot.instagram_webhook_app.configure_logging")
@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("uvicorn.run")
def test_main_logs_startup_info(
    mock_uvicorn_run: MagicMock,
    mock_load_config: MagicMock,
    mock_configure_logging: MagicMock,
    mock_log_startup_info: MagicMock,
    test_config: AppConfig,
) -> None:
    """main configures logging and logs startup information."""

    _ = mock_uvicorn_run, mock_configure_logging
    mock_load_config.return_value = test_config

    main()

    mock_log_startup_info.assert_called_once()
    assert (
        mock_log_startup_info.call_args.kwargs["service_name"]
        == "instagram-webhook"
    )


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_startup_event(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    test_config: AppConfig,
) -> None:
    """Startup event loads config and logs."""
    mock_load_config.return_value = test_config
    mock_container_cls.return_value.dispose = AsyncMock()
    from ugc_bot.instagram_webhook_app import lifespan

    app = FastAPI()
    async with lifespan(app):
        pass

    mock_load_config.assert_called()


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_entry_empty_messaging(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Entry with empty messaging is skipped."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    payload = {
        "object": "instagram",
        "entry": [{"id": "page1", "time": 123, "messaging": []}],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_echo_and_self_messages_skipped(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Echo and self messages are skipped."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    for is_echo, is_self in [(True, False), (False, True)]:
        payload = {
            "object": "instagram",
            "entry": [
                {
                    "id": "page1",
                    "time": 123,
                    "messaging": [
                        {
                            "is_echo": is_echo,
                            "is_self": is_self,
                            "sender": {"id": "123"},
                            "recipient": {"id": "page1"},
                            "message": {"text": "code", "mid": "m1"},
                        }
                    ],
                }
            ],
        }
        payload_bytes = json.dumps(payload).encode("utf-8")
        signature = _create_signature(
            payload_bytes, test_config.instagram.instagram_app_secret
        )
        response = client.post(
            "/webhook/instagram",
            content=payload_bytes,
            headers={"X-Hub-Signature-256": signature},
        )
        assert response.status_code == 200


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_no_sender_id_skipped(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Message with no sender id is skipped."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page1",
                "time": 123,
                "messaging": [
                    {
                        "sender": {},
                        "recipient": {"id": "page1"},
                        "message": {"text": "code", "mid": "m1"},
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_no_message_object_skipped(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Message with no message object is skipped."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page1",
                "time": 123,
                "messaging": [
                    {
                        "sender": {"id": "123"},
                        "recipient": {"id": "page1"},
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_empty_text_skipped(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Message with empty text is skipped."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page1",
                "time": 123,
                "messaging": [
                    {
                        "sender": {"id": "123"},
                        "recipient": {"id": "page1"},
                        "message": {"text": "   ", "mid": "m1"},
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200


@patch("ugc_bot.instagram_webhook_app._notify_user_verification_success")
@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_verification_exception_logged(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    mock_notify: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """When verify_code raises, exception is logged and processing continues."""
    mock_load_config.return_value = test_config
    verification_service = MagicMock()
    verification_service.verify_code_by_instagram_sender = MagicMock(
        side_effect=RuntimeError("Verification failed")
    )
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = verification_service
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page1",
                "time": 123,
                "messaging": [
                    {
                        "sender": {"id": "123"},
                        "recipient": {"id": "page1"},
                        "message": {"text": "CODE", "mid": "m1"},
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200
    mock_notify.assert_not_called()


@patch("ugc_bot.instagram_webhook_app._notify_user_verification_mismatch")
@patch("ugc_bot.instagram_webhook_app._notify_user_verification_success")
@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_verification_mismatch_calls_notify_mismatch(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    mock_notify_success: MagicMock,
    mock_notify_mismatch: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """When verify returns VerificationMismatch, notify_mismatch is called."""
    mock_load_config.return_value = test_config
    user_id = uuid4()
    verification_service = MagicMock()
    verification_service.verify_code_by_instagram_sender = AsyncMock(
        return_value=VerificationMismatch(
            user_id=user_id,
            profile_username="profile_user",
            api_username="api_user",
        )
    )
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = verification_service
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page1",
                "time": 123,
                "messaging": [
                    {
                        "sender": {"id": "123"},
                        "recipient": {"id": "page1"},
                        "message": {"text": "CODE", "mid": "m1"},
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200
    mock_notify_mismatch.assert_called_once()
    call_args = mock_notify_mismatch.call_args
    assert call_args[0][0] == user_id
    mock_notify_success.assert_not_called()


@patch("ugc_bot.instagram_webhook_app.load_config")
@patch("ugc_bot.instagram_webhook_app.Container")
@pytest.mark.asyncio
async def test_webhook_empty_entries_list_returns_ok(
    mock_container_cls: MagicMock,
    mock_load_config: MagicMock,
    client: TestClient,
    test_config: AppConfig,
) -> None:
    """Webhook with empty entries list returns 200 (line 407-408)."""
    mock_load_config.return_value = test_config
    mock_build = (
        mock_container_cls.return_value.build_instagram_verification_service
    )
    mock_build.return_value = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    payload = {"object": "instagram", "entry": []}
    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = _create_signature(
        payload_bytes, test_config.instagram.instagram_app_secret
    )
    response = client.post(
        "/webhook/instagram",
        content=payload_bytes,
        headers={"X-Hub-Signature-256": signature},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_notify_user_verification_mismatch_exception_is_logged(
    test_config: AppConfig,
) -> None:
    """Exception during mismatch notification is caught and logged (308-309)."""
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="12345",
        messenger_type=MessengerType.TELEGRAM,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    blogger_repo = InMemoryBloggerProfileRepository()
    await blogger_repo.save(
        BloggerProfile(
            user_id=user.user_id,
            instagram_url="https://instagram.com/test_user",
            confirmed=False,
            city="Moscow",
            topics={"selected": ["fitness"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=None,
        )
    )
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )

    class BrokenSession:
        async def close(self) -> None:
            return None

    class BrokenBot:
        def __init__(self, token: str) -> None:
            self.session = BrokenSession()

        async def send_message(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            raise RuntimeError("Telegram is down")

    with patch("aiogram.Bot", BrokenBot):
        # Should not raise — exception is caught and logged
        await _notify_user_verification_mismatch(
            user.user_id, service, test_config
        )


@pytest.mark.asyncio
async def test_notify_user_verification_api_unavailable(
    test_config: AppConfig,
) -> None:
    """Send api-unavailable notification to user."""

    class DummySession:
        async def close(self) -> None:
            return None

    class DummyBot:
        def __init__(self, token: str) -> None:
            self.token = token
            self.session = DummySession()
            self.sent: list = []

        async def send_message(self, chat_id: int, text: str, **kwargs) -> None:  # type: ignore[no-untyped-def]
            self.sent.append((chat_id, text, kwargs))

    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="12345",
        messenger_type=MessengerType.TELEGRAM,
        username="test_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
    )

    with patch("aiogram.Bot", DummyBot):
        await _notify_user_verification_api_unavailable(
            user.user_id, service, test_config
        )


@pytest.mark.asyncio
async def test_notify_user_verification_api_unavailable_no_chat_id(
    test_config: AppConfig,
) -> None:
    """Early return when user has no chat_id."""
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        messenger_type=MessengerType.MAX,
        username="u",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
    )
    await _notify_user_verification_api_unavailable(
        user.user_id, service, test_config
    )


@pytest.mark.asyncio
async def test_notify_user_verification_api_unavailable_exception(
    test_config: AppConfig,
) -> None:
    """Exception in api-unavailable notification is handled."""
    service = MagicMock(spec=InstagramVerificationService)
    service.get_notification_recipient = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    await _notify_user_verification_api_unavailable(
        uuid4(), service, test_config
    )


@pytest.mark.asyncio
async def test_notify_user_verification_api_unavailable_no_user(
    test_config: AppConfig,
) -> None:
    """No crash when user not found for api-unavailable notification."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
    )

    await _notify_user_verification_api_unavailable(
        uuid4(), service, test_config
    )


def test_get_chat_id_max_user_with_config():
    """Max user with max_bot config returns max_chat_id."""
    user = MagicMock()
    user.messenger_type = MessengerType.MAX
    user.max_chat_id = "12345"
    user.max_id = "99"
    user.telegram_id = None
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "t",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_token",
        }
    )
    chat_id, cm = _get_chat_id_and_messenger_factory(user, config)
    assert chat_id == "12345"
    assert cm is not None


def test_get_chat_id_max_user_no_config():
    """Max user without max_bot config returns None."""
    user = MagicMock()
    user.messenger_type = MessengerType.MAX
    user.max_chat_id = "12345"
    user.max_id = "99"
    user.telegram_id = None
    config = AppConfig.model_validate(
        {"BOT_TOKEN": "t", "DATABASE_URL": "sqlite:///:memory:"}
    )
    chat_id, cm = _get_chat_id_and_messenger_factory(user, config)
    assert chat_id is None
    assert cm is None


def test_get_chat_id_telegram_user():
    """Telegram user returns telegram_id."""
    user = MagicMock()
    user.messenger_type = MessengerType.TELEGRAM
    user.max_id = None
    user.telegram_id = "99999"
    config = AppConfig.model_validate(
        {"BOT_TOKEN": "t", "DATABASE_URL": "sqlite:///:memory:"}
    )
    chat_id, cm = _get_chat_id_and_messenger_factory(user, config)
    assert chat_id == "99999"
    assert cm is not None


def test_get_chat_id_no_messenger_id():
    """User with no telegram_id and not Max returns None."""
    user = MagicMock()
    user.messenger_type = MessengerType.TELEGRAM
    user.max_id = None
    user.telegram_id = None
    config = AppConfig.model_validate(
        {"BOT_TOKEN": "t", "DATABASE_URL": "sqlite:///:memory:"}
    )
    chat_id, cm = _get_chat_id_and_messenger_factory(user, config)
    assert chat_id is None
    assert cm is None


@pytest.mark.asyncio
async def test_create_max_messenger_yields_client() -> None:
    """_create_max_messenger yields MaxMessengerClient."""
    from ugc_bot.instagram_webhook_app import _create_max_messenger

    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "t",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_token",
        }
    )
    with patch("aiohttp.ClientSession") as mock_session_cls:
        mock_session = MagicMock()
        mock_session.close = AsyncMock()
        mock_session_cls.return_value = mock_session
        async with _create_max_messenger(config) as client:
            from ugc_bot.infrastructure.messenger.max.client import (
                MaxMessengerClient,
            )

            assert isinstance(client, MaxMessengerClient)
        mock_session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_max_messenger_raises_without_config() -> None:
    """_create_max_messenger raises ValueError when max_bot is None."""
    from ugc_bot.instagram_webhook_app import _create_max_messenger

    config = AppConfig.model_validate(
        {"BOT_TOKEN": "t", "DATABASE_URL": "sqlite:///:memory:"}
    )
    with pytest.raises(ValueError, match="MAX_BOT_TOKEN is required"):
        async with _create_max_messenger(config):
            pass  # pragma: no cover


@pytest.mark.asyncio
async def test_notify_user_verification_success_max_user() -> None:
    """Send notification via Max messenger for Max users."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        max_id="23759393",
        max_chat_id="252972060",
        messenger_type=MessengerType.MAX,
        username="max_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    await blogger_repo.save(
        BloggerProfile(
            user_id=user.user_id,
            instagram_url="https://instagram.com/test",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["fitness"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=None,
        )
    )
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
        }
    )
    mock_client = AsyncMock()
    with patch(
        "ugc_bot.instagram_webhook_app._create_max_messenger",
    ) as mock_cm:
        mock_cm.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_cm.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_user_verification_success(user.user_id, service, config)
    mock_client.send_text.assert_called_once()
    call_kwargs = mock_client.send_text.call_args
    assert call_kwargs.kwargs["chat_id"] == "252972060"


@pytest.mark.asyncio
async def test_webhook_api_unavailable_calls_notify(
    test_config: AppConfig,
) -> None:
    """VerificationApiUnavailable triggers api-unavailable notification."""
    service = MagicMock(spec=InstagramVerificationService)
    service.verify_code_by_instagram_sender = AsyncMock(
        return_value=VerificationApiUnavailable(user_id=uuid4())
    )

    with patch(
        "ugc_bot.instagram_webhook_app."
        "_notify_user_verification_api_unavailable",
        new_callable=AsyncMock,
    ) as mock_notify:
        from ugc_bot.instagram_webhook_app import (
            _process_single_messaging_event,
        )

        event = {
            "sender": {"id": "sender_123"},
            "message": {"text": "ABC123"},
        }
        result = await _process_single_messaging_event(
            event, service, test_config
        )
        assert result is True
        mock_notify.assert_called_once()


@pytest.mark.asyncio
async def test_webhook_link_success_calls_both_notifications(
    test_config: AppConfig,
) -> None:
    """VerificationLinkSuccess triggers both notifications."""
    user_id = uuid4()
    linked_user_id = uuid4()
    service = MagicMock(spec=InstagramVerificationService)
    service.verify_code_by_instagram_sender = AsyncMock(
        return_value=VerificationLinkSuccess(
            user_id=user_id,
            linked_user_id=linked_user_id,
            max_chat_id="chat_42",
        )
    )

    with (
        patch(
            "ugc_bot.instagram_webhook_app._notify_user_verification_success",
            new_callable=AsyncMock,
        ) as mock_notify_success,
        patch(
            "ugc_bot.instagram_webhook_app._notify_user_account_linked",
            new_callable=AsyncMock,
        ) as mock_notify_linked,
    ):
        from ugc_bot.instagram_webhook_app import (
            _process_single_messaging_event,
        )

        event = {
            "sender": {"id": "sender_123"},
            "message": {"text": "ABC123"},
        }
        result = await _process_single_messaging_event(
            event, service, test_config
        )
        assert result is True
        mock_notify_success.assert_called_once()
        assert mock_notify_success.call_args[0][0] == user_id
        mock_notify_linked.assert_called_once()
        assert mock_notify_linked.call_args[0][0] == linked_user_id
        assert mock_notify_linked.call_args.kwargs["max_chat_id"] == "chat_42"


@pytest.mark.asyncio
async def test_notify_account_linked_user_missing(
    test_config: AppConfig,
) -> None:
    """No notification when user is missing."""
    service = InstagramVerificationService(
        user_repo=InMemoryUserRepository(),
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_account_linked(uuid4(), service, test_config)


@pytest.mark.asyncio
async def test_notify_account_linked_max_user() -> None:
    """Send linked notification via Max messenger."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        max_id="max_42",
        max_chat_id="chat_42",
        messenger_type=MessengerType.MAX,
        username="max_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
        }
    )
    mock_client = AsyncMock()
    with patch(
        "ugc_bot.instagram_webhook_app._create_max_messenger",
    ) as mock_cm:
        mock_cm.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_cm.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_user_account_linked(user.user_id, service, config)
    mock_client.send_text.assert_called_once()
    call_kwargs = mock_client.send_text.call_args
    assert call_kwargs.kwargs["chat_id"] == "chat_42"


@pytest.mark.asyncio
async def test_notify_account_linked_sends_to_max_via_chat_id() -> None:
    """Send linked notification to Max when max_chat_id is provided."""
    user_repo = InMemoryUserRepository()
    blogger_repo = InMemoryBloggerProfileRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="tg_111",
        messenger_type=MessengerType.TELEGRAM,
        username="tg_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=blogger_repo,
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
        }
    )
    mock_tg_client = AsyncMock()
    mock_max_client = AsyncMock()
    with (
        patch(
            "ugc_bot.instagram_webhook_app._create_messenger",
        ) as mock_tg_cm,
        patch(
            "ugc_bot.instagram_webhook_app._create_max_messenger",
        ) as mock_max_cm,
    ):
        mock_tg_cm.return_value.__aenter__ = AsyncMock(
            return_value=mock_tg_client
        )
        mock_tg_cm.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_max_cm.return_value.__aenter__ = AsyncMock(
            return_value=mock_max_client
        )
        mock_max_cm.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_user_account_linked(
            user.user_id, service, config, max_chat_id="chat_99"
        )
    mock_tg_client.send_text.assert_called_once()
    assert mock_tg_client.send_text.call_args.kwargs["chat_id"] == "tg_111"
    mock_max_client.send_text.assert_called_once()
    assert mock_max_client.send_text.call_args.kwargs["chat_id"] == "chat_99"


@pytest.mark.asyncio
async def test_notify_account_linked_exception_handled(
    test_config: AppConfig,
) -> None:
    """Exception in notification does not propagate."""
    service = MagicMock(spec=InstagramVerificationService)
    service.get_notification_recipient = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    await _notify_user_account_linked(uuid4(), service, test_config)


@pytest.mark.asyncio
async def test_notify_account_linked_no_chat_id(
    test_config: AppConfig,
) -> None:
    """No notification when user has no chat_id."""
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        max_id="ext",
        messenger_type=MessengerType.MAX,
        username="u",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    await _notify_user_account_linked(user.user_id, service, test_config)


@pytest.mark.asyncio
async def test_notify_max_user_mismatch() -> None:
    """Send mismatch notification to Max user."""
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
        }
    )
    mock_client = AsyncMock()
    mismatch = VerificationMismatch(
        user_id=uuid4(),
        profile_username="expected_user",
        api_username="actual_user",
        link_max_chat_id="max_chat_99",
    )
    with patch(
        "ugc_bot.instagram_webhook_app._create_max_messenger",
    ) as mock_cm:
        mock_cm.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_cm.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_max_user_mismatch(mismatch, config)
    mock_client.send_text.assert_called_once()
    call_kwargs = mock_client.send_text.call_args
    assert call_kwargs.kwargs["chat_id"] == "max_chat_99"
    assert "expected_user" in call_kwargs.kwargs["text"]
    assert "actual_user" in call_kwargs.kwargs["text"]
    keyboard = call_kwargs.kwargs.get("keyboard")
    assert keyboard is not None
    assert len(keyboard.rows) == 1
    assert keyboard.rows[0][0].callback_data == "blogger:retry_instagram"


@pytest.mark.asyncio
async def test_notify_max_user_mismatch_no_max_config(
    test_config: AppConfig,
) -> None:
    """No notification when max_bot is not configured."""
    mismatch = VerificationMismatch(
        user_id=uuid4(),
        profile_username="u1",
        api_username="u2",
        link_max_chat_id="chat",
    )
    await _notify_max_user_mismatch(mismatch, test_config)


@pytest.mark.asyncio
async def test_notify_max_user_mismatch_exception() -> None:
    """Exception in Max mismatch notification is handled."""
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
        }
    )
    mismatch = VerificationMismatch(
        user_id=uuid4(),
        profile_username="u1",
        api_username="u2",
        link_max_chat_id="chat",
    )
    with patch(
        "ugc_bot.instagram_webhook_app._create_max_messenger",
        side_effect=RuntimeError("boom"),
    ):
        await _notify_max_user_mismatch(mismatch, config)


@pytest.mark.asyncio
async def test_dispatch_mismatch_with_max_chat(
    test_config: AppConfig,
) -> None:
    """Dispatch routes mismatch to Max when link_max_chat_id."""
    mismatch = VerificationMismatch(
        user_id=uuid4(),
        profile_username="u1",
        api_username="u2",
        link_max_chat_id="max_chat",
    )
    service = MagicMock(spec=InstagramVerificationService)
    with patch(
        "ugc_bot.instagram_webhook_app._notify_max_user_mismatch",
        new_callable=AsyncMock,
    ) as mock_max:
        await _dispatch_verification_result(mismatch, service, test_config)
        mock_max.assert_called_once_with(mismatch, test_config)


@pytest.mark.asyncio
async def test_dispatch_mismatch_without_max_chat(
    test_config: AppConfig,
) -> None:
    """Dispatch routes mismatch to Telegram when no link."""
    mismatch = VerificationMismatch(
        user_id=uuid4(),
        profile_username="u1",
        api_username="u2",
    )
    service = MagicMock(spec=InstagramVerificationService)
    with patch(
        "ugc_bot.instagram_webhook_app._notify_user_verification_mismatch",
        new_callable=AsyncMock,
    ) as mock_tg:
        await _dispatch_verification_result(mismatch, service, test_config)
        mock_tg.assert_called_once()


@pytest.fixture
def link_notice_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
            "MAX_BOT_TOKEN": "max_test_token",
            "BOT_DEFAULT_LOCALE": "en",
        }
    )


@pytest.fixture
def link_notice_messengers(monkeypatch):
    max_client = FakeMessengerClient()
    telegram_client = FakeMessengerClient()

    @asynccontextmanager
    async def max_messenger(_config):
        yield max_client

    @asynccontextmanager
    async def telegram_messenger(_config):
        yield telegram_client

    monkeypatch.setattr(
        "ugc_bot.instagram_webhook_app._create_max_messenger", max_messenger
    )
    monkeypatch.setattr(
        "ugc_bot.instagram_webhook_app._create_messenger", telegram_messenger
    )
    return max_client, telegram_client


@pytest_asyncio.fixture
async def link_notice_service():
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=uuid4(),
        telegram_id="target_telegram_chat",
        max_id="target_max_id",
        max_chat_id="target_max_chat",
        messenger_type=MessengerType.TELEGRAM,
        username="private_target_username",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
        language="en",
    )
    await user_repo.save(user)
    service = InstagramVerificationService(
        user_repo=user_repo,
        blogger_repo=InMemoryBloggerProfileRepository(),
        verification_repo=InMemoryInstagramVerificationRepository(),
        instagram_api_client=None,
    )
    return service, user.user_id


_LINK_NOTICE_LOCALES = [
    (
        "ru",
        "Instagram подтверждён. Аккаунты не привязаны: это отдельные "
        "аккаунты. Для решения вопроса обратитесь в поддержку.",
        "Instagram подтверждён, но привязать аккаунт MAX сейчас не удалось. "
        "Обратитесь в поддержку.",
    ),
    (
        "en",
        "Instagram is verified. The accounts were not linked because they "
        "are separate accounts. Contact support for help.",
        "Instagram is verified, but the MAX account could not be linked "
        "right now. Contact support for help.",
    ),
    (
        "kk",
        "Instagram расталды. Аккаунттар байланыстырылмады: олар бөлек "
        "аккаунттар. Мәселені шешу үшін қолдау қызметіне хабарласыңыз.",
        "Instagram расталды, бірақ MAX аккаунтын қазір байланыстыру мүмкін "
        "болмады. Қолдау қызметіне хабарласыңыз.",
    ),
    (
        "be",
        "Instagram пацверджаны. Акаўнты не прывязаны: гэта асобныя "
        "акаўнты. Каб вырашыць пытанне, звярніцеся ў падтрымку.",
        "Instagram пацверджаны, але прывязаць акаўнт MAX зараз не атрымалася. "
        "Звярніцеся ў падтрымку.",
    ),
    (
        "uz",
        "Instagram tasdiqlandi. Akkauntlar bog'lanmadi: ular alohida "
        "akkauntlar. Yordam uchun qo'llab-quvvatlash xizmatiga murojaat "
        "qiling.",
        "Instagram tasdiqlandi, lekin MAX akkauntini hozir bog'lab bo'lmadi. "
        "Qo'llab-quvvatlash xizmatiga murojaat qiling.",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_type", "message_index"),
    [(VerificationLinkConflict, 1), (VerificationLinkUnavailable, 2)],
    ids=["conflict", "unavailable"],
)
@pytest.mark.parametrize(
    ("locale", "conflict_text", "unavailable_text"),
    _LINK_NOTICE_LOCALES,
    ids=["ru", "en", "kk", "be", "uz"],
)
async def test_link_outcome_notifies_only_recorded_max_chat(
    result_type,
    message_index,
    locale,
    conflict_text,
    unavailable_text,
    link_notice_config,
    link_notice_messengers,
    link_notice_service,
) -> None:
    """A failed attachment sends one localized notice to its initiator."""
    service, user_id = link_notice_service
    result = result_type(
        user_id=user_id,
        max_chat_id="initiating_max_chat",
        reason="private_separate_owner_id",
        locale=locale,
    )

    await _dispatch_verification_result(result, service, link_notice_config)

    max_client, telegram_client = link_notice_messengers
    expected = (None, conflict_text, unavailable_text)[message_index]
    assert [(m["chat_id"], m["text"]) for m in max_client.sent_text] == [
        ("initiating_max_chat", expected)
    ]
    assert telegram_client.sent_text == []
    assert "private_separate_owner_id" not in max_client.sent_text[0]["text"]
    assert "private_target_username" not in max_client.sent_text[0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_type", [VerificationLinkConflict, VerificationLinkUnavailable]
)
@pytest.mark.parametrize("locale", ["unsupported", "", "EN", "en "])
async def test_link_outcome_unsupported_locale_uses_russian(
    result_type,
    locale,
    link_notice_config,
    link_notice_messengers,
    link_notice_service,
) -> None:
    service, user_id = link_notice_service
    result = result_type(
        user_id=user_id,
        max_chat_id="initiating_max_chat",
        reason="private_reason",
        locale=locale,
    )

    await _dispatch_verification_result(result, service, link_notice_config)

    max_client, telegram_client = link_notice_messengers
    assert len(max_client.sent_text) == 1
    assert max_client.sent_text[0]["text"].startswith("Instagram подтверждён")
    assert telegram_client.sent_text == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_type", [VerificationLinkConflict, VerificationLinkUnavailable]
)
@pytest.mark.parametrize(
    "chat_id",
    [None, "", " ", "\t", "chat\n42", " chat_42", "chat_42 ", "x" * 129],
)
async def test_link_outcome_missing_or_unsafe_chat_has_no_fallback_notice(
    result_type,
    chat_id,
    link_notice_config,
    link_notice_messengers,
    link_notice_service,
) -> None:
    service, user_id = link_notice_service
    result = result_type(
        user_id=user_id, max_chat_id=chat_id, reason="private_reason"
    )

    await _dispatch_verification_result(result, service, link_notice_config)

    max_client, telegram_client = link_notice_messengers
    assert max_client.sent_text == []
    assert telegram_client.sent_text == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_type", [VerificationLinkConflict, VerificationLinkUnavailable]
)
async def test_link_outcome_without_max_config_has_no_fallback_notice(
    result_type,
    test_config,
    link_notice_messengers,
    link_notice_service,
) -> None:
    service, user_id = link_notice_service
    result = result_type(
        user_id=user_id,
        max_chat_id="initiating_max_chat",
        reason="private_reason",
    )

    await _dispatch_verification_result(result, service, test_config)

    max_client, telegram_client = link_notice_messengers
    assert max_client.sent_text == []
    assert telegram_client.sent_text == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_type", [VerificationLinkConflict, VerificationLinkUnavailable]
)
async def test_link_outcome_send_failure_keeps_event_processed(
    result_type,
    link_notice_config,
    link_notice_messengers,
    link_notice_service,
    caplog,
) -> None:
    from ugc_bot.instagram_webhook_app import _process_single_messaging_event

    _service, user_id = link_notice_service
    result = result_type(
        user_id=user_id,
        max_chat_id="initiating_max_chat",
        reason="private_reason",
    )
    service = MagicMock(spec=InstagramVerificationService)
    service.verify_code_by_instagram_sender = AsyncMock(return_value=result)
    max_client, telegram_client = link_notice_messengers
    with patch.object(
        max_client,
        "send_text",
        new=AsyncMock(side_effect=RuntimeError("private_send_failure")),
    ) as send:
        processed = await _process_single_messaging_event(
            {
                "sender": {"id": "synthetic_sender"},
                "message": {"text": "ABC123XY"},
            },
            service,
            link_notice_config,
        )

    assert processed is True
    send.assert_awaited_once()
    assert send.call_args.kwargs["chat_id"] == "initiating_max_chat"
    assert telegram_client.sent_text == []
    assert result.reason == "private_reason"
    assert "private_send_failure" not in caplog.text
    assert "private_reason" not in caplog.text


@pytest.mark.parametrize(
    ("signature", "message_id", "expected"),
    [
        ("legacy-test-secret", "test-message", "signed"),
        ("wrong", "test-message", "direct"),
        (None, "test-message", "direct"),
        ("wrong", None, None),
    ],
)
def test_manager_instagram_uses_graph_proof_without_a_valid_legacy_signature(
    signature: str | None,
    message_id: str | None,
    expected: str | None,
    client: TestClient,
) -> None:
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "postgresql+psycopg://localhost/test",
            "INSTAGRAM_APP_SECRET": "",
            "_INSTAGRAM_APP_SECRET": "legacy-test-secret",
            "ADMIN_INSTAGRAM_USERNAME": "verified_inbox",
        }
    )
    payload = json.dumps(
        {
            "object": "instagram",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "123"},
                            "message": {
                                "text": "UMCM-0123456789AB",
                                "mid": message_id,
                            },
                        }
                    ]
                }
            ],
        }
    ).encode()
    headers = {}
    if signature:
        headers["X-Hub-Signature-256"] = _create_signature(payload, signature)
    with (
        patch("ugc_bot.instagram_webhook_app.load_config", return_value=config),
        patch("ugc_bot.instagram_webhook_app.Container"),
        patch("ugc_bot.instagram_webhook_app.ManagerApplications") as service,
    ):
        verify = service.return_value.verify_instagram = AsyncMock()
        direct = service.return_value.verify_instagram_from_direct = AsyncMock()
        response = client.post(
            "/webhook/instagram", content=payload, headers=headers
        )
    assert response.json() == {"status": "ok"}
    if expected == "signed":
        verify.assert_awaited_once_with("UMCM-0123456789AB", "123")
    else:
        verify.assert_not_awaited()
    if expected == "direct":
        direct.assert_awaited_once_with(
            "UMCM-0123456789AB", "123", message_id, "verified_inbox"
        )
    else:
        direct.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform", [MessengerType.TELEGRAM, MessengerType.MAX]
)
async def test_first_registration_adds_socials_and_support(platform):
    user = User(
        user_id=uuid4(),
        username="Synthetic creator",
        messenger_type=platform,
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=None,
        telegram_id="123",
        max_id="456",
        max_chat_id="789",
        language="ru",
    )
    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test-token",
            "DATABASE_URL": "sqlite:///:memory:",
            "WEBHOOK_BASE_URL": "https://telegram.example.test",
            "MAX_BOT_TOKEN": "max-token",
            "MAX_BOT_WEBHOOK_URL": "https://max.example.test/webhook/max",
        }
    )
    service = AsyncMock()
    service.get_notification_recipient.return_value = (
        user,
        SimpleNamespace(confirmed=True),
    )
    config.referral.max_referral_bot_username = "@sample_bot"
    factory = (
        "_create_max_messenger"
        if platform == MessengerType.MAX
        else "_create_messenger"
    )
    messenger = AsyncMock()
    with patch(f"ugc_bot.instagram_webhook_app.{factory}") as create:
        create.return_value.__aenter__ = AsyncMock(return_value=messenger)
        create.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_user_verification_success(
            user.user_id, service, config, registration_completed=True
        )
        await _notify_user_verification_success(user.user_id, service, config)

    welcome, reverified = [
        call.kwargs for call in messenger.send_text.call_args_list
    ]
    assert "Регистрация завершена" in welcome["text"]
    button = welcome["keyboard"].rows[0][0]
    if platform == MessengerType.MAX:
        from ugc_bot.infrastructure.messenger.max.client import (
            _build_inline_keyboard,
        )

        app = _build_inline_keyboard(welcome["keyboard"])["payload"]["buttons"][
            0
        ][0]
        assert app == {
            "type": "open_app",
            "text": button.text,
            "web_app": "sample_bot",
            "payload": "socials",
        }
    else:
        assert (
            button.web_app_url
            == "https://telegram.example.test/miniapp/app.html?view=socials"
        )
    assert welcome["keyboard"].rows[-1][0].callback_data == "support"
    assert len(reverified["keyboard"].rows) == 1
    assert "Instagram" in reverified["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "status", "code", "reason", "expected_calls"),
    [
        ("sample_bot", 404, "not.found", "Bot miniapp not found", 2),
        ("sample_bot", 404, "chat.not.found", "No chat", 1),
        ("sample_bot", 404, "not.found", "Missing user", 1),
        ("sample_bot", 500, "not.found", "Miniapp error", 1),
        ("", None, "", "", 1),
    ],
)
async def test_max_welcome_fallback_only_for_rejected_app(
    target, status, code, reason, expected_calls, link_notice_config
):
    from ugc_bot.infrastructure.messenger.max.client import MaxAPIError

    user = SimpleNamespace(
        user_id=uuid4(),
        messenger_type=MessengerType.MAX,
        max_chat_id="123",
        telegram_id=None,
        language="ru",
    )
    link_notice_config.referral.max_referral_bot_username = target
    service = AsyncMock()
    service.get_notification_recipient.return_value = (
        user,
        SimpleNamespace(confirmed=True),
    )
    messenger = AsyncMock()
    if status:
        error = MaxAPIError(
            status, json.dumps({"code": code, "message": reason})
        )
        messenger.send_text.side_effect = [error, None]
    with patch("ugc_bot.instagram_webhook_app._create_max_messenger") as create:
        create.return_value.__aenter__ = AsyncMock(return_value=messenger)
        create.return_value.__aexit__ = AsyncMock(return_value=False)
        await _notify_user_verification_success(
            user.user_id,
            service,
            link_notice_config,
            registration_completed=True,
        )
    calls = messenger.send_text.await_args_list
    assert len(calls) == expected_calls
    first = calls[0].kwargs
    assert bool(first["keyboard"].rows[0][0].web_app_url) == bool(target)
    assert first["keyboard"].rows[-1][0].callback_data == "support"
    if expected_calls == 2:
        assert calls[1].kwargs == {
            "chat_id": user.max_chat_id,
            "text": first["text"],
        }
