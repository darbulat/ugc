"""Preserve gross reservations and reconcile the actual net bank transfer."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.payout_tax_schema import (
    GROSS_FK,
    INTENTS,
    REQUESTS,
    TAX_CHECK,
    TAX_RULE,
    tax_columns,
)

revision = "0172_payout_ndfl"
down_revision = "0171_legacy_openings"
branch_labels = None
depends_on = None
SCOPE = ["request_id", "amount_minor", "currency"]


def upgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.execute("LOCK TABLE financial_payout_intents IN ACCESS EXCLUSIVE MODE")
    # PostgreSQL may have truncated the original implicit constraint name.
    (original,) = (
        fk["name"]
        for fk in sa.inspect(op.get_bind()).get_foreign_keys(INTENTS)
        if fk["referred_table"] == REQUESTS
        and fk["constrained_columns"] == SCOPE
        and fk["referred_columns"] == SCOPE
    )
    for column in tax_columns():
        op.add_column(INTENTS, column)
    op.create_check_constraint(TAX_CHECK, INTENTS, TAX_RULE)
    op.create_foreign_key(
        GROSS_FK,
        INTENTS,
        REQUESTS,
        ["request_id", "gross_minor", "currency"],
        SCOPE,
    )
    op.drop_constraint(original, INTENTS, type_="foreignkey")


def downgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.execute("LOCK TABLE financial_payout_intents IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT FROM financial_payout_intents "
            "WHERE ndfl_minor <> 0)"
        )
    ):
        raise RuntimeError("payout_ndfl_history_present")
    op.create_foreign_key(
        "fk_payout_intent_request_amount", INTENTS, REQUESTS, SCOPE, SCOPE
    )
    op.drop_constraint(GROSS_FK, INTENTS, type_="foreignkey")
    op.drop_constraint(TAX_CHECK, INTENTS, type_="check")
    op.drop_column(INTENTS, "gross_minor")
    op.drop_column(INTENTS, "ndfl_minor")
