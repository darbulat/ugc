"""Tests for referral handlers: /referral, payout, /referral_list."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from tests.helpers.fakes import FakeCallback, FakeMessage, FakeUser
from ugc_bot.application.services.referral_income_service import (
    MultiCurrencyReferralStats,
    ReferralIncomeService,
)
from ugc_bot.application.services.user_role_service import UserRoleService
from ugc_bot.bot.telegram.handlers.referral import (
    PAYOUT_PAID_CALLBACK_PREFIX,
    REFERRAL_LIST_CALLBACK_PREFIX,
    REFERRAL_PAYOUT_CALLBACK,
    payout_button_callback,
    payout_paid_callback,
    referral_command,
    referral_list_command,
    referral_list_pagination_callback,
)
from ugc_bot.config import AppConfig
from ugc_bot.domain.entities import PayoutRequest
from ugc_bot.domain.enums import PayoutRequestStatus
from ugc_bot.infrastructure.memory_repositories import (
    InMemoryPayoutRequestRepository,
    InMemoryUserReferralBindingRepository,
    InMemoryUserReferralPendingRepository,
    InMemoryUserRepository,
)


@pytest.mark.asyncio
async def test_referral_command_sends_stats_and_keyboard(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """referral_command sends referral stats and payout keyboard."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(
            external_id="123",
            username="alice",
        )
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(creators_count=0)
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral", user=FakeUser(123, "u", "alice"))

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert (
        "Реферальная статистика" in text
        or "Referral" in text
        or "статистика" in text
    )
    assert "0" in text
    # No payout button when balance is zero
    assert client.sent_text[0]["keyboard"] is None


@pytest.mark.asyncio
async def test_referral_command_includes_link_when_bot_username_and_code_set(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """When bot_username and referral_code set, message includes link."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(
            external_id="456",
            username="bob",
            referral_code="abc12xyz",
        )
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(creators_count=0)
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral", user=FakeUser(456, "u", "bob"))

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_stats_limit=10_000,
                referral_bot_username="MyBot",
            ),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert "Ваша реферальная ссылка" in text or "referral link" in text.lower()
    assert "https://t.me/MyBot?start=ref_abc12xyz" in text


@pytest.mark.asyncio
async def test_referral_command_shows_payout_button_when_balance_positive(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """referral_command shows payout keyboard when income_total > 0."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="456", username="bob"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            creators_count=1,
            income_by_currency={"RUB": Decimal("500.00")},
            orders_by_currency={"RUB": 2},
            available_by_currency={"RUB": Decimal("500.00")},
        )
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral", user=FakeUser(456, "u", "bob"))

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert "500.00" in text
    assert client.sent_text[0]["keyboard"] is not None


@pytest.mark.asyncio
async def test_referral_command_hides_payout_button_when_pending_request(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """referral_command hides payout when has_pending_payout is True."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="789", username="carol"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            income_by_currency={"RUB": Decimal("100.00")},
            orders_by_currency={"RUB": 1},
            pending_by_currency={"RUB": Decimal("100.00")},
            available_by_currency={"RUB": Decimal("0")},
        )
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral", user=FakeUser(789, "u", "carol"))

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    assert "100.00" in client.sent_text[0]["text"]
    assert client.sent_text[0]["keyboard"] is None


@pytest.mark.asyncio
async def test_referral_command_hides_payout_button_when_request_today(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """referral_command hides payout keyboard when has_request_today is True."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="111", username="u1"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            income_by_currency={"RUB": Decimal("100.00")},
            orders_by_currency={"RUB": 1},
            available_by_currency={"RUB": Decimal("100.00")},
            has_request_today_by_currency={"RUB": True},
        )
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral", user=FakeUser(111, "u", "u1"))

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    assert "100.00" in client.sent_text[0]["text"]
    assert client.sent_text[0]["keyboard"] is None


@pytest.mark.asyncio
async def test_payout_button_callback_creates_request_and_answers(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """payout_button_callback creates PayoutRequest and answers callback."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="456", username="bob"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("300.50")},
        )
    )
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(return_value=None)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(456, "u", "bob"),
        callback_id="cb1",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert mock_payout_repo.save.called
    assert any(
        "Запрос на выплату отправлен" in a.get("text", "")
        for a in client.answered_callbacks
    )


@pytest.mark.asyncio
async def test_payout_button_callback_user_not_found_returns_early(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """When user not in DB, payout callback returns without creating request."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_payout_repo = MagicMock()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(99999, "u", "nonexistent"),
        callback_id="cb_none",
    )
    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )
    mock_payout_repo.save.assert_not_called()


