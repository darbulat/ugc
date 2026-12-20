"""Publication deadlines and result links for creator assignments."""

from urllib.parse import urlsplit

from ugc_bot.domain.enums import OrderType

RESULT_DAYS = (3, 7, 14)


def uses_publication_results(order_type) -> bool:
    return order_type in (OrderType.UGC_PLUS_PLACEMENT, OrderType.STORIES)


def validate_result_days(days: int | None) -> None:
    if days is not None and (type(days) is not int or days not in RESULT_DAYS):
        raise ValueError("invalid_result_days")


def stored_result_deadline(days: int) -> str:
    """Keep the original intake format readable for existing orders."""
    return f"Дней на сдачу после передачи контакта: {days}"


def creator_result_deadline(
    order_type: OrderType, deadlines: str | None, *, ru: bool = True
) -> str | None:
    """Only publish a known intake choice. Other order notes may be private."""
    if not uses_publication_results(order_type):
        return None
    for days in RESULT_DAYS:
        if deadlines == stored_result_deadline(days):
            if ru:
                return f"До {days} дней после передачи контакта заказчику"
            return f"Within {days} days of sharing your contact with the client"
    return None


def publication_url(value: str) -> str:
    value = value.strip()
    if (
        not value
        or len(value) > 2048
        or any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\"
            for c in value
        )
    ):
        raise ValueError("invalid_publication_url")
    try:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or "." not in url.hostname
            or url.username is not None
            or url.password is not None
        ):
            raise ValueError
        _ = url.port
    except ValueError:
        raise ValueError("invalid_publication_url") from None
    return value
