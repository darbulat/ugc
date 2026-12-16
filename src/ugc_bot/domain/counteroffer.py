"""Event recorded when a creator submits a price for an offer."""

import re
from decimal import Decimal

COUNTEROFFER_SUBMITTED = "order.counteroffer_submitted"


def parse_counteroffer(
    text: str, minimum: Decimal, maximum: Decimal
) -> Decimal | None:
    """Accept an unambiguous cash amount, including grouped ruble amounts."""
    raw = text.strip().removesuffix("₽").strip()
    if not re.fullmatch(
        r"(?:[0-9]+|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)(?:[.,][0-9]{1,2})?",
        raw,
    ):
        return None
    amount = Decimal("".join(raw.split()).replace(",", "."))
    return amount if minimum < amount <= maximum else None
