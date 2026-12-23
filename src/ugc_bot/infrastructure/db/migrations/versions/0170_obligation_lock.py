"""Lock an existing obligation without granting UPDATE to the application."""

from alembic import op

revision = "0170_obligation_lock"
down_revision = "0169_referral_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Bind the relation at definition time in the migrated schema. No dynamic
    # SQL or caller-controlled search path runs with the owner's permissions.
    op.execute(
        """
        CREATE FUNCTION lock_payout_obligation(uuid) RETURNS uuid
        LANGUAGE SQL VOLATILE STRICT SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        BEGIN ATOMIC
            SELECT id FROM financial_obligations WHERE id = $1 FOR UPDATE;
        END
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION lock_payout_obligation(uuid) FROM PUBLIC"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION lock_payout_obligation(uuid)")
