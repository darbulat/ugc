"""Tests for feedback handler."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

import pytest

from tests.helpers.factories import (
    create_test_interaction,
    create_test_order,
    create_test_user,
)
from tests.helpers.fakes import (
    FakeBot,
    FakeCallback,
    FakeFSMContext,
    FakeMessage,
    FakeUser,
)
from tests.helpers.services import build_order_service
from ugc_bot.application.services.interaction_service import InteractionService
from ugc_bot.application.services.nps_service import NpsService
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot.telegram.handlers.feedback import handle_feedback
from ugc_bot.domain.enums import AudienceGender, InteractionStatus, UserStatus
from ugc_bot.infrastructure.memory_repositories import InMemoryNpsRepository


@pytest.fixture
def nps_repo() -> InMemoryNpsRepository:
    """In-memory NPS repository for tests."""
    return InMemoryNpsRepository()


@pytest.fixture
def nps_service(nps_repo: InMemoryNpsRepository) -> NpsService:
    """NPS service for tests (wraps nps_repo, no transaction)."""
    return NpsService(nps_repo=nps_repo, transaction_manager=None)


@pytest.fixture
def order_service(user_repo, advertiser_repo, order_repo, fake_tm):
    """Order service for tests with transaction manager."""
    return build_order_service(user_repo, advertiser_repo, order_repo, fake_tm)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("work_results_enabled", "archived"),
    [(None, False), (False, False), (True, False), (False, True)],
)
async def test_feedback_handler_advertiser_ok(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_repo,
    order_service,
    config,
    bot_texts_service,
    work_results_enabled,
    archived,
) -> None:
    """Old feedback buttons open unified results only for enabled orders."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000930"),
        external_id="42",
        username="adv",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000000932"),
        blogger_id=UUID("00000000-0000-0000-0000-000000000933"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000000931"),
    )
    if work_results_enabled is not None:
        order = await create_test_order(
            order_repo, advertiser.user_id, order_id=interaction.order_id
        )
        await order_repo.save(
            replace(
                order,
                work_results_enabled=work_results_enabled,
                legacy_referrals_archived=archived,
            )
        )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok", user=FakeUser(42)
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        order_work_results_service=object(),
    )

    assert callback.answers
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    if archived:
        assert "архив" in callback.answers[-1]
        assert updated == interaction
    elif work_results_enabled:
        assert "Результаты работ" in callback.answers[-1]
        assert updated.from_advertiser is None
    else:
        assert updated.from_advertiser == "✅ Всё прошло нормально"


@pytest.mark.asyncio
async def test_feedback_handler_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback from unrelated user."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000940"),
        external_id="100",
        username="adv",
    )
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000944"),
        external_id="999",
        username="other",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000000942"),
        blogger_id=UUID("00000000-0000-0000-0000-000000000943"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000000941"),
    )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok", user=FakeUser(999)
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Недостаточно прав." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_no_callback_data(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When callback has no data, return without error."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data="feedback:adv:00000000-0000-0000-0000-000000000001:ok",
        user=FakeUser(1),
    )
    callback.data = None
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert not callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_invalid_format(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject malformed callback data."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(data="feedback:bad", user=FakeUser(1))
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный формат ответа." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_invalid_status(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject unknown status values."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data="feedback:adv:00000000-0000-0000-0000-000000000999:bad",
        user=FakeUser(1),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный статус." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_invalid_uuid(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject invalid UUID values."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(data="feedback:adv:not-a-uuid:ok", user=FakeUser(1))
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный идентификатор." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_user_not_found(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject when user is missing."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data="feedback:adv:00000000-0000-0000-0000-000000001000:ok",
        user=FakeUser(123),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Пользователь не найден." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_no_from_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Handle callback without from_user."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data="feedback:adv:00000000-0000-0000-0000-000000001001:ok",
        user=FakeUser(123),
    )
    callback.from_user = None
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert not callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_interaction_not_found(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Handle missing interaction."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001010"),
        external_id="1010",
        username="adv",
    )

    callback = FakeCallback(
        data=f"feedback:adv:{UUID('00000000-0000-0000-0000-000000001011')}:ok",
        user=FakeUser(1010),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Взаимодействие не найдено." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_rejects_blocked_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback from blocked user."""

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001025"),
        external_id="1025",
        username="adv",
        status=UserStatus.BLOCKED,
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001026"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001027"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001028"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok",
        user=FakeUser(1025),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Заблокированные" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_feedback_handler_rejects_paused_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback from paused user."""

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001029"),
        external_id="1029",
        username="adv",
        status=UserStatus.PAUSE,
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-00000000102a"),
        blogger_id=UUID("00000000-0000-0000-0000-00000000102b"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-00000000102c"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok",
        user=FakeUser(1029),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("паузе" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_feedback_handler_blogger_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback from unrelated blogger."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001020"),
        external_id="1020",
        username="blogger",
    )
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001024"),
        external_id="9999",
        username="other",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001022"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001023"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001021"),
    )

    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:ok",
        user=FakeUser(9999),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Недостаточно прав." in callback.answers


@pytest.mark.asyncio
async def test_feedback_handler_blogger_feedback(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Blogger feedback updates interaction."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001030"),
        external_id="1030",
        username="blogger",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001032"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001033"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001031"),
    )

    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:ok",
        user=FakeUser(1030),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert callback.answers
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.from_blogger == "✅ Всё прошло нормально"


@pytest.mark.asyncio
async def test_feedback_handler_postpone(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Handle postpone feedback with remaining postpones."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(
        interaction_repo=interaction_repo, max_postpone_count=3
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001040"),
        external_id="1040",
        username="adv",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001042"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001043"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001041"),
        postpone_count=1,
    )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:postpone",
        user=FakeUser(1040),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("перенесена" in ans for ans in callback.answers)
    assert any("2/3" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_feedback_handler_postpone_max_reached(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Handle postpone feedback when max postpones reached."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(
        interaction_repo=interaction_repo, max_postpone_count=3
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001050"),
        external_id="1050",
        username="adv",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001052"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001053"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001051"),
        postpone_count=3,
    )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:postpone",
        user=FakeUser(1050),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("максимум переносов" in ans for ans in callback.answers)
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.status == InteractionStatus.NO_DEAL


@pytest.mark.asyncio
async def test_feedback_handler_exception(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Handle exceptions gracefully."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001060"),
        external_id="1060",
        username="adv",
    )

    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001062"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001063"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001061"),
    )

    # Mock interaction_service to raise exception
    original_get_by_id = interaction_service.interaction_repo.get_by_id

    def failing_get_by_id(interaction_id: UUID):
        if interaction_id == interaction.interaction_id:
            raise Exception("Test exception")
        return original_get_by_id(interaction_id)

    interaction_service.interaction_repo.get_by_id = failing_get_by_id  # type: ignore[assignment]

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok",
        user=FakeUser(1060),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("ошибка" in ans.lower() for ans in callback.answers)


