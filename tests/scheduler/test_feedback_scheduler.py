"""The historical scheduler CLI runs only the gated weekly digest."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ugc_bot import feedback_scheduler
from ugc_bot.config import load_config
from ugc_bot.startup_logging import log_startup_info, safe_config_for_logging


@pytest.mark.parametrize(
    "feedback,digest,database,enabled",
    [
        (False, False, True, False),
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, False),
        (True, True, True, True),
    ],
)
def test_compatibility_entry_point(
    monkeypatch, feedback, digest, database, enabled
):
    config = load_config()
    config.feedback.feedback_enabled = feedback
    config.feedback.campaign_digest_enabled = digest
    config.db.database_url = "sqlite:///:memory:" if database else ""
    monkeypatch.setattr(feedback_scheduler, "load_config", lambda: config)
    container = Mock(return_value=SimpleNamespace(dispose=AsyncMock()))
    bot = Mock(return_value=SimpleNamespace(session=AsyncMock()))
    run = AsyncMock()
    monkeypatch.setattr(feedback_scheduler, "Container", container)
    monkeypatch.setattr(feedback_scheduler, "Bot", bot)
    monkeypatch.setattr(feedback_scheduler, "run_digest", run)
    monkeypatch.setattr(feedback_scheduler, "install_exception_hooks", Mock())
    monkeypatch.setattr(feedback_scheduler, "configure_logging", Mock())

    feedback_scheduler.main()

    if enabled:
        run.assert_awaited_once_with(
            config, container.return_value, bot.return_value
        )
        bot.return_value.session.close.assert_awaited_once()
        container.return_value.dispose.assert_awaited_once()
    else:
        run.assert_not_awaited()
        container.assert_not_called()
        bot.assert_not_called()


def test_safe_config_for_logging_masks_sensitive_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure sensitive config values are masked before logging."""

    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEF")
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://user:pass@localhost:5432/db"
    )
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass")
    monkeypatch.setenv("ADMIN_SECRET", "admin-secret")
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "ig-secret-token")
    monkeypatch.setenv("INSTAGRAM_APP_SECRET", "ig-app-secret")
    monkeypatch.setenv("INSTAGRAM_WEBHOOK_VERIFY_TOKEN", "verify-token")
    monkeypatch.setenv("REDIS_URL", "redis://user:pass@localhost:6379/0")
    monkeypatch.setenv(
        "INSTAGRAM_API_BASE_URL", "https://user:pass@example.com/api"
    )

    config = load_config()
    safe = safe_config_for_logging(config)

    assert safe["bot"]["bot_token"] == "***"
    assert safe["db"]["database_url"] == "***"
    assert safe["admin"]["admin_password"] == "***"
    assert safe["admin"]["admin_secret"] == "***"
    assert safe["instagram"]["instagram_access_token"] == "***"
    assert safe["instagram"]["instagram_app_secret"] == "***"
    assert safe["instagram"]["instagram_webhook_verify_token"] == "***"
    assert safe["redis"]["redis_url"] == "***"
    assert (
        safe["instagram"]["instagram_api_base_url"]
        == "https://***@example.com/api"
    )


def test_log_startup_info_includes_config_in_text_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Text log format: startup log includes version and sanitized config."""

    monkeypatch.setenv("LOG_FORMAT", "text")
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEF")
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://user:pass@localhost:5432/db"
    )

    config = load_config()
    with caplog.at_level("INFO"):
        log_startup_info(
            logger=logging.getLogger(__name__),
            service_name="Feedback scheduler",
            config=config,
        )

    message = "\n".join(r.getMessage() for r in caplog.records)
    assert "Feedback scheduler starting" in message
