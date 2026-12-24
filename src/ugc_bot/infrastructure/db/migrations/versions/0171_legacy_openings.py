"""Allow separately authorized opening balances. No automatic money import."""

from alembic import op

from ugc_bot.infrastructure.db.legacy_opening_schema import (
    GUARDS,
    KINDS,
    SCOPE,
    SCOPE_CHECK,
    TABLE,
    columns,
)

revision = "0171_legacy_openings"
down_revision = "0170_obligation_lock"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='3s'")
    op.create_table(TABLE, *columns())
    changes = ", ".join(f"ALTER COLUMN {k} DROP NOT NULL" for k in SCOPE)
    op.execute(f"""
        ALTER TABLE financial_obligations {changes},
        DROP CONSTRAINT ck_obligation_kind,
        ADD CONSTRAINT ck_obligation_kind CHECK ({SCOPE_CHECK})
    """)
    for ddl in GUARDS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("LOCK TABLE legacy_balance_transfers IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM legacy_balance_transfers) THEN
            RAISE EXCEPTION 'opening_balance_history_present';
          END IF;
        END $$
    """)
    op.execute("DROP TRIGGER legacy_balance_guard ON payout_requests")
    op.execute("DROP FUNCTION protect_transferred_balance()")
    op.execute("DROP TRIGGER opening_authority ON financial_obligations")
    op.execute("DROP FUNCTION check_legacy_opening()")
    op.execute("DROP TRIGGER ledger_obligation_scope ON financial_obligations")
    op.execute(
        "CREATE TRIGGER ledger_obligation_scope BEFORE INSERT ON "
        "financial_obligations FOR EACH ROW "
        "EXECUTE FUNCTION ledger_check_obligation_scope()"
    )
    changes = ", ".join(f"ALTER COLUMN {k} SET NOT NULL" for k in SCOPE)
    op.execute(f"""
        ALTER TABLE financial_obligations {changes},
        DROP CONSTRAINT ck_obligation_kind,
        ADD CONSTRAINT ck_obligation_kind CHECK (kind IN ({KINDS}))
    """)
    op.execute("DROP TABLE legacy_balance_transfers")
