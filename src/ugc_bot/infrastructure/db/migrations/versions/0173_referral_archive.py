"""Freeze completed pre-work-results orders without rewriting any outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "0173_referral_archive"
down_revision = "0172_payout_ndfl"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.add_column(
        "orders",
        sa.Column(
            "legacy_referrals_archived",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # Snapshot once. An active legacy order closing tomorrow stays eligible.
    op.execute("""
        UPDATE orders SET legacy_referrals_archived = true
        WHERE status = 'closed' AND financial_version IS NULL
          AND NOT work_results_enabled
    """)
    # Old replicas can still replay a stale candidate during a rolling release.
    # Skip only the ineligible insert, like the existing ON CONFLICT DO NOTHING.
    op.execute("""
        CREATE FUNCTION guard_legacy_referral_income() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM orders o
                JOIN user_referral_bindings b
                  ON b.referred_user_id = NEW.referred_user_id
                 AND b.referrer_user_id = NEW.referrer_user_id
                 AND b.created_at <= o.completed_at
                WHERE o.order_id = NEW.order_id
                  AND NOT o.legacy_referrals_archived
                  AND o.status = 'closed' AND o.financial_version IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM referral_binding_corrections c
                      WHERE c.referred_id = NEW.referred_user_id
                        AND c.corrected_at > o.completed_at
                  )
            ) THEN
                RETURN NULL;
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_legacy_referral_income
        BEFORE INSERT ON referral_income_entries
        FOR EACH ROW EXECUTE FUNCTION guard_legacy_referral_income()
    """)


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM orders WHERE legacy_referrals_archived)"
        )
    ):
        raise RuntimeError(
            "Keep the archive snapshot when rolling back the application"
        )
    op.execute(
        "DROP TRIGGER guard_legacy_referral_income ON referral_income_entries"
    )
    op.execute("DROP FUNCTION guard_legacy_referral_income()")
    op.drop_column("orders", "legacy_referrals_archived")