@pytest.mark.asyncio
async def test_feedback_handler_no_deal_shows_reason_keyboard(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """When user selects no_deal, show reason keyboard (do not record yet)."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001070"),
        external_id="1070",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001072"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001073"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001071"),
    )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:no_deal",
        user=FakeUser(1070),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    assert any("причине" in str(a) for a in callback.message.answers)


@pytest.mark.asyncio
async def test_feedback_handler_nps_saves_score(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS callback to comment step; handle_nps_comment saves score."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_nps,
        handle_nps_comment,
    )

    user_service = UserRoleService(user_repo=user_repo)
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000001"),
        external_id="1080",
        username="adv",
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000000002"),
        blogger_id=UUID("00000000-0000-0000-0000-000000000003"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000000004"),
    )

    callback = FakeCallback(
        data=f"nps:{advertiser.user_id.hex}:4", user=FakeUser(1080)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Спасибо" in callback.answers[0]
    assert state.state == FeedbackStates.waiting_nps_comment
    assert state._data.get("nps_user_id") == str(advertiser.user_id)
    assert state._data.get("nps_score") == 4

    msg = FakeMessage(text="Готово", user=FakeUser(1080))
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert nps_service.nps_repo.scores.get(advertiser.user_id) == [(4, None)]


@pytest.mark.asyncio
async def test_handle_nps_shows_branch_prompt_score_5_adv(
    user_repo,
    interaction_repo,
    nps_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """NPS score 5 with adv kind shows advertiser-specific prompt."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000010"),
        external_id="1010",
        username="adv",
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000000011"),
        blogger_id=UUID("00000000-0000-0000-0000-000000000012"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000000013"),
    )
    callback = FakeCallback(
        data=f"nps:{advertiser.user_id.hex}:5:adv",
        user=FakeUser(1010),
    )
    callback.message = FakeMessage(user=FakeUser(1010))
    state = FakeFSMContext()
    await handle_nps(
        callback,
        state,
        user_service,
        nps_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    prompt = str(callback.message.answers[-1])
    assert "5 ⭐" in prompt
    assert "подбор креаторов" in prompt or "удобнее" in prompt


@pytest.mark.asyncio
async def test_handle_nps_shows_branch_prompt_score_5_blog(
    user_repo,
    interaction_repo,
    nps_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """NPS score 5 with blog kind shows blogger-specific prompt."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000020"),
        external_id="1020",
        username="blogger",
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000000021"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000000022"),
        interaction_id=UUID("00000000-0000-0000-0000-000000000023"),
    )
    callback = FakeCallback(
        data=f"nps:{blogger.user_id.hex}:5:blog",
        user=FakeUser(1020),
    )
    callback.message = FakeMessage(user=FakeUser(1020))
    state = FakeFSMContext()
    await handle_nps(
        callback,
        state,
        user_service,
        nps_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    prompt = str(callback.message.answers[-1])
    assert "5 ⭐" in prompt
    assert "заказчиками" in prompt


@pytest.mark.asyncio
async def test_handle_nps_shows_branch_prompt_score_1_adv(
    user_repo,
    interaction_repo,
    nps_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """NPS score 1 with adv kind shows advertiser-specific prompt."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000030"),
        external_id="1030",
        username="adv",
    )
    callback = FakeCallback(
        data=f"nps:{advertiser.user_id.hex}:1:adv",
        user=FakeUser(1030),
    )
    callback.message = FakeMessage(user=FakeUser(1030))
    state = FakeFSMContext()
    await handle_nps(
        callback,
        state,
        user_service,
        nps_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    prompt = str(callback.message.answers[-1])
    assert "1 ⭐" in prompt
    assert "креатором" in prompt


@pytest.mark.asyncio
async def test_handle_nps_comment_saves_text_comment(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment with text saves full comment."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        handle_nps,
        handle_nps_comment,
    )

    user_service = UserRoleService(user_repo=user_repo)
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000040"),
        external_id="1040",
        username="blogger",
    )
    callback = FakeCallback(
        data=f"nps:{blogger.user_id.hex}:3:blog",
        user=FakeUser(1040),
    )
    callback.message = FakeMessage(user=FakeUser(1040))
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    comment_text = "Нужно улучшить уведомления"
    msg = FakeMessage(text=comment_text, user=FakeUser(1040))
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert nps_service.nps_repo.scores.get(blogger.user_id) == [
        (3, comment_text)
    ]


@pytest.mark.asyncio
async def test_handle_nps_comment_session_expired(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment when state has no nps_user_id shows session expired."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps_comment

    user_service = UserRoleService(user_repo=user_repo)
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000050"),
        external_id="1050",
        username="blogger",
    )
    state = FakeFSMContext()
    state._data = {}  # Empty state - no nps_user_id
    msg = FakeMessage(text="Some text", user=FakeUser(1050))
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Сессия истекла" in msg.answers[-1]


@pytest.mark.asyncio
async def test_handle_nps_comment_from_user_none(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment when message has no from_user returns without error."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps_comment

    user_service = UserRoleService(user_repo=user_repo)
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000051"),
        external_id="1051",
        username="blogger",
    )
    state = FakeFSMContext()
    state._data = {
        "nps_user_id": "00000000-0000-0000-0000-000000000051",
        "nps_score": 4,
    }
    msg = FakeMessage(text="Comment", user=FakeUser(1051))
    msg.from_user = None
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert not msg.answers


