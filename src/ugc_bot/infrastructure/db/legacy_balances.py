"""Operator-only RUB cutover. The caller owns a fresh transaction."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ugc_bot.application.financial_ports import Bucket, JournalMovement
from ugc_bot.infrastructure.db.repositories.financial_ledger import payload_hash
from ugc_bot.infrastructure.db.repositories.payouts import (
    SqlAlchemyPayoutRepository,
)


@dataclass(frozen=True)
class TransferPlan:
    fingerprint: str
    recipients: int
    amount_minor: int


# Existing paid rows are authoritative, including operator adjustments.
# Cancelled and deleted requests are history, never money. No FX conversion.
_BALANCES = """
WITH facts AS (
    SELECT referrer_user_id AS uid, commission_amount AS amount,
           'income' AS kind, entry_id AS id
    FROM referral_income_entries WHERE currency='RUB'
    UNION ALL
    SELECT user_id, amount, status::text, request_id
    FROM payout_requests WHERE currency='RUB' AND payout_protocol IS NULL
), totals AS (
    SELECT uid, sum(CASE kind WHEN 'income' THEN amount
                           WHEN 'paid' THEN -amount ELSE 0 END)*100 AS net,
           bool_or(kind='pending' OR (kind IN ('income','paid') AND
                   (amount IS NULL OR amount<0 OR amount='NaN'))) AS blocked,
           jsonb_agg(jsonb_build_array(id,kind,amount)
                     ORDER BY id,kind)::text AS facts
    FROM facts GROUP BY uid
), carried AS (
    SELECT recipient_id AS uid, sum(amount_minor) AS moved
    FROM financial_obligations WHERE kind='legacy_opening' GROUP BY recipient_id
)
SELECT uid,net-coalesce(moved,0) AS remaining, blocked, facts
FROM totals FULL JOIN carried USING(uid) ORDER BY uid
"""


async def transfer_balances(
    db: AsyncSession, *, expected: str | None = None
) -> TransferPlan:
    """Preview by default. Apply only the reviewed snapshot, never a new one."""
    if expected is not None:
        await db.execute(text("SET LOCAL lock_timeout='3s'"))
        # Serialize operators before observing the source. Conflicting writes
        # complete before planning or wait until the legacy guard is active.
        await db.execute(
            text(
                "LOCK TABLE legacy_balance_transfers "
                "IN SHARE ROW EXCLUSIVE MODE"
            )
        )
        await db.execute(
            text(
                "LOCK TABLE referral_income_entries, payout_requests "
                "IN SHARE MODE"
            )
        )
    if await db.scalar(
        text("""
        SELECT EXISTS (
          SELECT FROM referral_income_entries e JOIN orders o USING(order_id)
          WHERE e.currency='RUB' AND (o.financial_version IS NOT NULL OR
            EXISTS (SELECT FROM financial_obligations f
                    WHERE f.order_id=e.order_id))
        )
    """)
    ):
        raise ValueError("overlapping_order_history")
    entries: list[tuple[UUID, int, str]] = []
    for row in (await db.execute(text(_BALANCES))).mappings():
        net = row["remaining"]
        if row["blocked"] or net is None or net < 0 or int(net) != net:
            raise ValueError("unresolved_legacy_balance")
        if net:
            entries.append(
                (row["uid"], int(net), payload_hash({"facts": row["facts"]}))
            )
    plan = TransferPlan(
        payload_hash({"rub": entries}),
        len(entries),
        sum(n for _, n, _ in entries),
    )
    if expected is None or not entries:
        return plan
    if expected != plan.fingerprint:
        raise ValueError("legacy_snapshot_changed")
    repo = SqlAlchemyPayoutRepository(None)
    now = datetime.now(timezone.utc)
    for uid, amount, digest in entries:
        await _credit(db, repo, uid, amount, digest, now)
    return plan


async def _credit(
    db: AsyncSession,
    repo: SqlAlchemyPayoutRepository,
    uid: UUID,
    amount: int,
    digest: str,
    now: datetime,
) -> None:
    ledger = repo.ledger
    await ledger.lock_wallets(((uid, "RUB"),), session=db)
    await repo.legacy_clear(uid, session=db)
    before = await repo.reconcile_locked(uid, session=db)
    await repo.require_history_authority(uid, session=db)
    if before.debt or await repo.unmatched_bank(uid, None, session=db):
        raise ValueError("payout_review_required")
    oid = uuid4()
    key = f"legacy-opening:{uid}:{digest}"
    await db.execute(
        text("""
        INSERT INTO legacy_balance_transfers
        (obligation_id,recipient_id,currency,source_hash,amount_minor)
        VALUES (:oid,:uid,'RUB',:digest,:amount)
    """),
        dict(oid=oid, uid=uid, digest=digest, amount=amount),
    )
    await ledger.add_obligation(
        dict(
            id=oid,
            business_key=key,
            kind="legacy_opening",
            recipient_id=uid,
            currency="RUB",
            base_minor=amount,
            amount_minor=amount,
            available_at=now,
            recorded_at=now,
        ),
        session=db,
    )
    # This is an already matured balance. All movements are committed
    # together, with no new earned commission or artificial paid order.
    steps: tuple[tuple[Bucket | None, Bucket], ...] = (
        (None, "pending"),
        ("pending", "hold"),
        ("hold", "available"),
    )
    for source, target in steps:
        movement = JournalMovement(
            obligation_id=oid,
            operation_key=f"{key}:{target}",
            event_id=key,
            movement_type="transfer" if source else "issuance",
            amount_minor=amount,
            currency="RUB",
            effective_at=now,
            recorded_at=now,
            actor_id=None,
            actor_kind="system",
            system_actor="legacy_opening",
            reason="Verified unpaid referral balance",
            bucket_from=source,
            bucket_to=target,
        )
        saved = await ledger.append(movement, session=db)
        await ledger.apply_projection(saved, session=db)
    await ledger.add_audit_event(
        dict(
            operation_key=f"audit:{key}",
            action="legacy_opening",
            scope="RUB",
            reason="Legacy balance transferred",
            actor_id=None,
            actor_kind="system",
            system_actor="legacy_opening",
            obligation_id=oid,
            effective_at=now,
            recorded_at=now,
            details={"amount_minor": amount, "source_hash": digest},
        ),
        session=db,
    )
    after = await repo.reconcile_locked(uid, session=db)
    expected = dict(before.balances)
    expected["available"] += amount
    if after.balances != expected:
        raise ValueError("legacy_transfer_mismatch")