@pytest.mark.asyncio
async def test_payout_callback_integrity_error_shows_already_requested(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """On IntegrityError (duplicate same day), show already-requested msg."""
    from sqlalchemy.exc import IntegrityError

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(__user(external_id="777", username="u7"))
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("50.00")},
        )
    )
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(
        side_effect=IntegrityError("duplicate key", None, None)
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(777, "u", "u7"),
        callback_id="cb_dup",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert any(
        "подавали заявку на вывод" in a.get("text", "")
        or "RUB" in a.get("text", "")
        for a in client.answered_callbacks
    )


@pytest.mark.asyncio
async def test_payout_callback_includes_admin_link_when_base_url_set(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """Support notifications link to the read-only admin details page."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="888", username="u8"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("200.00")},
        )
    )
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(return_value=None)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(888, "u", "u8"),
        callback_id="cb_admin",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="support_chat",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url="https://admin.example.com/admin"),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    assert client.sent_text[0]["chat_id"] == "support_chat"
    assert "Открыть в админке" in client.sent_text[0]["text"]
    assert "payout-request-model/details/" in client.sent_text[0]["text"]
    assert client.sent_text[0].get("keyboard") is not None
    keyboard = client.sent_text[0]["keyboard"]
    assert keyboard is not None
    assert keyboard.rows
    assert any(
        b.callback_data
        and b.callback_data.startswith(PAYOUT_PAID_CALLBACK_PREFIX)
        for row in keyboard.rows
        for b in row
    )


@pytest.mark.asyncio
async def test_payout_paid_callback_sets_status_paid(
    user_repo: InMemoryUserRepository,
) -> None:
    """Admin clicks 'Выплачено'; payout request status becomes PAID."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    await payout_repo.save(
        PayoutRequest(
            request_id=request_id,
            user_id=admin_user.user_id,
            requested_at=datetime.now(timezone.utc),
            status=PayoutRequestStatus.PENDING,
            amount=Decimal("100.50"),
        )
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="", user=FakeUser(1, "admin", "admin"), message_id=42
    )
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=FakeUser(1, "admin", "admin"),
        message=message,
        callback_id="cb_paid",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert client.answered_callbacks[0]["text"] == "Выплачено"
    updated = await payout_repo.get_by_id(request_id)
    assert updated is not None
    assert updated.status == PayoutRequestStatus.PAID


@pytest.mark.asyncio
async def test_payout_paid_callback_non_admin_denied(
    user_repo: InMemoryUserRepository,
) -> None:
    """payout_paid_callback: non-admin gets 'Доступ запрещён'."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    regular_user = __user(external_id="99", username="user", telegram="user")
    await user_repo.save(regular_user)
    payout_repo = InMemoryPayoutRequestRepository()
    await payout_repo.save(
        PayoutRequest(
            request_id=request_id,
            user_id=regular_user.user_id,
            requested_at=datetime.now(timezone.utc),
            status=PayoutRequestStatus.PENDING,
            amount=Decimal("50.00"),
        )
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=FakeUser(99, "u", "user"),
        callback_id="cb_denied",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "Доступ запрещён" in client.answered_callbacks[0]["text"]
    still_pending = await payout_repo.get_by_id(request_id)
    assert still_pending is not None
    assert still_pending.status == PayoutRequestStatus.PENDING


@pytest.mark.asyncio
async def test_payout_paid_callback_invalid_request_id(
    user_repo: InMemoryUserRepository,
) -> None:
    """payout_paid_callback: invalid callback data returns error."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}not-a-uuid",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb_invalid",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "Неверный формат" in client.answered_callbacks[0]["text"]


@pytest.mark.asyncio
async def test_payout_paid_callback_empty_request_id_returns_error(
    user_repo: InMemoryUserRepository,
) -> None:
    """payout_paid_callback: empty id after prefix returns 'Неверный формат'."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb_empty",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "Неверный формат" in client.answered_callbacks[0]["text"]


@pytest.mark.asyncio
async def test_payout_paid_callback_update_status_false_shows_error(
    user_repo: InMemoryUserRepository,
) -> None:
    """When update_status returns False, callback shows 'Ошибка обновления'."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    mock_payout_repo = MagicMock()
    mock_payout_repo.get_by_id = AsyncMock(
        return_value=PayoutRequest(
            request_id=request_id,
            user_id=admin_user.user_id,
            requested_at=datetime.now(timezone.utc),
            status=PayoutRequestStatus.PENDING,
            amount=Decimal("50.00"),
        )
    )
    mock_payout_repo.update_status = AsyncMock(return_value=False)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb_err",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert client.answered_callbacks[0]["text"] == "Ошибка обновления."
    assert client.answered_callbacks[0]["show_alert"] is True


@pytest.mark.asyncio
async def test_payout_paid_callback_request_not_found(
    user_repo: InMemoryUserRepository,
) -> None:
    """payout_paid_callback: unknown request_id returns 'Заявка не найдена'."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    unknown_id = uuid4()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{unknown_id}",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb_not_found",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "Заявка не найдена" in client.answered_callbacks[0]["text"]


@pytest.mark.asyncio
async def test_payout_paid_callback_already_paid(
    user_repo: InMemoryUserRepository,
) -> None:
    """Already PAID request: callback returns 'Заявка уже обработана'."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    await payout_repo.save(
        PayoutRequest(
            request_id=request_id,
            user_id=admin_user.user_id,
            requested_at=datetime.now(timezone.utc),
            status=PayoutRequestStatus.PAID,
            amount=Decimal("100.00"),
        )
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb_already",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "Заявка уже обработана" in client.answered_callbacks[0]["text"]


@pytest.mark.asyncio
async def test_payout_paid_callback_no_user_external_id_shows_error(
    user_repo: InMemoryUserRepository,
) -> None:
    """When callback has no user (external_id empty), show user error."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    payout_repo = InMemoryPayoutRequestRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=None,
        callback_id="cb_no_user",
    )

    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "пользователь не определён" in client.answered_callbacks[0]["text"]


@pytest.mark.asyncio
async def test_payout_callback_rejects_when_request_already_today(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """payout_button_callback does not create request if has_request_today."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(__user(external_id="222", username="u2"))
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("50.00")},
            has_request_today_by_currency={"RUB": True},
        )
    )
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(return_value=None)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(222, "u", "u2"),
        callback_id="cb_today",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    mock_payout_repo.save.assert_not_called()
    assert len(client.answered_callbacks) == 1
    assert (
        "подавали заявку на вывод" in client.answered_callbacks[0]["text"]
        or "RUB" in client.answered_callbacks[0]["text"]
    )