@pytest.mark.asyncio
async def test_handle_nps_comment_invalid_user_id(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment with invalid user_id in state shows error."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps_comment

    user_service = UserRoleService(user_repo=user_repo)
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000060"),
        external_id="1060",
        username="blogger",
    )
    state = FakeFSMContext()
    state._data = {"nps_user_id": "not-a-valid-uuid", "nps_score": 4}
    msg = FakeMessage(text="Comment", user=FakeUser(1060))
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Ошибка" in msg.answers[-1]


@pytest.mark.asyncio
async def test_handle_nps_comment_user_id_mismatch(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment when user differs from nps_user_id: insufficient rights."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps_comment

    user_a = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000070"),
        external_id="1070",
        username="user_a",
    )
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000071"),
        external_id="1071",
        username="user_b",
    )
    user_service = UserRoleService(user_repo=user_repo)
    state = FakeFSMContext()
    state._data = {
        "nps_user_id": str(user_a.user_id),
        "nps_score": 4,
    }
    msg = FakeMessage(text="Comment", user=FakeUser(1071))
    await handle_nps_comment(
        msg, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Недостаточно прав" in msg.answers[-1]


@pytest.mark.asyncio
async def test_handle_nps_no_callback_data(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """When callback has no data, return without error."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data="nps:00000000-0000-0000-0000-000000001081:4", user=FakeUser(1)
    )
    callback.data = None
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    assert not callback.answers


@pytest.mark.asyncio
async def test_handle_nps_wrong_parts_count(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """Reject nps callback with wrong number of parts."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(data="nps:uuid", user=FakeUser(1))
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    assert "Неверный формат." in callback.answers


@pytest.mark.asyncio
async def test_handle_nps_score_out_of_range(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """Reject nps score not in 1-5."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001085"),
        external_id="1085",
        username="adv",
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001086"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001087"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001085"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001088"),
    )
    callback = FakeCallback(
        data=f"nps:{UUID('00000000-0000-0000-0000-000000001085').hex}:0",
        user=FakeUser(1085),
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    assert "1 до 5" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_nps_rejects_blocked_user(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS from blocked user is rejected."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001093"),
        external_id="1093",
        username="adv",
        status=UserStatus.BLOCKED,
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001094"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001095"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001096"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{advertiser.user_id.hex}:4", user=FakeUser(1093)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Заблокированные" in callback.answers[0]
    assert advertiser.user_id not in nps_service.nps_repo.scores


@pytest.mark.asyncio
async def test_handle_nps_rejects_paused_user(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS from paused user is rejected."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001097"),
        external_id="1097",
        username="adv",
        status=UserStatus.PAUSE,
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001098"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001099"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-00000000109a"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{advertiser.user_id.hex}:4", user=FakeUser(1097)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    assert "паузе" in callback.answers[0]
    assert advertiser.user_id not in nps_service.nps_repo.scores


@pytest.mark.asyncio
async def test_handle_nps_user_id_mismatch(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS when callback user_id does not match logged-in user returns error."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000000001"),
        external_id="4251",
        username="adv",
    )
    user_b_id = UUID("00000000-0000-0000-0000-000000000099")
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(data=f"nps:{user_b_id.hex}:4", user=FakeUser(4251))
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Недостаточно прав" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_nps_rejects_non_advertiser(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS from non-advertiser is rejected."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001089"),
        external_id="1089",
        username="other",
    )
    await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001090"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001091"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001092"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001088"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{UUID('00000000-0000-0000-0000-000000001092').hex}:4",
        user=FakeUser(1089),
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )

    assert "Недостаточно прав" in callback.answers[0]
    assert (
        UUID("00000000-0000-0000-0000-000000001092")
        not in nps_service.nps_repo.scores
    )


@pytest.mark.asyncio
async def test_feedback_reason_records_and_marks_blogger(
    user_repo,
    interaction_repo,
    blogger_repo,
    order_service,
    nps_service,
    offer_dispatch_repo,
    config,
    bot_texts_service,
) -> None:
    """Advertiser 'Креатор хотел изменить условия': reason recorded."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.domain.entities import BloggerProfile
    from ugc_bot.domain.enums import WorkFormat
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001090"),
        external_id="1090",
        username="adv",
    )
    blogger_user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001091"),
        external_id="1091",
        username="blogger",
    )
    now = datetime.now(timezone.utc)
    await blogger_repo.save(
        BloggerProfile(
            user_id=blogger_user.user_id,
            instagram_url="https://instagram.com/blogger",
            confirmed=True,
            city="Moscow",
            topics={"selected": ["tech"]},
            audience_gender=AudienceGender.ALL,
            audience_age_min=18,
            audience_age_max=35,
            audience_geo="Moscow",
            price=1000.0,
            barter=False,
            work_format=WorkFormat.UGC_ONLY,
            updated_at=now,
        )
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001092"),
        blogger_id=blogger_user.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001093"),
    )

    callback = FakeCallback(
        data=f"fb_r:adv:{interaction.interaction_id.hex}:w",
        user=FakeUser(1090),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert "Спасибо" in callback.answers[0]
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert "Креатор хотел изменить условия" in (updated.from_advertiser or "")
    profile = await blogger_repo.get_by_user_id(blogger_user.user_id)
    assert profile is not None
    assert profile.wanted_to_change_terms_count == 1


@pytest.mark.asyncio
async def test_feedback_handler_issue_sets_state_and_sends_prompt(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """User selects issue: set FSM state and send prompt for description."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001100"),
        external_id="1100",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001102"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001103"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001101"),
    )

    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:issue",
        user=FakeUser(1100),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.answers
    assert callback.message.answers
    assert any(
        "проблем" in str(a).lower() or "скриншот" in str(a).lower()
        for a in callback.message.answers
    )
    assert state.state is not None
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.status == InteractionStatus.ISSUE
    assert updated.from_advertiser is not None


@pytest.mark.asyncio
async def test_handle_feedback_reason_no_data(
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When callback has no data, return without error."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
        InMemoryInteractionRepository,
        InMemoryUserRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    user_repo = InMemoryUserRepository()
    interaction_repo = InMemoryInteractionRepository()
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data="fb_r:adv:00000000000000000000000000001111:o",
        user=FakeUser(1),
    )
    callback.data = None
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert not callback.answers


@pytest.mark.asyncio
async def test_handle_feedback_reason_wrong_parts_count(
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject callback with wrong number of parts."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
        InMemoryInteractionRepository,
        InMemoryUserRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    user_repo = InMemoryUserRepository()
    interaction_repo = InMemoryInteractionRepository()
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(data="fb_r:adv:uuid", user=FakeUser(1))
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный формат." in callback.answers


@pytest.mark.asyncio
async def test_handle_feedback_reason_rejects_blocked_user(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback_reason from blocked user."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001115"),
        external_id="1115",
        username="blogger",
        status=UserStatus.BLOCKED,
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001116"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001117"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001118"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:c",
        user=FakeUser(1115),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Заблокированные" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_rejects_paused_user(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback_reason from paused user."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001119"),
        external_id="1119",
        username="blogger",
        status=UserStatus.PAUSE,
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-00000000111a"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-00000000111b"),
        interaction_id=UUID("00000000-0000-0000-0000-00000000111c"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:c",
        user=FakeUser(1119),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("паузе" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_interaction_not_found(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback_reason when interaction does not exist."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000111d"),
        external_id="111",
        username="blogger",
    )
    nonexistent_id = UUID("00000000-0000-0000-0000-00000000199e")
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{nonexistent_id.hex}:c",
        user=FakeUser(111),
    )
    callback.from_user = FakeUser(111)
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("не найдено" in ans.lower() for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_adv_wrong_user(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback_reason when advertiser not interaction advertiser."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000111e"),
        external_id="1111",
        username="adv_a",
    )
    adv_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000111f"),
        external_id="1112",
        username="adv_b",
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001120"),
        external_id="1120",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001121"),
        blogger_id=blogger.user_id,
        advertiser_id=adv_b.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001122"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:adv:{interaction.interaction_id.hex}:c",
        user=FakeUser(1111),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Недостаточно прав" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_blog_wrong_user(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback_reason when blogger is not the interaction blogger."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001123"),
        external_id="1123",
        username="blogger_a",
    )
    blogger_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001124"),
        external_id="1124",
        username="blogger_b",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001125"),
        blogger_id=blogger_b.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001126"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001127"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:c",
        user=FakeUser(1123),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Недостаточно прав" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_invalid_uuid(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject invalid UUID in feedback_reason callback."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data="fb_r:adv:notauuid:terms_differed", user=FakeUser(1)
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный идентификатор." in callback.answers


@pytest.mark.asyncio
async def test_feedback_reason_other_sets_state(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """When user selects no_deal reason 'Другое', set FSM and ask for text."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryBloggerProfileRepository,
    )

    if not isinstance(blogger_repo, InMemoryBloggerProfileRepository):
        pytest.skip("Need InMemoryBloggerProfileRepository")
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001110"),
        external_id="1110",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001112"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001113"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001111"),
    )

    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:o",
        user=FakeUser(1110),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    assert any("причину" in str(a) for a in callback.message.answers)
    assert state.state is not None
    assert state._data.get("feedback_interaction_id") == str(
        interaction.interaction_id
    )
    assert state._data.get("feedback_kind") == "blog"


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_records_feedback(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """User text in waiting_no_deal_other: record feedback, clear state."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001120"),
        external_id="1120",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001122"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001123"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001121"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
    )
    message = FakeMessage(text="Не устроила оплата", user=FakeUser(1120))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("Спасибо" in str(a) for a in message.answers)
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert "Другое" in (updated.from_blogger or "")
    assert "Не устроила оплата" in (updated.from_blogger or "")


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_no_from_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When message has no from_user, return without reply."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001124"),
        external_id="1124",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001125"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001126"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001127"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
    )
    message = FakeMessage(text="Причина", user=FakeUser(1124))
    message.from_user = None

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert not message.answers


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_session_expired(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When state has invalid kind, reply session expired."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000112a"),
        external_id="1129",
        username="blogger",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(
            UUID("00000000-0000-0000-0000-00000000112b")
        ),
        feedback_kind="invalid_kind",
    )
    message = FakeMessage(text="Причина", user=FakeUser(1129))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("истекла" in str(a).lower() for a in message.answers)


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_adv_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject no_deal_other when advertiser not interaction advertiser."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000112c"),
        external_id="1130",
        username="adv_a",
    )
    adv_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000112d"),
        external_id="1131",
        username="adv_b",
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000112e"),
        external_id="112e",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-00000000112f"),
        blogger_id=blogger.user_id,
        advertiser_id=adv_b.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001130"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
    )
    message = FakeMessage(text="Причина", user=FakeUser(1130))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("Недостаточно прав" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_blog_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject no_deal_other when blogger is not the interaction blogger."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001131"),
        external_id="1131",
        username="blogger_a",
    )
    blogger_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001132"),
        external_id="1132",
        username="blogger_b",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001133"),
        blogger_id=blogger_b.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001134"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001135"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
    )
    message = FakeMessage(text="Причина", user=FakeUser(1131))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("Недостаточно прав" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_empty_asks_again(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """User sends empty in waiting_no_deal_other: ask again, keep state."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001125"),
        external_id="1125",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001126"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001127"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001128"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
    )
    message = FakeMessage(text="   ", user=FakeUser(1125))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any(
        "причину" in str(a) or "текстом" in str(a) for a in message.answers
    )
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.from_blogger is None


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_interaction_not_found(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Interaction not found in waiting_no_deal_other: reply and clear state."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001129"),
        external_id="1129",
        username="blogger",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id="00000000-0000-0000-0000-000000001199",
        feedback_kind="blog",
    )
    message = FakeMessage(text="Другая причина", user=FakeUser(1129))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any("не найдено" in str(a).lower() for a in message.answers)


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_invalid_uuid(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """State has invalid interaction_id UUID: reply error and clear state."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001198"),
        external_id="1198",
        username="blogger",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id="not-a-uuid",
        feedback_kind="blog",
    )
    message = FakeMessage(text="Текст причины", user=FakeUser(1198))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any(
        "ошибка" in str(a).lower() or "попробуйте" in str(a).lower()
        for a in message.answers
    )


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_user_not_in_repo_clears_state(
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When user is not in repo, clear state and return without reply."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryUserRepository,
    )

    user_repo = InMemoryUserRepository()
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001200"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001201"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001202"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001203"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
    )
    message = FakeMessage(text="Причина", user=FakeUser(1204))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert not message.answers


@pytest.mark.asyncio
async def test_handle_issue_description_from_user_none(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """handle_issue_description with no from_user returns without error."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id="00000000-0000-0000-0000-000000000999",
        feedback_kind="adv",
    )
    message = FakeMessage(text="text", user=FakeUser(1))
    message.from_user = None

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert not message.answers


