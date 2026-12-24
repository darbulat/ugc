"""Frozen 0171 authorization and scope for a verified opening balance."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

KINDS = "'client_referral','creator_referral','management','manual_adjustment'"
SCOPE = ("paid_item_id", "order_id", "snapshot_id", "policy_version")


ORIGINAL = " AND ".join(f"{k} IS NOT NULL" for k in SCOPE)
SCOPE_CHECK = f"""
    (kind IN ({KINDS}) AND {ORIGINAL}) OR
    (kind='legacy_opening' AND paid_item_id IS NULL AND order_id IS NULL
     AND assignment_id IS NULL AND snapshot_id IS NULL
     AND policy_version IS NULL AND base_minor=amount_minor)
"""
TABLE = "legacy_balance_transfers"


def columns():
    return (
        sa.Column(
            "obligation_id",
            UUID(),
            sa.ForeignKey(
                "financial_obligations.id",
                deferrable=True,
                initially="DEFERRED",
            ),
            primary_key=True,
        ),
        sa.Column(
            "recipient_id",
            UUID(),
            sa.ForeignKey("users.user_id"),
            nullable=False,
        ),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("source_hash", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("currency='RUB'"),
        sa.CheckConstraint("amount_minor>0"),
        sa.UniqueConstraint("recipient_id", "currency", "source_hash"),
        sa.CheckConstraint("source_hash ~ '^[0-9a-f]{64}$'").ddl_if(
            dialect="postgresql"
        ),
    )


# A legacy opening has an immutable operator authorization instead of an item.
# All original kinds still require their entire original order scope.
GUARDS = (
    "DROP TRIGGER ledger_obligation_scope ON financial_obligations",
    "CREATE TRIGGER ledger_obligation_scope BEFORE INSERT ON "
    "financial_obligations FOR EACH ROW WHEN (NEW.kind <> 'legacy_opening') "
    "EXECUTE FUNCTION ledger_check_obligation_scope()",
    """
        CREATE TRIGGER immutable_transfer BEFORE UPDATE OR DELETE OR TRUNCATE
        ON legacy_balance_transfers FOR EACH STATEMENT
        EXECUTE FUNCTION ledger_deny_mutation()
    """,
    """
        CREATE FUNCTION check_legacy_opening() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          IF NOT EXISTS (SELECT FROM legacy_balance_transfers t
            WHERE (t.obligation_id,t.recipient_id,t.currency,t.amount_minor)
            = (NEW.id,NEW.recipient_id,NEW.currency,NEW.amount_minor)) THEN
            RAISE EXCEPTION 'missing_transfer' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END $$
    """,
    """
        CREATE TRIGGER opening_authority BEFORE INSERT ON financial_obligations
        FOR EACH ROW WHEN (NEW.kind='legacy_opening')
        EXECUTE FUNCTION check_legacy_opening()
    """,
    """
        CREATE FUNCTION protect_transferred_balance() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE carried numeric; income numeric; spent numeric;
        BEGIN
          IF TG_OP<>'INSERT' AND OLD.payout_protocol IS NULL AND
             (TG_OP='DELETE' OR OLD.status='paid' OR OLD.user_id<>NEW.user_id
              OR OLD.currency<>NEW.currency) AND EXISTS (
              SELECT FROM financial_obligations WHERE kind='legacy_opening'
              AND recipient_id=OLD.user_id AND currency=OLD.currency
          ) THEN
            RAISE EXCEPTION 'transferred_history' USING ERRCODE='23514';
          END IF;
          IF TG_OP='DELETE' THEN RETURN OLD; END IF;
          IF NEW.payout_protocol IS NOT NULL OR NEW.currency<>'RUB'
             OR NEW.status NOT IN ('paid','pending') THEN RETURN NEW; END IF;
          SELECT sum(amount_minor) INTO carried FROM financial_obligations
            WHERE kind='legacy_opening' AND recipient_id=NEW.user_id
            AND currency=NEW.currency;
          IF carried IS NULL THEN RETURN NEW; END IF;
          PERFORM 1 FROM users WHERE user_id=NEW.user_id FOR NO KEY UPDATE;
          SELECT sum(commission_amount) INTO income FROM referral_income_entries
            WHERE referrer_user_id=NEW.user_id AND currency=NEW.currency;
          SELECT sum(amount) INTO spent FROM payout_requests
            WHERE user_id=NEW.user_id AND currency=NEW.currency
              AND payout_protocol IS NULL AND status IN ('paid','pending')
              AND request_id<>NEW.request_id;
          IF NEW.amount IS NULL OR NEW.amount='NaN' OR NEW.amount<=0 OR
             100*(coalesce(income,0)-coalesce(spent,0)-NEW.amount)<carried THEN
            RAISE EXCEPTION 'balance_already_transferred' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END $$
    """,
    """
        CREATE TRIGGER legacy_balance_guard BEFORE INSERT OR UPDATE OR DELETE
        ON payout_requests FOR EACH ROW
        EXECUTE FUNCTION protect_transferred_balance()
    """,
)


def extend_opening_metadata(metadata):
    obligation = metadata.tables["financial_obligations"]
    for column in SCOPE:
        obligation.c[column].nullable = True
    for constraint in tuple(obligation.constraints):
        if constraint.name == "ck_obligation_kind":
            obligation.constraints.remove(constraint)
    obligation.append_constraint(
        sa.CheckConstraint(SCOPE_CHECK, name="ck_obligation_kind")
    )
    transfer = sa.Table(TABLE, metadata, *columns())
    transfer.add_is_dependent_on(metadata.tables["financial_audit_events"])
    for ddl in GUARDS:
        sa.event.listen(
            transfer,
            "after_create",
            sa.DDL(ddl).execute_if(dialect="postgresql"),
        )