@pytest.mark.asyncio
async def test_payout_callback_rejects_when_pending_or_no_balance(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """payout_button_callback rejects when pending payout or balance <= 0."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(__user(external_id="333", username="u3"))
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(return_value=None)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()

    for pending_amt, available_amt, label in [
        (Decimal("100"), Decimal("0"), "has_pending_payout"),
        (Decimal("0"), Decimal("0"), "zero_balance"),
        (Decimal("0"), Decimal("0"), "zero_balance_after_paid"),
    ]:
        mock_income = MagicMock(spec=ReferralIncomeService)
        mock_income.get_multicurrency_stats = AsyncMock(
            return_value=_mc_stats(
                pending_by_currency={"RUB": pending_amt} if pending_amt else {},
                available_by_currency={"RUB": available_amt},
            )
        )
        callback = FakeCallback(
            data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
            user=FakeUser(333, "u", "u3"),
            callback_id=f"cb_{label}",
        )
        await payout_button_callback(
            callback,
            user_role_service=user_role_service,
            referral_income_service=mock_income,
            payout_request_repo=mock_payout_repo,
            transaction_manager=mock_tm,
            config=MagicMock(
                spec=AppConfig,
                referral=MagicMock(
                    referral_support_chat_id="",
                    referral_stats_limit=10_000,
                ),
                admin=MagicMock(admin_base_url=""),
                market=MagicMock(currency_symbol="₽", default_locale="ru"),
            ),
            bot_texts_service=bot_texts_service,
            messenger_client=client,
            event_adapter=adapter,
        )
        assert not mock_payout_repo.save.called, (
            f"save should not be called for {label}"
        )
        assert any(
            "Выплата недоступна" in a.get("text", "")
            for a in client.answered_callbacks
        ), f"expected alert for {label}"


@pytest.mark.asyncio
async def test_payout_callback_support_send_failure_still_answers(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """When support channel send fails, callback is still answered."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(__user(external_id="777", username="u7"))
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("100.00")},
        )
    )
    mock_payout_repo = MagicMock()
    mock_payout_repo.save = AsyncMock(return_value=None)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()

    async def send_text_fail(
        *, chat_id: str, text: str, **kwargs: object
    ) -> None:
        if chat_id == "support_chat":
            raise RuntimeError("Network error")

    client.send_text = send_text_fail
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(777, "u", "u7"),
        callback_id="cb2",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="support_chat",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    answer_text = client.answered_callbacks[0]["text"]
    assert "не удалось уведомить поддержку" in answer_text
    assert "Обратитесь в поддержку вручную" in answer_text


@pytest.mark.asyncio
async def test_referral_command_user_not_found_sends_message(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """referral_command when user not in DB sends not-found message."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral",
        user=FakeUser(99999, "unknown", "Unknown"),
    )

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    msg = client.sent_text[0]["text"]
    assert (
        "Пользователь не найден" in msg
        or "Профиль не найден" in msg
        or "not found" in msg.lower()
    )
    mock_income.get_multicurrency_stats.assert_not_called()


@pytest.mark.asyncio
async def test_referral_command_admin_sees_another_user_stats(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """Admin /referral @username sees that user's stats, no payout button."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    other_user = __user(
        external_id="2",
        username="john",
        telegram="john",
        referral_code="ref_john",
    )
    await user_repo.save(admin_user)
    await user_repo.save(other_user)
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            creators_count=1,
            income_by_currency={"RUB": Decimal("50.00")},
            orders_by_currency={"RUB": 2},
            available_by_currency={"RUB": Decimal("50.00")},
        )
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral @john", user=FakeUser(1, "admin", "admin")
    )

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_stats_limit=10_000,
                referral_bot_username="Bot",
            ),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert "Реферальная статистика" in text or "Referral" in text or "1" in text
    assert "50.00" in text
    mock_income.get_multicurrency_stats.assert_called_once_with(
        other_user.user_id
    )
    assert client.sent_text[0]["keyboard"] is None