@pytest.mark.asyncio
async def test_handle_issue_send_empty_parts_asks_description(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Send button with no description/photos shows add description message."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001134"),
        external_id="1134",
        username="adv",
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001135"),
        external_id="1135",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001136"),
        blogger_id=blogger.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001137"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1134)
    )

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert any(
        "описание" in str(a).lower() or "фото" in str(a).lower()
        for a in message.answers
    )


@pytest.mark.asyncio
async def test_handle_issue_description_creates_complaint_and_records(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """User sends text, clicks Отправить: create complaint and record ISSUE."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001130"),
        external_id="1130",
        username="adv",
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001131"),
        external_id="1131",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001132"),
        blogger_id=blogger.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001133"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(text="Подозреваю мошенничество", user=FakeUser(1130))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is False
    assert len(message.reply_markups) > 0

    send_message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1130)
    )
    await handle_issue_description(
        send_message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("заявку" in str(a).lower() for a in send_message.answers)
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.from_advertiser == "⚠️ Проблема / подозрение на мошенничество"
    assert updated.status == InteractionStatus.ISSUE
    assert updated.next_check_at is None


@pytest.mark.asyncio
async def test_handle_issue_description_blogger_creates_complaint(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Blogger text, clicks Отправить: create complaint and record ISSUE."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001131"),
        external_id="1131",
        username="blogger",
    )
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001132"),
        external_id="1132",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001132"),
        blogger_id=blogger.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001134"),
    )

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text="Креатор не выполнил условия", user=FakeUser(1131)
    )

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    send_message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1131)
    )
    await handle_issue_description(
        send_message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("заявку" in str(a).lower() for a in send_message.answers)
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert updated.from_blogger == "⚠️ Проблема / подозрение на мошенничество"
    assert updated.status == InteractionStatus.ISSUE
    assert updated.next_check_at is None
    complaints = list(complaint_repo.complaints.values())
    assert len(complaints) == 1
    assert complaints[0].reported_id == advertiser.user_id


@pytest.mark.asyncio
async def test_handle_issue_description_expired_state(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """State data missing (expired): reply session expired and clear state."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001135"),
        external_id="1135",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id="00000000-0000-0000-0000-000000001139",
        feedback_kind="invalid_kind",
    )
    message = FakeMessage(text="Проблема", user=FakeUser(1135))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("истекла" in str(a).lower() for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_description_interaction_not_found(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When interaction is not found (valid UUID), reply and clear state."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001136"),
        external_id="1136",
        username="adv",
    )
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001137"),
        external_id="1137",
        username="blogger",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id="00000000-0000-0000-0000-000000001140",
        feedback_kind="adv",
    )
    message = FakeMessage(text="Проблема", user=FakeUser(1136))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("не найдено" in str(a).lower() for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_description_user_not_in_repo_clears_state(
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """User not in repo in waiting_issue_description: clear state and return."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryUserRepository,
    )

    user_repo = InMemoryUserRepository()
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001141"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001142"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001143"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001144"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
    )
    message = FakeMessage(text="Проблема", user=FakeUser(1145))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert not message.answers


@pytest.mark.asyncio
async def test_feedback_reason_invalid_code(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject fb_r callback with unknown reason code."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001150"),
        external_id="1150",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001151"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001152"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001153"),
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:x",
        user=FakeUser(1150),
    )
    state = FakeFSMContext()

    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert "Неверный формат" in callback.answers[0]


@pytest.mark.asyncio
async def test_feedback_reason_blogger_conditions(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Blogger selects conditions reason, feedback recorded."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001160"),
        external_id="1160",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001161"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001162"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001163"),
    )
    callback = FakeCallback(
        data=f"fb_r:blog:{interaction.interaction_id.hex}:c",
        user=FakeUser(1160),
    )
    state = FakeFSMContext()

    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert "Не сошлись по условиям" in (updated.from_blogger or "")
    assert "Спасибо" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_issue_description_with_photos(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """User photo with caption, Отправить: file_ids in complaint."""

    from tests.helpers.fakes import FakePhotoSize
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001170"),
        external_id="1170",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001171"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001172"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001173"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(
        caption="Скриншот переписки",
        user=FakeUser(1170),
        photo=[FakePhotoSize("file_123"), FakePhotoSize("file_456")],
    )

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    send_message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1170)
    )
    await handle_issue_description(
        send_message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("заявку" in str(a).lower() for a in send_message.answers)
    complaints = list(complaint_repo.complaints.values())
    assert len(complaints) == 1
    # One photo → Telegram sends multiple sizes; we take largest only
    assert complaints[0].file_ids == ["file_456"]


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_interaction_not_found(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When no_deal and interaction not found, show error."""

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000118a"),
        external_id="4489",
        username="adv",
    )
    nonexistent_id = UUID("00000000-0000-0000-0000-00000000199a")
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{nonexistent_id}:no_deal",
        user=FakeUser(4489),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("не найдено" in ans.lower() for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_adv_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When no_deal and user is not the advertiser, reject."""

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000118b"),
        external_id="4490",
        username="adv_a",
    )
    adv_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-00000000118c"),
        external_id="4491",
        username="adv_b",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-00000000118d"),
        blogger_id=UUID("00000000-0000-0000-0000-00000000118e"),
        advertiser_id=adv_b.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-00000000118f"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:no_deal",
        user=FakeUser(4490),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Недостаточно прав" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_blog_wrong_user(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When no_deal and user is not the blogger, reject."""

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001190"),
        external_id="1190",
        username="blogger_a",
    )
    blogger_b = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001191"),
        external_id="1191",
        username="blogger_b",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001192"),
        blogger_id=blogger_b.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001193"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001194"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:no_deal",
        user=FakeUser(1190),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Недостаточно прав" in ans for ans in callback.answers)


@pytest.mark.asyncio
async def test_handle_feedback_advertiser_ok_shows_nps_keyboard(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Advertiser ok: NPS keyboard shown (advertiser is last blogger)."""

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001195"),
        external_id="1195",
        username="adv",
    )
    order_id = UUID("00000000-0000-0000-0000-000000001196")
    blogger_id = UUID("00000000-0000-0000-0000-000000001197")
    await create_test_order(
        order_repo,
        advertiser.user_id,
        order_id=order_id,
        bloggers_needed=1,
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=order_id,
        blogger_id=blogger_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001198"),
    )
    await offer_dispatch_repo.record_sent(order_id, blogger_id)
    await offer_dispatch_repo.record_response(
        order_id, blogger_id, accepted=True, in_offer=True
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok",
        user=FakeUser(1195),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.answers
    assert callback.message.answers
    assert any("nps:" in str(a) for a in callback.message.answers)


@pytest.mark.asyncio
async def test_advertiser_nps_only_after_feedback_to_all_bloggers(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Advertiser gets NPS after feedback to all bloggers in order."""

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-0000000012a0"),
        external_id="4768",
        username="adv",
    )
    blogger1 = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-0000000012a1"),
        external_id="12a1",
        username="blog1",
    )
    blogger2 = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-0000000012a2"),
        external_id="12a2",
        username="blog2",
    )
    order_id = UUID("00000000-0000-0000-0000-0000000012a3")
    await create_test_order(
        order_repo,
        advertiser.user_id,
        order_id=order_id,
        bloggers_needed=2,
    )
    interaction1 = await create_test_interaction(
        interaction_repo,
        order_id=order_id,
        blogger_id=blogger1.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-0000000012a4"),
    )
    interaction2 = await create_test_interaction(
        interaction_repo,
        order_id=order_id,
        blogger_id=blogger2.user_id,
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-0000000012a5"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)

    callback1 = FakeCallback(
        data=f"feedback:adv:{interaction1.interaction_id}:ok",
        user=FakeUser(4768),
    )
    await handle_feedback(
        callback1,
        FakeFSMContext(),
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    nps_after_first = [a for a in callback1.message.answers if "nps:" in str(a)]
    assert not nps_after_first, (
        "Advertiser should NOT get NPS after first blogger only"
    )

    callback2 = FakeCallback(
        data=f"feedback:adv:{interaction2.interaction_id}:ok",
        user=FakeUser(4768),
    )
    await handle_feedback(
        callback2,
        FakeFSMContext(),
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    nps_after_all = [a for a in callback2.message.answers if "nps:" in str(a)]
    assert nps_after_all, (
        "Advertiser should get NPS after feedback to all bloggers"
    )


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_blogger(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Blogger no_deal: gets reason question with blogger-specific text."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001180"),
        external_id="1180",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001181"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001182"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001183"),
    )
    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:no_deal",
        user=FakeUser(1180),
    )
    state = FakeFSMContext()

    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    assert callback.message.answers
    assert any("причине" in str(a) for a in callback.message.answers)
    assert any("Подскажите" in str(a) for a in callback.message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_invalid_status(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject feedback with invalid status."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001190"),
        external_id="1190",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001191"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001192"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001193"),
    )
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:invalid",
        user=FakeUser(1190),
    )
    state = FakeFSMContext()

    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert "Неверный статус" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_feedback_issue_sets_state(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Advertiser selects issue, state set to waiting_issue_description."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001200"),
        external_id="1200",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001201"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001202"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001203"),
    )
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:issue",
        user=FakeUser(1200),
    )
    state = FakeFSMContext()

    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )

    from ugc_bot.bot.telegram.handlers.feedback import FeedbackStates

    assert state.state == FeedbackStates.waiting_issue_description
    assert callback.message.answers
    assert any("Опишите" in str(a) for a in callback.message.answers)


