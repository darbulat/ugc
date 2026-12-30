"""Tests for service factories."""

import sys
from unittest.mock import MagicMock, patch

import pytest

from ugc_bot.config import AppConfig
from ugc_bot.container.service_factory import (
    build_referral_reconciliation_deps,
)


def test_build_referral_reconciliation_deps_returns_all_keys() -> None:
    """build_referral_reconciliation_deps returns recorder and repos."""
    config = AppConfig.model_validate({"BOT_TOKEN": "t", "DATABASE_URL": "db"})
    repos = {
        "referral_income_entry_repo": MagicMock(),
        "order_repo": MagicMock(),
        "user_referral_binding_repo": MagicMock(),
        "user_repo": MagicMock(),
        "pricing_repo": MagicMock(),
        "payment_repo": MagicMock(),
    }
    tm = MagicMock()

    deps = build_referral_reconciliation_deps(config, repos, tm)

    assert "referral_income_entry_repo" in deps
    assert "order_repo" in deps
    assert "transaction_manager" in deps
    assert "recorder" in deps
    assert deps["transaction_manager"] is tm


def test_build_exchange_rate_service_returns_none_without_redis_url() -> None:
    """build_exchange_rate_service returns None without redis_url."""
    from ugc_bot.container.service_factory import build_exchange_rate_service

    config = AppConfig.model_validate(
        {
            "BOT_TOKEN": "test_token",
            "DATABASE_URL": "sqlite:///:memory:",
        }
    )
    # By default, REDIS_URL is not set → should return None
    result = build_exchange_rate_service(config)
    assert result is None


def test_build_exchange_rate_service_returns_instance_when_mocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_exchange_rate_service returns service when mocks succeed."""
    from unittest.mock import MagicMock

    from ugc_bot.container.service_factory import build_exchange_rate_service

    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    config = AppConfig.model_validate(
        {"BOT_TOKEN": "test_token", "DATABASE_URL": "sqlite:///:memory:"}
    )

    mock_aiohttp = MagicMock()
    mock_redis_module = MagicMock()

    with patch.dict(
        sys.modules,
        {
            "aiohttp": mock_aiohttp,
            "redis": mock_redis_module,
            "redis.asyncio": mock_redis_module,
        },
    ):
        result = build_exchange_rate_service(config)

    assert result is not None