@pytest.mark.asyncio
async def test_referral_command_admin_nonexistent_telegram_sends_user_not_found(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """Admin /referral @nonexistent sends user not found message."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral @nonexistent", user=FakeUser(1, "admin", "admin")
    )

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    msg = client.sent_text[0]["text"]
    assert "Пользователь не найден" in msg or "not found" in msg.lower()
    mock_income.get_multicurrency_stats.assert_not_called()


@pytest.mark.asyncio
async def test_referral_command_non_admin_with_arg_ignores_arg(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """Non-admin /referral @someone shows own stats (arg ignored)."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    alice = __user(external_id="111", username="alice", telegram="alice")
    await user_repo.save(alice)
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(creators_count=0)
    )
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral @someone_else", user=FakeUser(111, "u", "alice")
    )

    await referral_command(
        message,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(referral_stats_limit=10_000),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    mock_income.get_multicurrency_stats.assert_called_once_with(alice.user_id)
    assert "Реферальная статистика" in client.sent_text[0]["text"]


@pytest.mark.asyncio
async def test_referral_list_command_empty_sends_no_referrals_message(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list_command with no referrals sends empty message."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(__user(external_id="789", username="carol"))
    user_role_service = UserRoleService(user_repo=user_repo)
    binding_repo = InMemoryUserReferralBindingRepository()
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list", user=FakeUser(789, "u", "carol")
    )

    await referral_list_command(
        message,
        user_role_service=user_role_service,
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=MagicMock(spec=ReferralIncomeService),
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    assert (
        "нет приведённых" in client.sent_text[0]["text"]
        or "no referred" in client.sent_text[0]["text"].lower()
    )


@pytest.mark.asyncio
async def test_referral_list_command_with_one_referral_sends_page(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referal_list with one referral sends page with name and orders count."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="999", username="referrer")
    referred = User(
        user_id=uuid4(),
        telegram_id="refd",
        messenger_type=MessengerType.TELEGRAM,
        username="referred_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(referrer)
    await user_repo.save(referred)

    binding_repo = InMemoryUserReferralBindingRepository()
    await binding_repo.save(
        UserReferralBinding(
            referrer_user_id=referrer.user_id,
            referred_user_id=referred.user_id,
            created_at=datetime.now(timezone.utc),
        )
    )

    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        return_value={referred.user_id: 2}
    )

    pending_repo = InMemoryUserReferralPendingRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list", user=FakeUser(999, "u", "referrer")
    )

    await referral_list_command(
        message,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    assert (
        "рефералы" in client.sent_text[0]["text"]
        or "referral" in client.sent_text[0]["text"].lower()
    )
    assert "referred_user" in client.sent_text[0]["text"]
    assert "выполнено заказов: 2" in client.sent_text[0]["text"]
    assert "Не заполнили профиль креатора" in client.sent_text[0]["text"]
    assert "Нет рефералов без профиля" in client.sent_text[0]["text"]


@pytest.mark.asyncio
async def test_referral_list_pagination_callback_edits_message(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list_pagination_callback edits message with page and keys."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="12345", username="pager_user")
    await user_repo.save(referrer)
    binding_repo = InMemoryUserReferralBindingRepository()
    for i in range(11):
        referred = User(
            user_id=uuid4(),
            telegram_id=f"ref{i}",
            messenger_type=MessengerType.TELEGRAM,
            username=f"referred_{i}",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
        await user_repo.save(referred)
        await binding_repo.save(
            UserReferralBinding(
                referrer_user_id=referrer.user_id,
                referred_user_id=referred.user_id,
                created_at=datetime.now(timezone.utc),
            )
        )

    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_LIST_CALLBACK_PREFIX}2",
        user=FakeUser(12345, "u", "pager_user"),
        callback_id="pag_cb",
        message=FakeMessage(
            text="",
            user=FakeUser(12345, "u", "pager_user"),
            message_id=100,
        ),
    )

    await referral_list_pagination_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.edited_text) == 1
    ed_text = client.edited_text[0]["text"]
    assert "страница 2/2" in ed_text or "page 2/2" in ed_text.lower()
    assert client.edited_text[0]["keyboard"] is not None
    assert len(client.answered_callbacks) == 1


@pytest.mark.asyncio
async def test_referral_list_pagination_callback_with_uuid_admin_ok(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """Admin callback with referral_list:page:user_id shows that user's page."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    referrer = __user(external_id="2", username="john", telegram="john")
    await user_repo.save(admin_user)
    await user_repo.save(referrer)
    binding_repo = InMemoryUserReferralBindingRepository()
    for i in range(11):
        referred = User(
            user_id=uuid4(),
            telegram_id=f"r{i}",
            messenger_type=MessengerType.TELEGRAM,
            username=f"u{i}",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
        await user_repo.save(referred)
        await binding_repo.save(
            UserReferralBinding(
                referrer_user_id=referrer.user_id,
                referred_user_id=referred.user_id,
                created_at=datetime.now(timezone.utc),
            )
        )
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_LIST_CALLBACK_PREFIX}2:{referrer.user_id}",
        user=FakeUser(1, "admin", "admin"),
        callback_id="cb",
        message=FakeMessage(
            text="", user=FakeUser(1, "admin", "admin"), message_id=1
        ),
    )

    await referral_list_pagination_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.edited_text) == 1
    assert (
        "страница 2/2" in client.edited_text[0]["text"]
        or "page 2/2" in client.edited_text[0]["text"].lower()
    )
    assert len(client.answered_callbacks) == 1


@pytest.mark.asyncio
async def test_referral_list_pagination_callback_with_uuid_non_admin_denied(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """Non-admin callback with referral_list:page:user_id gets access denied."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    regular = __user(external_id="99", username="regular", telegram="regular")
    other = __user(external_id="88", username="other", telegram="other")
    await user_repo.save(regular)
    await user_repo.save(other)
    binding_repo = InMemoryUserReferralBindingRepository()
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_LIST_CALLBACK_PREFIX}1:{other.user_id}",
        user=FakeUser(99, "u", "regular"),
        callback_id="cb",
        message=FakeMessage(
            text="", user=FakeUser(99, "u", "regular"), message_id=1
        ),
    )

    await referral_list_pagination_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.edited_text) == 0
    assert len(client.answered_callbacks) == 1
    alert_text = client.answered_callbacks[0]["text"]
    assert "Доступ запрещён" in alert_text or "Access denied" in alert_text