class FailingComplaintRepo:
    """Complaint repo that raises on save (for testing error handling)."""

    def __init__(self) -> None:
        self.complaints: dict = {}

    async def exists(
        self,
        order_id: object,
        reporter_id: object,
        session: object | None = None,
    ) -> bool:
        return False

    async def save(
        self, complaint: object, session: object | None = None
    ) -> None:
        raise RuntimeError("DB error")

    async def get_by_id(
        self, complaint_id: object, session: object | None = None
    ) -> object:
        return None

    async def list_by_order(
        self, order_id: object, session: object | None = None
    ) -> list:
        return []

    async def list_by_reporter(
        self, reporter_id: object, session: object | None = None
    ) -> list:
        return []

    async def list_by_status(
        self, status: object, session: object | None = None
    ) -> list:
        return []


@pytest.mark.asyncio
async def test_handle_issue_description_complaint_fails(
    user_repo,
    interaction_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When complaint creation fails on Отправить, user gets error message."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001210"),
        external_id="1210",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001211"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001212"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001213"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=FailingComplaintRepo())
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=["Мошенник"],
        issue_file_ids=[],
    )
    send_message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1210)
    )

    await handle_issue_description(
        send_message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    assert any("ошибка" in str(a).lower() for a in send_message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_invalid_hex(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject invalid hex in interaction_id."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001300"),
        external_id="1300",
        username="adv",
    )

    callback = FakeCallback(data="fb_r:adv:notvalidhex:c", user=FakeUser(1300))
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный идентификатор" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_issue_description_empty_text_no_photos(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When text and photos empty, show prompt to add description."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001310"),
        external_id="1310",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001311"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001312"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001313"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(text="", user=FakeUser(1310))
    message.photo = None
    message.caption = None

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Добавьте описание" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_description_send_button_invalid_uuid(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When Отправить with invalid interaction_id in state, show error."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001320"),
        external_id="1320",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id="not-a-uuid",
        feedback_kind="adv",
        issue_description_parts=["Text"],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1320)
    )

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Ошибка" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_description_send_button_blogger(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Blogger submits issue: complaint created with blogger as reporter."""

    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001330"),
        external_id="1330",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001331"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001332"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001333"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="blog",
        issue_description_parts=["Проблема с заказчиком"],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1330), bot=FakeBot()
    )

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert state.cleared is True
    assert any("заявку" in str(a).lower() for a in message.answers)
    complaints = list(complaint_repo.complaints.values())
    assert len(complaints) == 1
    assert complaints[0].reporter_id == blogger.user_id


