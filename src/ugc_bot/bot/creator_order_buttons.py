"""Navigation from Telegram offers and the creator's order history."""

from uuid import UUID

from ugc_bot.application.messenger.dto import Button


def creator_order_button(
    order_id: UUID,
    locale: str,
    *,
    page: int = 1,
    from_offer: bool = False,
    number: int | None = None,
) -> Button:
    label = "Открыть заказ" if locale.startswith("ru") else "Open order"
    if number is not None:
        label += f" № {number}"
    action = "entry" if from_offer else "card"
    return Button(label, callback_data=f"cw:{action}:{order_id.hex}:{page}:0")
