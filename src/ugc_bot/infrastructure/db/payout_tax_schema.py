"""Bank instructions are net. Their computed gross must equal the request."""

import sqlalchemy as sa

INTENTS = "financial_payout_intents"
REQUESTS = "financial_payout_requests"
GROSS_FK = "fk_payout_intent_gross_request"
TAX_CHECK = "ck_payout_intent_ndfl"
TAX_RULE = "ndfl_minor >= 0 AND ndfl_minor % 100 = 0"


def tax_columns():
    return (
        sa.Column(
            "ndfl_minor", sa.BigInteger, nullable=False, server_default="0"
        ),
        sa.Column(
            "gross_minor",
            sa.BigInteger,
            sa.Computed("amount_minor + ndfl_minor", persisted=True),
            nullable=False,
        ),
    )