@pytest.mark.asyncio
async def test_handle_nps_invalid_kind_defaults_to_blog(
    user_repo,
    nps_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """When kind is invalid, default to blog."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001340"),
        external_id="1340",
        username="u",
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{user.user_id.hex}:5:invalid_kind", user=FakeUser(1340)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback,
        state,
        user_service,
        nps_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    assert callback.message.answers
    assert (
        "5" in str(callback.message.answers[0])
        or "оценк" in str(callback.message.answers[0]).lower()
    )


@pytest.mark.asyncio
async def test_handle_nps_score_zero_rejected(
    user_repo, nps_service, config, bot_texts_service
) -> None:
    """Reject score 0."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001350"),
        external_id="1350",
        username="u",
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{user.user_id.hex}:0:blog", user=FakeUser(1350)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    assert "1 до 5" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_nps_score_six_rejected(
    user_repo, nps_service, config, bot_texts_service
) -> None:
    """Reject score 6."""

    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001360"),
        external_id="1360",
        username="u",
    )
    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data=f"nps:{user.user_id.hex}:6:blog", user=FakeUser(1360)
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    assert "1 до 5" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_nps_comment_invalid_uuid(
    user_repo, nps_service, config, bot_texts_service
) -> None:
    """Reject invalid nps_user_id in state."""

    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_nps_comment,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001370"),
        external_id="1370",
        username="u",
    )
    user_service = UserRoleService(user_repo=user_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_nps_comment)
    await state.update_data(
        nps_user_id="not-a-uuid",
        nps_score=5,
        nps_kind="blog",
    )
    message = FakeMessage(text="Готово", user=FakeUser(1370))

    await handle_nps_comment(
        message, state, user_service, nps_service, config, bot_texts_service
    )
    assert any("Ошибка" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_invalid_uuid(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject no_deal with invalid interaction UUID."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001380"),
        external_id="1380",
        username="adv",
    )
    callback = FakeCallback(
        data="feedback:adv:not-a-valid-uuid:no_deal", user=FakeUser(1380)
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert "Неверный идентификатор" in callback.answers[0]


@pytest.mark.asyncio
async def test_handle_feedback_issue_blogger(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Blogger can select issue and get prompt."""

    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001390"),
        external_id="1390",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001391"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001392"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001393"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:issue",
        user=FakeUser(1390),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    assert callback.message.answers
    assert any(
        "проблем" in str(a).lower() or "скриншот" in str(a).lower()
        for a in callback.message.answers
    )


@pytest.mark.asyncio
async def test_handle_feedback_postpone_blogger_message(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Postpone from blogger shows blogger-specific message."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(
        interaction_repo=interaction_repo, max_postpone_count=3
    )
    blogger = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001400"),
        external_id="1400",
        username="blogger",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001401"),
        blogger_id=blogger.user_id,
        advertiser_id=UUID("00000000-0000-0000-0000-000000001402"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001403"),
        postpone_count=0,
    )
    callback = FakeCallback(
        data=f"feedback:blog:{interaction.interaction_id}:postpone",
        user=FakeUser(1400),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    assert callback.message.answers
    assert any("заказчик" in str(a).lower() for a in callback.message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_postpone_advertiser_message(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    messenger_client,
    event_adapter,
    config,
    bot_texts_service,
) -> None:
    """Postpone from advertiser shows advertiser-specific message."""

    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(
        interaction_repo=interaction_repo, max_postpone_count=3
    )
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001410"),
        external_id="1410",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001411"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001412"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001413"),
        postpone_count=0,
    )
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:postpone",
        user=FakeUser(1410),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
        messenger_client=messenger_client,
        event_adapter=event_adapter,
    )
    assert callback.message.answers
    assert any("креатор" in str(a).lower() for a in callback.message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_no_deal_user_not_found_returns_early(
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When user not in repo on no_deal, return without error (line 337)."""
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryUserRepository,
    )

    user_repo = InMemoryUserRepository()
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001420"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001421"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001422"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001423"),
    )
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:no_deal",
        user=FakeUser(9999),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    msg = callback.answers[0]
    assert "не найден" in msg or "not found" in msg.lower()


