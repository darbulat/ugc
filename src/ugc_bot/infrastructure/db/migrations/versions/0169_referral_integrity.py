"""Protect first invites and legacy accruals without rewriting history."""

import sqlalchemy as sa
from alembic import op

revision = "0169_referral_integrity"
down_revision = "0168_work_cycles"
branch_labels = None
depends_on = None

_CHECKS = (
    ("user_referral_bindings", "ck_binding_not_self", "referred_user_id"),
    ("user_referral_pending", "ck_pending_not_self", "user_id"),
    ("referral_income_entries", "ck_income_not_self", "referred_user_id"),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # NOT VALID protects new writes but leaves historical rows untouched.
    for table, name, target in _CHECKS:
        op.create_check_constraint(
            name,
            table,
            f"referrer_user_id <> {target}",
            postgresql_not_valid=True,
        )
    # Fail atomically on conflicting history. Never choose a winner here.
    # 0032 only added a non-unique lookup index. Some databases already
    # have a unique constraint from the ORM or a prior manual installation.
    indexes = sa.inspect(op.get_bind()).get_indexes("user_referral_bindings")
    if not any(
        index["unique"]
        and index["column_names"] == ["referred_user_id"]
        and "postgresql_where" not in index.get("dialect_options", {})
        for index in indexes
    ):
        op.create_unique_constraint(
            "uq_first_referral_binding",
            "user_referral_bindings",
            ["referred_user_id"],
        )
        # A schema created via ORM metadata can already have this exact name.
        op.execute(
            "COMMENT ON CONSTRAINT uq_first_referral_binding "
            f"ON user_referral_bindings IS '{revision}'"
        )
    op.create_unique_constraint(
        "uq_pending_first_invite", "user_referral_pending", ["user_id"]
    )
    # Keep the older named constraint for workers running during rollout.
    op.create_unique_constraint(
        "uq_income_order_referred_type",
        "referral_income_entries",
        ["order_id", "referred_user_id", "income_type"],
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.drop_constraint(
        "uq_income_order_referred_type",
        "referral_income_entries",
        type_="unique",
    )
    op.drop_constraint(
        "uq_pending_first_invite", "user_referral_pending", type_="unique"
    )
    constraints = sa.inspect(op.get_bind()).get_unique_constraints(
        "user_referral_bindings"
    )
    if any(
        item["name"] == "uq_first_referral_binding"
        and item.get("comment") == revision
        for item in constraints
    ):
        op.drop_constraint(
            "uq_first_referral_binding",
            "user_referral_bindings",
            type_="unique",
        )
    for table, name, _ in reversed(_CHECKS):
        op.drop_constraint(name, table, type_="check")
