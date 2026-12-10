"""Publication link validation and the agreed order terms."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ugc_bot.domain.enums import OrderType
from ugc_bot.domain.publication_results import (
    publication_deadline,
    publication_url,
    uses_publication_results,
    validate_result_days,
)


@pytest.mark.parametrize("days", [3, 7, 14])
def test_valid_deadline_is_end_of_moscow_calendar_day(days):
    at = datetime(2026, 12, 3, 22, tzinfo=timezone.utc)
    validate_result_days(days)
    result = publication_deadline(at, days)
    assert result.date().day == 4 + days
    assert result.hour == 23
    assert result.utcoffset() == timedelta(hours=3)


@pytest.mark.parametrize("days", [True, 1, 21, "7"])
def test_deadline_rejects_non_options(days):
    with pytest.raises(ValueError, match="invalid_result_days"):
        validate_result_days(days)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test",
        "https://name@example.test",
        "https://bad\\url.test",
        "https://example.test/\nnext",
        "file:///test",
    ],
)
def test_rejects_non_publication_urls(url):
    with pytest.raises(ValueError, match="invalid_publication_url"):
        publication_url(url)


@pytest.mark.parametrize(
    "kind,enabled",
    [
        (OrderType.STORIES, True),
        (OrderType.UGC_PLUS_PLACEMENT, True),
        (OrderType.UGC_ONLY, False),
    ],
)
def test_deadline_step_uses_order_format(kind, enabled):
    from ugc_bot.bot.telegram.handlers.order_creation import _deadline_values

    assert uses_publication_results(kind) == enabled
    data = {"canonical_intake": True, "order_type": kind}
    assert _deadline_values(data, 7, "preview") == (
        {"result_days": 7, "deadlines": None}
        if enabled
        else {"deadlines": "preview"}
    )


@pytest.mark.parametrize(
    ("card", "expected"),
    [
        (
            {"title": "  Завтраки в кафе  ", "task": "Снимите меню"},
            "Завтраки в кафе",
        ),
        ({"task": "Снимите меню", "brand": "Мята"}, "Снимите меню"),
        ({"brand": "Мята"}, "Сторис · Мята"),
        ({"client_contact": "@private_brand"}, "Сторис"),
    ],
)
def test_title_uses_only_public_offer_fields(card, expected):
    from ugc_bot.domain.publication_results import publication_title

    assert publication_title(card, OrderType.STORIES) == expected


@pytest.mark.parametrize(
    ("name", "instagram", "expected"),
    [
        (
            "Анна",
            "https://www.instagram.com/anna.food/",
            "Анна · Instagram @anna.food",
        ),
        ("@ANNA.FOOD", "anna.food", "Instagram @anna.food"),
        ("", "anna.food", "Instagram @anna.food"),
        ("Анна", None, "Анна"),
        ("Анна", "https://example.test/anna.food", "Анна"),
    ],
)
def test_author_uses_shared_identity_once(name, instagram, expected):
    from ugc_bot.domain.publication_results import publication_author

    assert (
        publication_author(
            dict(creator_name=name, creator_instagram=instagram, ordinal=2)
        )
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [3, 7, 14])
async def test_max_deadline_buttons_save_days_for_publication(days):
    from ugc_bot.bot.max.handlers.order_creation import (
        CALLBACK_ORDER_DEADLINES_PREFIX,
        handle_deadlines_callback,
    )

    state = AsyncMock()
    state.get_data.return_value = {"order_type": "stories"}
    incoming = SimpleNamespace(
        data=CALLBACK_ORDER_DEADLINES_PREFIX + str(days),
        callback_id="select",
        chat_id="22",
    )
    await handle_deadlines_callback(
        incoming,
        {
            "order_intake_service": object(),
            "state_store": state,
            "messenger_client": AsyncMock(),
            "bot_texts_service": AsyncMock(),
        },
    )
    state.update_data.assert_awaited_once_with(result_days=days, deadlines=None)
