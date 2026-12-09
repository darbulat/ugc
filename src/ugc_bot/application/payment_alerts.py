"""Bounded payment incident signals collected by the Loki payment rule."""

import logging
from typing import Literal
from uuid import UUID

logger = logging.getLogger(__name__)


def payment_issue(
    order_id: UUID,
    reason: Literal[
        "buyer_report",
        "invoice_failed",
        "invoice_unknown",
        "provider_unavailable",
        "invoice_canceled",
        "capture_review",
    ],
) -> None:
    logger.warning(
        "UMC payment issue order=%s reason=%s", order_id.hex[:8].upper(), reason
    )
