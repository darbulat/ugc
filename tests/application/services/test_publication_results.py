"""Publication link validation and the agreed order terms."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ugc_bot.domain.enums import OrderType
from ugc_bot.domain.publication_results import (
    creator_result_deadline,
    publication_url,
    stored_result_deadline,
    uses_publication_results,
    validate_result_days,
)


@pytest.mark.parametrize("days", [3, 7, 14])
def test_intake_deadline_is_shown_only_for_publication_orders(days):
    validate_result_days(days)
    deadline = stored_result_deadline(days)
    for kind in (OrderType.STORIES, OrderType.UGC_PLUS_PLACEMENT):
        assert creator_result_deadline(kind, deadline) == (
            f"До {days} дней после передачи контакта заказчику"
        )
        assert creator_result_deadline(kind, deadline, ru=False) == (
            f"Within {days} days of sharing your contact with the client"
        )
    assert creator_result_deadline(OrderType.UGC_ONLY, deadline) is None


def test_creator_deadline_does_not_expose_private_intake_notes():
    note = stored_result_deadline(7) + " / private client instructions"
    assert creator_result_deadline(OrderType.STORIES, note) is None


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