@pytest.mark.asyncio
async def test_handle_feedback_advertiser_ok_message(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Advertiser ok feedback shows advertiser-specific thank you msg."""
    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001430"),
        external_id="1430",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001431"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001432"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001433"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    callback = FakeCallback(
        data=f"feedback:adv:{interaction.interaction_id}:ok",
        user=FakeUser(1430),
    )
    state = FakeFSMContext()
    await handle_feedback(
        callback,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert callback.message.answers
    assert any("креатор" in str(a).lower() for a in callback.message.answers)
    assert any("Желаем удачной" in str(a) for a in callback.message.answers)


@pytest.mark.asyncio
async def test_handle_no_deal_other_text_advertiser_records(
    user_repo,
    interaction_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Advertiser no_deal other records via record_advertiser_feedback (600)."""
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_no_deal_other_text,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001440"),
        external_id="1440",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001442"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001443"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001441"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_no_deal_other)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
    )
    message = FakeMessage(text="Креатор пропал", user=FakeUser(1440))

    await handle_no_deal_other_text(
        message,
        state,
        user_service,
        interaction_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )

    assert state.cleared is True
    updated = await interaction_repo.get_by_id(interaction.interaction_id)
    assert updated is not None
    assert "Другое" in (updated.from_advertiser or "")
    assert "Креатор пропал" in (updated.from_advertiser or "")


@pytest.mark.asyncio
async def test_handle_issue_description_no_from_user_returns(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When message has no from_user, return without processing (803)."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001450"),
        external_id="1450",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(
            UUID("00000000-0000-0000-0000-000000001451")
        ),
        feedback_kind="adv",
        issue_description_parts=["Text"],
        issue_file_ids=[],
    )
    message = FakeMessage(text="Some text", user=FakeUser(1450))
    message.from_user = None

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert not message.answers


