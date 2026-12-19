"""Response intake is independent of payment and work completion."""

from datetime import datetime, timedelta, timezone

from ugc_bot.domain.enums import OrderStatus

RESERVE_WINDOW = timedelta(hours=72)


def intake_open(
    status: str,
    dispatch_stopped: bool,
    reserve_until: datetime | None,
    *,
    now: datetime | None = None,
) -> bool:
    if dispatch_stopped or status not in (
        OrderStatus.ACTIVE,
        OrderStatus.CLOSED,
    ):
        return False
    if reserve_until is None:
        return status == OrderStatus.ACTIVE
    at = now or datetime.now(timezone.utc)
    return at < reserve_until.replace(
        tzinfo=reserve_until.tzinfo or timezone.utc
    )


def roster_open(order, *, now: datetime | None = None) -> bool:
    """Admission follows the order lifecycle, including the reserve window."""
    return intake_open(
        order.status, order.dispatch_stopped, order.offer_reserve_until, now=now
    )


def direct_roster(order) -> bool:
    """Paid positions are allocated only by the financial selection service."""
    return order.complimentary or order.financial_version is None


def reserve_deadline(order, now: datetime) -> datetime:
    """The first full roster starts the window. Transfers never extend it."""
    return order.offer_reserve_until or now + RESERVE_WINDOW


def reserve_notice(reserve_until: datetime, locale: str = "ru") -> str:
    deadline = reserve_until.replace(
        tzinfo=reserve_until.tzinfo or timezone.utc
    ).astimezone(timezone(timedelta(hours=3)))
    stamp = deadline.strftime("%d.%m.%Y %H:%M")
    if locale.lower().split("-", 1)[0] == "ru":
        return (
            "Основной состав набран. Принимаем заявки в резерв до "
            f"{stamp} МСК. Участие не гарантировано."
        )
    return (
        "The main selection is full. Reserve applications are accepted until "
        f"{stamp} (UTC+3). Participation is not guaranteed."
    )
