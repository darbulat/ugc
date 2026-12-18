"""Survey responses must never consume a creator's service rating."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from tests.helpers.fakes import FakeMessengerClient
from ugc_bot.application.services.nps_service import NpsService
from ugc_bot.bot.max.handlers.feedback import _maybe_send_nps_max
from ugc_bot.bot.telegram.handlers.feedback import _maybe_send_nps
from ugc_bot.infrastructure.db.models import NpsResponseModel
from ugc_bot.infrastructure.db.repositories.support import (
    SqlAlchemyNpsRepository,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [_maybe_send_nps, _maybe_send_nps_max])
async def test_survey_does_not_suppress_first_rating(session_factory, prompt):
    user, other = uuid4(), uuid4()
    service = NpsService(SqlAlchemyNpsRepository(session_factory))
    client = FakeMessengerClient()

    async def record(owner, score, comment):
        async with session_factory.begin() as db:
            db.add(
                NpsResponseModel(
                    id=uuid4(),
                    user_id=owner,
                    score=score,
                    comment=comment,
                    created_at=datetime.now(timezone.utc),
                )
            )

    async def ask():
        await prompt(
            kind="blog",
            interaction=SimpleNamespace(blogger_id=user),
            chat_id="123",
            messenger_client=client,
            nps_service=service,
            interaction_service=None,
            order_service=None,
            texts={"msg_fb_nps_question": "Оцените сервис"},
        )

    await record(other, 5, None)
    await record(user, 0, "telegram")
    await record(user, 0, None)
    await ask()
    assert [message["text"] for message in client.sent_text] == [
        "Оцените сервис"
    ]

    await record(user, 1, "MAX")
    await record(user, 0, "own_app")
    await ask()
    assert len(client.sent_text) == 1
    assert await service.exists_for_user(other)
    async with session_factory() as db:
        rows = await db.execute(
            select(NpsResponseModel.score, NpsResponseModel.comment).where(
                NpsResponseModel.user_id == user
            )
        )
        assert set(rows) == {
            (0, "telegram"),
            (0, None),
            (1, "MAX"),
            (0, "own_app"),
        }