@pytest.mark.asyncio
async def test_handle_nps_user_not_found_returns(
    user_repo, interaction_repo, nps_service, config, bot_texts_service
) -> None:
    """When user not in repo on NPS callback, return without error (973-975)."""
    from ugc_bot.bot.telegram.handlers.feedback import handle_nps

    user_service = UserRoleService(user_repo=user_repo)
    callback = FakeCallback(
        data="nps:00000000-0000-0000-0000-000000001460:4",
        user=FakeUser(9999),
    )
    state = FakeFSMContext()
    await handle_nps(
        callback, state, user_service, nps_service, config, bot_texts_service
    )
    msg = callback.answers[0]
    assert "не найден" in msg or "not found" in msg.lower()


@pytest.mark.asyncio
async def test_handle_issue_append_content_invalid_uuid(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """_handle_issue_append_content shows error on invalid UUID (754-757)."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001470"),
        external_id="1470",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id="not-a-uuid",
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(text="Problem description", user=FakeUser(1470))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Ошибка" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_append_content_interaction_not_found(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """_handle_issue_append_content shows error when interaction missing."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001480"),
        external_id="1480",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(
            UUID("00000000-0000-0000-0000-000000001481")
        ),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(text="Text", user=FakeUser(1480))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Взаимодействие не найдено" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_append_content_wrong_user_no_access(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """_handle_issue_append_content rejects wrong user (764-766)."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_issue_description,
    )

    advertiser = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001490"),
        external_id="1490",
        username="adv",
    )
    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001491"),
        external_id="1491",
        username="other",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001492"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001493"),
        advertiser_id=advertiser.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001494"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=[],
        issue_file_ids=[],
    )
    message = FakeMessage(text="Text", user=FakeUser(1491))

    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Недостаточно прав" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_feedback_reason_invalid_reason_code(
    user_repo,
    interaction_repo,
    blogger_repo,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Reject fb_r callback with unknown reason code."""

    from ugc_bot.application.services.blogger_registration_service import (
        BloggerRegistrationService,
    )
    from ugc_bot.bot.telegram.handlers.feedback import handle_feedback_reason

    user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001500"),
        external_id="1500",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001502"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001503"),
        advertiser_id=user.user_id,
        interaction_id=UUID("00000000-0000-0000-0000-000000001501"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    blogger_registration_service = BloggerRegistrationService(
        user_repo=user_repo, blogger_repo=blogger_repo
    )
    callback = FakeCallback(
        data=f"fb_r:adv:{interaction.interaction_id.hex}:z",
        user=FakeUser(1500),
    )
    state = FakeFSMContext()
    await handle_feedback_reason(
        callback,
        state,
        user_service,
        interaction_service,
        blogger_registration_service,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert any("Неверный формат" in a for a in callback.answers)


@pytest.mark.asyncio
async def test_handle_nps_comment_session_expired_missing_score(
    user_repo, nps_service, config, bot_texts_service
) -> None:
    """NPS comment: nps_user_id set but nps_score missing -> session expired."""
    from ugc_bot.bot.telegram.handlers.feedback import (
        FeedbackStates,
        handle_nps_comment,
    )

    user = await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001510"),
        external_id="1510",
        username="u",
    )
    user_service = UserRoleService(user_repo=user_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_nps_comment)
    await state.update_data(nps_user_id=str(user.user_id))
    message = FakeMessage(text="Comment", user=FakeUser(1510))
    await handle_nps_comment(
        message, state, user_service, nps_service, config, bot_texts_service
    )
    assert any("Сессия истекла" in str(a) for a in message.answers)


@pytest.mark.asyncio
async def test_handle_issue_description_send_button_user_not_in_repo(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """When Отправить and user not in repo, state is cleared and returns."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001520"),
        external_id="1520",
        username="adv",
    )
    interaction = await create_test_interaction(
        interaction_repo,
        order_id=UUID("00000000-0000-0000-0000-000000001522"),
        blogger_id=UUID("00000000-0000-0000-0000-000000001523"),
        advertiser_id=UUID("00000000-0000-0000-0000-000000001520"),
        interaction_id=UUID("00000000-0000-0000-0000-000000001521"),
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(interaction.interaction_id),
        feedback_kind="adv",
        issue_description_parts=["Text"],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(99999)
    )
    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert state.cleared is True


@pytest.mark.asyncio
async def test_handle_issue_description_send_button_interaction_not_found(
    user_repo,
    interaction_repo,
    complaint_repo,
    issue_lock_manager,
    nps_service,
    offer_dispatch_repo,
    order_service,
    config,
    bot_texts_service,
) -> None:
    """Отправить with valid UUID but interaction missing: show not found."""
    from ugc_bot.application.services.complaint_service import ComplaintService
    from ugc_bot.bot.telegram.handlers.feedback import (
        DEFAULT_ISSUE_SEND_BUTTON_TEXT,
        FeedbackStates,
        handle_issue_description,
    )

    await create_test_user(
        user_repo,
        user_id=UUID("00000000-0000-0000-0000-000000001530"),
        external_id="1530",
        username="adv",
    )
    user_service = UserRoleService(user_repo=user_repo)
    interaction_service = InteractionService(interaction_repo=interaction_repo)
    complaint_service = ComplaintService(complaint_repo=complaint_repo)
    state = FakeFSMContext()
    await state.set_state(FeedbackStates.waiting_issue_description)
    await state.update_data(
        feedback_interaction_id=str(
            UUID("00000000-0000-0000-0000-000000001531")
        ),
        feedback_kind="adv",
        issue_description_parts=["Text"],
        issue_file_ids=[],
    )
    message = FakeMessage(
        text=DEFAULT_ISSUE_SEND_BUTTON_TEXT, user=FakeUser(1530)
    )
    await handle_issue_description(
        message,
        state,
        user_service,
        interaction_service,
        complaint_service,
        issue_lock_manager,
        nps_service,
        order_service,
        config,
        bot_texts_service,
    )
    assert state.cleared is True
    assert any("Взаимодействие не найдено" in str(a) for a in message.answers)
