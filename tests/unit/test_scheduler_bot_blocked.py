"""Tests: schedulers pass on_bot_blocked callback to send_with_retry."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.domain.entities import User
from ugc_bot.domain.enums import (
    MessengerType,
    UserStatus,
)
from ugc_bot.infrastructure.memory_repositories import InMemoryUserRepository
from ugc_bot.role_reminder_scheduler import run_once


def _blocked_client() -> AsyncMock:
    client = AsyncMock()
    client.send_text = AsyncMock(
        side_effect=TelegramForbiddenError(
            method=SendMessage(chat_id=0, text=""),
            message="Forbidden: bot was blocked by the user",
        )
    )
    return client


@pytest.mark.asyncio
async def test_role_reminder_scheduler_marks_user_bot_blocked() -> None:
    """User is marked BOT_BLOCKED when role reminder send raises Forbidden."""
    now = datetime.now(timezone.utc)
    user_repo = InMemoryUserRepository()
    user = User(
        user_id=UUID("00000000-0000-0000-0000-000000000030"),
        telegram_id="30",
        messenger_type=MessengerType.TELEGRAM,
        username="u",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=now,
    )
    await user_repo.save(user)
    user_role_service = UserRoleService(user_repo=user_repo)

    messenger_clients = {"telegram": _blocked_client()}

    config = AsyncMock()
    config.market.start_text = "Start"
    config.market.default_locale = "ru"
    # InMemoryUserRepository returns users with role_chosen_at=None
    # and last_role_reminder_at=None — matches our user.
    await run_once(
        messenger_clients,
        user_role_service,
        reminder_cutoff=now,
        config=config,
    )

    updated = await user_repo.get_by_id(user.user_id)
    assert updated is not None
    assert updated.status == UserStatus.BOT_BLOCKED