@pytest.mark.asyncio
async def test_referral_list_command_only_pending_shows_block2_with_names(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list with only pending shows block 2 with usernames."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralPending
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="888", username="manager")
    pending_user = User(
        user_id=uuid4(),
        telegram_id="pend1",
        messenger_type=MessengerType.TELEGRAM,
        username="pending_blogger",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
        telegram="pending_blogger",
    )
    await user_repo.save(referrer)
    await user_repo.save(pending_user)

    binding_repo = InMemoryUserReferralBindingRepository()
    pending_repo = InMemoryUserReferralPendingRepository()
    await pending_repo.save(
        UserReferralPending(
            user_id=pending_user.user_id,
            referrer_user_id=referrer.user_id,
            created_at=datetime.now(timezone.utc),
        )
    )

    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list", user=FakeUser(888, "u", "manager")
    )

    await referral_list_command(
        message,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert (
        "Ваши рефералы: пока никого" in text
        or "referrals: none" in text.lower()
    )
    assert (
        "Не заполнили профиль креатора" in text
        or "creator profile" in text.lower()
    )
    assert "pending_blogger" in text or "@pending_blogger" in text


@pytest.mark.asyncio
async def test_referral_list_command_both_bindings_and_pending_shows_two_blocks(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list with bindings and pending shows both blocks filled."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import (
        User,
        UserReferralBinding,
        UserReferralPending,
    )
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="777", username="manager2")
    referred = User(
        user_id=uuid4(),
        telegram_id="refd2",
        messenger_type=MessengerType.TELEGRAM,
        username="referred_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    pending_user = User(
        user_id=uuid4(),
        telegram_id="pend2",
        messenger_type=MessengerType.TELEGRAM,
        username="pending_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
    )
    await user_repo.save(referrer)
    await user_repo.save(referred)
    await user_repo.save(pending_user)

    binding_repo = InMemoryUserReferralBindingRepository()
    await binding_repo.save(
        UserReferralBinding(
            referrer_user_id=referrer.user_id,
            referred_user_id=referred.user_id,
            created_at=datetime.now(timezone.utc),
        )
    )
    pending_repo = InMemoryUserReferralPendingRepository()
    await pending_repo.save(
        UserReferralPending(
            user_id=pending_user.user_id,
            referrer_user_id=referrer.user_id,
            created_at=datetime.now(timezone.utc),
        )
    )

    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list", user=FakeUser(777, "u", "manager2")
    )

    await referral_list_command(
        message,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert ("Ваши рефералы" in text or "referral" in text.lower()) and (
        "страница" in text or "page" in text.lower()
    )
    assert "referred_user" in text
    assert "Не заполнили профиль креатора" in text
    assert "pending_user" in text


@pytest.mark.asyncio
async def test_referral_list_command_user_not_found_sends_message(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list when user not in repo sends user not found."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    user_role_service = UserRoleService(user_repo=user_repo)
    binding_repo = InMemoryUserReferralBindingRepository()
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list", user=FakeUser(99999, "u", "unknown")
    )

    await referral_list_command(
        message,
        user_role_service=user_role_service,
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=MagicMock(spec=ReferralIncomeService),
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    msg = client.sent_text[0]["text"]
    assert (
        "Пользователь не найден" in msg
        or "Профиль не найден" in msg
        or "not found" in msg.lower()
        or "profile" in msg.lower()
    )


@pytest.mark.asyncio
async def test_referral_list_command_admin_sees_another_user_list(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """Admin /referral_list @username sees that user list; callback has uuid."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    john = __user(external_id="2", username="john", telegram="john")
    await user_repo.save(admin_user)
    await user_repo.save(john)
    binding_repo = InMemoryUserReferralBindingRepository()
    for i in range(11):
        referred = User(
            user_id=uuid4(),
            telegram_id=f"refd{i}",
            messenger_type=MessengerType.TELEGRAM,
            username=f"referred_{i}",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
        await user_repo.save(referred)
        await binding_repo.save(
            UserReferralBinding(
                referrer_user_id=john.user_id,
                referred_user_id=referred.user_id,
                created_at=datetime.now(timezone.utc),
            )
        )
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="/referral_list @john", user=FakeUser(1, "admin", "admin")
    )

    await referral_list_command(
        message,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    text = client.sent_text[0]["text"]
    assert ("рефералы" in text or "referral" in text.lower()) and (
        "страница" in text or "page" in text.lower()
    )
    keyboard = client.sent_text[0].get("keyboard")
    assert keyboard is not None
    callback_datas = []
    for row in getattr(keyboard, "rows", []) or []:
        for btn in row:
            cd = getattr(btn, "callback_data", None)
            if cd:
                callback_datas.append(cd)
    assert any(str(john.user_id) in cd for cd in callback_datas), callback_datas


@pytest.mark.asyncio
async def test_referral_list_pagination_callback_invalid_page_uses_one(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list callback with non-numeric data uses page 1."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="555", username="ref")
    await user_repo.save(referrer)
    binding_repo = InMemoryUserReferralBindingRepository()
    for i in range(3):
        u = User(
            user_id=uuid4(),
            telegram_id=f"x{i}",
            messenger_type=MessengerType.TELEGRAM,
            username=f"u{i}",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
        await user_repo.save(u)
        await binding_repo.save(
            UserReferralBinding(
                referrer_user_id=referrer.user_id,
                referred_user_id=u.user_id,
                created_at=datetime.now(timezone.utc),
            )
        )
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_LIST_CALLBACK_PREFIX}abc",
        user=FakeUser(555, "u", "ref"),
        callback_id="cb",
        message=FakeMessage(
            text="", user=FakeUser(555, "u", "ref"), message_id=1
        ),
    )

    await referral_list_pagination_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.edited_text) == 1
    ed = client.edited_text[0]["text"]
    assert "страница 1/1" in ed or "page 1/1" in ed.lower()


@pytest.mark.asyncio
async def test_referral_list_command_page1_shows_forward_button(
    user_repo: InMemoryUserRepository,
    config,
    bot_texts_service,
) -> None:
    """referral_list page 1 with multiple pages shows Вперёд button."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.domain.entities import User, UserReferralBinding
    from ugc_bot.domain.enums import MessengerType, UserStatus
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    referrer = __user(external_id="444", username="mgr")
    await user_repo.save(referrer)
    binding_repo = InMemoryUserReferralBindingRepository()
    for i in range(11):
        u = User(
            user_id=uuid4(),
            telegram_id=f"y{i}",
            messenger_type=MessengerType.TELEGRAM,
            username=f"u{i}",
            status=UserStatus.ACTIVE,
            issue_count=0,
            created_at=datetime.now(timezone.utc),
        )
        await user_repo.save(u)
        await binding_repo.save(
            UserReferralBinding(
                referrer_user_id=referrer.user_id,
                referred_user_id=u.user_id,
                created_at=datetime.now(timezone.utc),
            )
        )
    pending_repo = InMemoryUserReferralPendingRepository()
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.count_completed_orders_by_user_ids = AsyncMock(
        side_effect=lambda user_ids, **kw: {uid: 0 for uid in user_ids}
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()
    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(text="/referral_list", user=FakeUser(444, "u", "mgr"))

    await referral_list_command(
        message,
        user_role_service=UserRoleService(user_repo=user_repo),
        user_referral_binding_repo=binding_repo,
        user_referral_pending_repo=pending_repo,
        user_repo=user_repo,
        referral_income_service=mock_income,
        transaction_manager=mock_tm,
        config=config,
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.sent_text) == 1
    keyboard = client.sent_text[0].get("keyboard")
    assert keyboard is not None
    forward_texts = [
        btn.text for row in keyboard.rows for btn in row if btn.text == "Вперёд"
    ]
    assert len(forward_texts) == 1


def test_transferred_credit_is_visible_without_another_withdrawal():
    from ugc_bot.bot.telegram.handlers.referral import (
        _build_mc_payout_keyboard,
        _build_mc_stats_text,
    )

    stats = _mc_stats(
        income_by_currency={"RUB": Decimal("100")},
        paid_by_currency={"RUB": Decimal("20")},
        available_by_currency={"RUB": Decimal("0")},
    )
    stats.transferred_rub = Decimal("80")
    text = _build_mc_stats_text(
        stats, {}, {"lbl_referral_transferred": "Wallet {amount}"}
    )
    assert "Wallet 80.00" in text
    assert "Paid: 20.00" in text
    assert _build_mc_payout_keyboard(stats, {}, "Withdraw {amount}") is None


def _mc_stats(
    *,
    creators_count: int = 0,
    income_by_currency: dict[str, Decimal] | None = None,
    orders_by_currency: dict[str, int] | None = None,
    paid_by_currency: dict[str, Decimal] | None = None,
    pending_by_currency: dict[str, Decimal] | None = None,
    available_by_currency: dict[str, Decimal] | None = None,
    has_request_today_by_currency: dict[str, bool] | None = None,
) -> MultiCurrencyReferralStats:
    """Build minimal MultiCurrencyReferralStats for tests."""
    return MultiCurrencyReferralStats(
        creators_count=creators_count,
        income_by_currency=income_by_currency or {},
        orders_by_currency=orders_by_currency or {},
        paid_by_currency=paid_by_currency or {},
        pending_by_currency=pending_by_currency or {},
        available_by_currency=available_by_currency or {},
        has_request_today_by_currency=has_request_today_by_currency or {},
    )


def __fake_tx():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _tx():
        yield object()

    return _tx()


def __user(
    *,
    external_id: str,
    username: str,
    referral_code: str | None = None,
    admin: bool = False,
    telegram: str | None = None,
):
    """Build minimal User for tests."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from ugc_bot.domain.entities import User
    from ugc_bot.domain.enums import MessengerType, UserStatus

    return User(
        user_id=uuid4(),
        telegram_id=external_id,
        messenger_type=MessengerType.TELEGRAM,
        username=username,
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
        referral_code=referral_code,
        admin=admin,
        telegram=telegram,
    )


# ---------------------------------------------------------------------------
# Tests for helper functions
# ---------------------------------------------------------------------------


def test_build_mc_stats_text_two_currencies_paid_and_pending() -> None:
    """_build_mc_stats_text formats income lines, paid, and pending."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_stats_text

    mc = _mc_stats(
        creators_count=3,
        income_by_currency={
            "RUB": Decimal("1000.00"),
            "USD": Decimal("20.00"),
        },
        orders_by_currency={"RUB": 5, "USD": 2},
        paid_by_currency={"RUB": Decimal("200.00")},
        pending_by_currency={"USD": Decimal("10.00")},
    )
    symbols = {"RUB": "₽", "USD": "$"}
    texts = {
        "lbl_referral_stats": "Stats",
        "lbl_referral_creators": "Creators",
        "lbl_referral_income_line": "• {amount} {symbol} ({count} orders)",
        "lbl_referral_paid_currency": "Paid: {amount} {symbol}",
        "lbl_referral_pending_currency": "Pending: {amount} {symbol}",
    }

    result = _build_mc_stats_text(mc, symbols, texts)

    assert "Stats" in result
    assert "Creators: 3" in result
    assert "1000.00 ₽ (5 orders)" in result
    assert "20.00 $ (2 orders)" in result
    assert "Paid: 200.00 ₽" in result
    assert "Pending: 10.00 $" in result


def test_build_mc_stats_text_includes_approx_line() -> None:
    """_build_mc_stats_text appends approx_line when provided."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_stats_text

    mc = _mc_stats(creators_count=1)
    result = _build_mc_stats_text(mc, {}, {}, approx_line="≈ 500.00 ₽")

    assert "≈ 500.00 ₽" in result


def test_build_mc_stats_text_no_approx_when_empty() -> None:
    """_build_mc_stats_text omits approx line when empty string."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_stats_text

    mc = _mc_stats(creators_count=0)
    result = _build_mc_stats_text(mc, {}, {}, approx_line="")

    assert "≈" not in result


@pytest.mark.asyncio
async def test_build_approx_line_no_exchange_service_returns_empty() -> None:
    """_build_approx_line returns '' when exchange_rate_service is None."""
    from ugc_bot.bot.telegram.handlers.referral import _build_approx_line

    mc = _mc_stats(available_by_currency={"RUB": Decimal("100.00")})
    user = __user(external_id="1", username="u")
    result = await _build_approx_line(mc, user, None, None, {}, {})

    assert result == ""


@pytest.mark.asyncio
async def test_build_approx_line_empty_available_returns_empty() -> None:
    """_build_approx_line returns '' when available_by_currency is empty."""
    from unittest.mock import MagicMock

    from ugc_bot.bot.telegram.handlers.referral import _build_approx_line

    mc = _mc_stats(available_by_currency={})
    user = __user(external_id="1", username="u")
    mock_svc = MagicMock()
    result = await _build_approx_line(mc, user, None, mock_svc, {}, {})

    assert result == ""


@pytest.mark.asyncio
async def test_build_approx_line_convert_returns_value() -> None:
    """_build_approx_line returns formatted string from convert_many."""
    from unittest.mock import AsyncMock, MagicMock

    from ugc_bot.bot.telegram.handlers.referral import _build_approx_line

    mc = _mc_stats(available_by_currency={"USD": Decimal("20.00")})
    user = __user(external_id="1", username="u")
    mock_svc = MagicMock()
    mock_svc.convert_many = AsyncMock(return_value=Decimal("1800.00"))
    symbols = {"RUB": "₽"}
    texts = {
        "lbl_referral_approx_total": "≈ {amount} {symbol} (approx)",
    }

    result = await _build_approx_line(mc, user, None, mock_svc, symbols, texts)

    assert result == "≈ 1800.00 ₽ (approx)"


@pytest.mark.asyncio
async def test_build_approx_line_convert_returns_none() -> None:
    """_build_approx_line returns '' when convert_many returns None."""
    from unittest.mock import AsyncMock, MagicMock

    from ugc_bot.bot.telegram.handlers.referral import _build_approx_line

    mc = _mc_stats(available_by_currency={"USD": Decimal("20.00")})
    user = __user(external_id="1", username="u")
    mock_svc = MagicMock()
    mock_svc.convert_many = AsyncMock(return_value=None)

    result = await _build_approx_line(mc, user, None, mock_svc, {}, {})

    assert result == ""


def test_build_mc_payout_keyboard_with_available_currencies() -> None:
    """_build_mc_payout_keyboard returns keyboard with payout buttons."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_payout_keyboard

    mc = _mc_stats(
        available_by_currency={
            "RUB": Decimal("500.00"),
            "USD": Decimal("10.00"),
        },
    )
    symbols = {"RUB": "₽", "USD": "$"}
    btn_tpl = "Withdraw {amount} {symbol}"

    keyboard = _build_mc_payout_keyboard(mc, symbols, btn_tpl)

    assert keyboard is not None
    all_texts = [btn.text for row in keyboard.rows for btn in row]
    assert any("500.00 ₽" in t for t in all_texts)
    assert any("10.00 $" in t for t in all_texts)


def test_build_mc_payout_keyboard_hides_currency_with_today_request() -> None:
    """_build_mc_payout_keyboard omits button when has_request_today."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_payout_keyboard

    mc = _mc_stats(
        available_by_currency={
            "RUB": Decimal("500.00"),
            "USD": Decimal("10.00"),
        },
        has_request_today_by_currency={"RUB": True},
    )
    symbols = {"RUB": "₽", "USD": "$"}
    btn_tpl = "Withdraw {amount} {symbol}"

    keyboard = _build_mc_payout_keyboard(mc, symbols, btn_tpl)

    assert keyboard is not None
    all_texts = [btn.text for row in keyboard.rows for btn in row]
    assert not any("₽" in t for t in all_texts)
    assert any("10.00 $" in t for t in all_texts)


def test_build_mc_payout_keyboard_returns_none_when_all_hidden() -> None:
    """_build_mc_payout_keyboard returns None when no buttons remain."""
    from ugc_bot.bot.telegram.handlers.referral import _build_mc_payout_keyboard

    mc = _mc_stats(
        available_by_currency={"RUB": Decimal("500.00")},
        has_request_today_by_currency={"RUB": True},
    )

    keyboard = _build_mc_payout_keyboard(mc, {"RUB": "₽"}, "{amount} {symbol}")

    assert keyboard is None


@pytest.mark.asyncio
async def test_build_currency_symbols_none_repo_returns_empty() -> None:
    """_build_currency_symbols returns {} when country_repo is None."""
    from ugc_bot.bot.telegram.handlers.referral import _build_currency_symbols

    result = await _build_currency_symbols(None)

    assert result == {}


@pytest.mark.asyncio
async def test_build_currency_symbols_maps_code_to_symbol() -> None:
    """_build_currency_symbols maps currency_code to currency_symbol."""
    from ugc_bot.bot.telegram.handlers.referral import _build_currency_symbols
    from ugc_bot.domain.entities import Country
    from ugc_bot.infrastructure.memory_repositories import (
        InMemoryCountryRepository,
    )

    repo = InMemoryCountryRepository(
        countries={
            "RU": Country(
                code="RU",
                name_native="Россия",
                currency_code="RUB",
                currency_symbol="₽",
            ),
            "US": Country(
                code="US",
                name_native="United States",
                currency_code="USD",
                currency_symbol="$",
            ),
        }
    )

    result = await _build_currency_symbols(repo)

    assert result == {"RUB": "₽", "USD": "$"}


def test_parse_telegram_arg_none_text() -> None:
    """None text returns None."""
    from ugc_bot.bot.telegram.handlers.referral import (
        _parse_telegram_arg_from_command,
    )

    assert _parse_telegram_arg_from_command(None, "/ref") is None
    assert _parse_telegram_arg_from_command("", "/ref") is None


@pytest.mark.asyncio
async def test_resolve_target_non_admin() -> None:
    """Non-admin user always gets themselves back."""
    from ugc_bot.bot.telegram.handlers.referral import (
        _resolve_referral_target_user,
    )
    from ugc_bot.domain.entities import User
    from ugc_bot.domain.enums import MessengerType, UserStatus

    user = User(
        user_id=uuid4(),
        telegram_id="123",
        messenger_type=MessengerType.TELEGRAM,
        username="test",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
        admin=False,
    )
    result = await _resolve_referral_target_user(
        current_user=user,
        telegram_arg="@someone",
        user_role_service=AsyncMock(),
        messenger_client=AsyncMock(),
        chat_id="123",
    )
    assert result is user


@pytest.mark.asyncio
async def test_resolve_target_admin_no_arg() -> None:
    """Admin without telegram_arg gets themselves back."""
    from ugc_bot.bot.telegram.handlers.referral import (
        _resolve_referral_target_user,
    )
    from ugc_bot.domain.entities import User
    from ugc_bot.domain.enums import MessengerType, UserStatus

    user = User(
        user_id=uuid4(),
        telegram_id="456",
        messenger_type=MessengerType.TELEGRAM,
        username="admin_user",
        status=UserStatus.ACTIVE,
        issue_count=0,
        created_at=datetime.now(timezone.utc),
        admin=True,
    )
    result = await _resolve_referral_target_user(
        current_user=user,
        telegram_arg=None,
        user_role_service=AsyncMock(),
        messenger_client=AsyncMock(),
        chat_id="456",
    )
    assert result is user


@pytest.mark.asyncio
async def test_payout_button_callback_dispute_is_not_a_success(
    user_repo: InMemoryUserRepository,
    bot_texts_service,
) -> None:
    """payout_button_callback creates PayoutRequest and answers callback."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    await user_repo.save(
        __user(external_id="456", username="bob"),
    )
    user_role_service = UserRoleService(user_repo=user_repo)
    mock_income = MagicMock(spec=ReferralIncomeService)
    mock_income.get_multicurrency_stats = AsyncMock(
        return_value=_mc_stats(
            available_by_currency={"RUB": Decimal("300.50")},
        )
    )
    mock_payout_repo = MagicMock()
    from ugc_bot.application.errors import LegacyPayoutBlockedError

    mock_payout_repo.save = AsyncMock(
        side_effect=LegacyPayoutBlockedError("dispute")
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    callback = FakeCallback(
        data=f"{REFERRAL_PAYOUT_CALLBACK}:RUB",
        user=FakeUser(456, "u", "bob"),
        callback_id="cb1",
    )

    await payout_button_callback(
        callback,
        user_role_service=user_role_service,
        referral_income_service=mock_income,
        payout_request_repo=mock_payout_repo,
        transaction_manager=mock_tm,
        config=MagicMock(
            spec=AppConfig,
            referral=MagicMock(
                referral_support_chat_id="support_chat",
                referral_stats_limit=10_000,
            ),
            admin=MagicMock(admin_base_url=""),
            market=MagicMock(currency_symbol="₽", default_locale="ru"),
        ),
        bot_texts_service=bot_texts_service,
        messenger_client=client,
        event_adapter=adapter,
    )

    mock_payout_repo.save.assert_awaited_once()
    assert len(client.sent_text) == 0
    assert any(
        "спор" in answer.get("text", "").lower()
        for answer in client.answered_callbacks
    )
    assert not any(
        "отправлен" in answer.get("text", "").lower()
        for answer in client.answered_callbacks
    )


@pytest.mark.asyncio
async def test_payout_paid_callback_dispute_preserves_pending_request(
    user_repo: InMemoryUserRepository,
    monkeypatch,
) -> None:
    """Admin clicks 'Выплачено'; payout request status becomes PAID."""
    from tests.helpers.fakes import FakeMessengerClient
    from ugc_bot.infrastructure.messenger.telegram.adapter import (
        TelegramEventAdapter,
    )

    request_id = uuid4()
    admin_user = __user(
        external_id="1", username="admin", admin=True, telegram="admin"
    )
    await user_repo.save(admin_user)
    payout_repo = InMemoryPayoutRequestRepository()
    await payout_repo.save(
        PayoutRequest(
            request_id=request_id,
            user_id=admin_user.user_id,
            requested_at=datetime.now(timezone.utc),
            status=PayoutRequestStatus.PENDING,
            amount=Decimal("100.50"),
        )
    )
    mock_tm = MagicMock()
    mock_tm.transaction = lambda: __fake_tx()

    client = FakeMessengerClient()
    adapter = TelegramEventAdapter()
    message = FakeMessage(
        text="", user=FakeUser(1, "admin", "admin"), message_id=42
    )
    callback = FakeCallback(
        data=f"{PAYOUT_PAID_CALLBACK_PREFIX}{request_id}",
        user=FakeUser(1, "admin", "admin"),
        message=message,
        callback_id="cb_paid",
    )

    from ugc_bot.application.errors import LegacyPayoutBlockedError

    monkeypatch.setattr(
        InMemoryPayoutRequestRepository,
        "update_status",
        AsyncMock(side_effect=LegacyPayoutBlockedError("dispute")),
    )
    await payout_paid_callback(
        callback,
        user_role_service=UserRoleService(user_repo=user_repo),
        payout_request_repo=payout_repo,
        transaction_manager=mock_tm,
        messenger_client=client,
        event_adapter=adapter,
    )

    assert len(client.answered_callbacks) == 1
    assert "спор" in client.answered_callbacks[0]["text"].lower()
    updated = await payout_repo.get_by_id(request_id)
    assert updated is not None
    assert updated.status == PayoutRequestStatus.PENDING
