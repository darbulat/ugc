"""Legacy cutover and the regular payout pipeline on isolated PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.postgres_financial.test_legacy_dispute_payout_guard import (
    guard_session_factory as guard_session_factory,
)
from tests.postgres_financial.test_legacy_dispute_payout_guard import (
    seed_available_income,
)
from tests.postgres_financial.test_payout_runtime import (
    capture_env as capture_env,
)
from tests.postgres_financial.test_payout_runtime import (
    payout_env as payout_env,
)
from tests.postgres_financial.test_payout_runtime import (
    prepare,
    request_command,
    result_command,
    review_command,
    wallet,
)
from tests.postgres_financial.test_payout_views import runtime
from ugc_bot.application.services.referral_stats_service import (
    ReferralStatsService,
)
from ugc_bot.domain.entities import PayoutRequest
from ugc_bot.domain.enums import PayoutRequestStatus
from ugc_bot.infrastructure.db.legacy_balances import transfer_balances
from ugc_bot.infrastructure.db.repositories.referrals import (
    SqlAlchemyPayoutRequestRepository,
    SqlAlchemyReferralIncomeEntryRepository,
    SqlAlchemyUserReferralBindingRepository,
)

__all__ = ["capture_env", "payout_env", "guard_session_factory"]


async def transfer(factory, expected=None):
    async with factory.begin() as db:
        return await transfer_balances(db, expected=expected)


@pytest.mark.asyncio
async def test_cutover_guards_history_races_and_late_accruals(
    guard_session_factory,
):
    factory = guard_session_factory
    owner, _ = await seed_available_income(factory)
    payouts = SqlAlchemyPayoutRequestRepository(factory)
    req = PayoutRequest(
        request_id=uuid4(),
        user_id=owner,
        requested_at=datetime.now(timezone.utc),
        amount=Decimal("10.03"),
        currency="RUB",
        status=PayoutRequestStatus.PENDING,
    )
    initial = await transfer(factory)
    assert initial.amount_minor == 5000
    await payouts.save(req)
    with pytest.raises(ValueError, match="unresolved"):
        await transfer(factory, initial.fingerprint)
    await payouts.update_status(req.request_id, PayoutRequestStatus.PAID)
    with pytest.raises(ValueError, match="snapshot_changed"):
        await transfer(factory, initial.fingerprint)
    plan = await transfer(factory)
    assert plan.amount_minor == 3997
    a, b = await asyncio.gather(
        *(transfer(factory, plan.fingerprint) for _ in range(2))
    )
    assert sorted([a.recipients, b.recipients]) == [0, 1]
    assert (await transfer(factory, plan.fingerprint)).amount_minor == 0
    stats = ReferralStatsService(
        SqlAlchemyUserReferralBindingRepository(factory),
        None,
        None,
        None,
        None,
        None,
        payouts,
        referral_income_entry_repo=SqlAlchemyReferralIncomeEntryRepository(
            factory
        ),
    )
    result = await stats.get_multicurrency_stats(owner)
    assert result.available_by_currency["RUB"] == 0
    assert result.paid_by_currency["RUB"] == Decimal("10.03")
    assert result.income_by_currency["RUB"] == 50
    assert result.transferred_rub == Decimal("39.97")
    with pytest.raises(IntegrityError, match="balance_already_transferred"):
        await payouts.save(replace(req, request_id=uuid4()))
    with pytest.raises(IntegrityError, match="transferred_history"):
        await payouts.update_status(
            req.request_id, PayoutRequestStatus.CANCELLED
        )
    await seed_available_income(factory, recipient=owner)
    await seed_available_income(factory, recipient=owner, currency="KZT")
    stats_after = await stats.get_multicurrency_stats(owner)
    assert stats_after.available_by_currency == {"RUB": 50, "KZT": 50}
    more = await transfer(factory)
    assert more.amount_minor == 5000
    await transfer(factory, more.fingerprint)
    async with factory.begin() as db:
        assert (
            await db.scalar(
                text("select sum(available_minor) from financial_wallets")
            )
            == 8997
        )
        assert (
            await db.scalar(text("select count(*) from payout_requests")) == 1
        )


@pytest.mark.asyncio
async def test_opening_mixed_with_earned_balance_uses_normal_payout(payout_env):
    env = payout_env
    owner = env["flow"]["manager"]
    factory = env["flow"]["container"].session_factory
    await seed_available_income(factory, recipient=owner)
    plan = await transfer(factory)
    assert plan.amount_minor == 5000
    await transfer(factory, plan.fingerprint)
    assert wallet(env, owner)["available_minor"] == 65000
    for platform in ("telegram", "max"):
        reader, _, _, principal = runtime(env, platform)
        preview = await reader.reserve_preview(
            principal(owner), UUID(env["requisites"]["requisites_id"]), 65000
        )
        assert preview["can_reserve"]
    state = await prepare(env, 65000)
    assert wallet(env, owner)["reserved_minor"] == 65000
    result = result_command(env, state)
    recorded = await env["execute"](result)
    assert recorded["state"] == "paid"
    assert await env["execute"](result) == recorded
    assert (await transfer(factory, plan.fingerprint)).amount_minor == 0
    assert wallet(env, owner)["available_minor"] == 0
    assert wallet(env, owner)["paid_minor"] == 65000


@pytest.mark.asyncio
async def test_opening_only_rollback_reserve_and_release(
    payout_env, monkeypatch
):
    from ugc_bot.infrastructure.db.repositories.financial_ledger import (
        SqlAlchemyFinancialLedgerRepository as Ledger,
    )

    env = payout_env
    factory = env["flow"]["container"].session_factory
    owner, _ = await seed_available_income(factory)
    plan = await transfer(factory)
    assert plan.recipients == 1 and plan.amount_minor == 5000

    async def fail_after_credit(*args, **kwargs):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "add_audit_event", fail_after_credit)
        with pytest.raises(RuntimeError, match="interrupted"):
            await transfer(factory, plan.fingerprint)
    async with factory.begin() as db:
        assert not await db.scalar(
            text(
                "select count(*) from financial_wallets where recipient_id=:uid"
            ),
            {"uid": owner},
        )
    assert await transfer(factory) == plan
    await transfer(factory, plan.fingerprint)
    details = await env["execute"](
        replace(env["store"], actor_id=owner, operation_key="details:opening")
    )
    cmd = request_command(
        env,
        actor_id=owner,
        operation_key="opening:reserve",
        requisites_id=details["requisites_id"],
        amount_minor=5000,
    )
    request = await env["execute"](cmd)
    assert request["state"] == "reserved"
    assert (await env["execute"](cmd)) == request
    assert wallet(env, owner)["reserved_minor"] == 5000
    released = await env["execute"](review_command(env, request, "reject"))
    assert released["state"] == "rejected"
    assert wallet(env, owner)["available_minor"] == 5000
    assert (await transfer(factory, plan.fingerprint)).amount_minor == 0
