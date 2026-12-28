"""One real PostgreSQL ledger, synthetic operators and no provider calls."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tests.postgres_financial.test_payout_runtime import (
    capture_env,
    payout_env,
    request_command,
    review_command,
    rows,
    wallet,
)
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.payout_ports import PAYOUT_NOTICE
from ugc_bot.application.services import manual_payout
from ugc_bot.config import MaxBotConfig
from ugc_bot.infrastructure.db.models import OutboxEventModel, UserModel
from ugc_bot.payout_delivery import (
    MaxNoticeReceipts,
    PayoutDelivery,
    TelegramNoticeReceipts,
)

__all__ = ["capture_env", "payout_env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("physical", [False, True])
async def test_manual_single_execution_and_receipt(payout_env, physical):
    env = payout_env
    service, flow = env["service"], env["flow"]
    tx = flow["container"].transaction_manager.transaction
    actor = AuthenticatedMessengerPrincipal(
        env["client"], "telegram", str(uuid4().int % 10**12)
    )
    owner = flow["manager"]
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == actor.user_id)
            .values(telegram_id=actor.external_id)
        )
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == owner)
            .values(
                telegram_id=str(uuid4().int % 10**12),
                max_id=str(uuid4().int % 10**12),
                messenger_type="max" if physical else "telegram",
                status="active",
            )
        )
    cmd = request_command(env)
    if physical:
        req = await env["execute"](
            replace(
                env["store"],
                operation_key="store:individual",
                details=env["details"] | {"legal_status": "Физическое лицо"},
            )
        )
        cmd = replace(cmd, requisites_id=req["requisites_id"])
    view = await env["execute"](cmd)
    assert await env["execute"](cmd) == view
    ref = UUID(view["request_id"])

    def notices():
        with Session(env["pg"]) as db:
            return db.scalars(
                select(OutboxEventModel).where(
                    OutboxEventModel.event_type == PAYOUT_NOTICE,
                    OutboxEventModel.aggregate_id == str(ref),
                )
            ).all()

    (initial,) = notices()
    assert initial.payload == {"state": "reserved"}
    config = env["config"]
    config.max_bot = MaxBotConfig(MAX_BOT_TOKEN="test-only")
    config.referral.referral_support_chat_id = "-100123"
    delivery = PayoutDelivery(config)
    with patch("ugc_bot.payout_delivery.Bot") as fake:
        async with tx() as db:
            await delivery.handle(initial, session=db)
        sent = fake.return_value.__aenter__.return_value.send_message.await_args
        assert sent.args[0] == -100123
        assert env["details"]["bank_account"] not in str(sent)
        assert (
            sent.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            == "payrub:take:" + ref.hex
        )

    async def perform(func, *args, principal=actor, **kwargs):
        async with tx() as db:
            return await func(service, principal, *args, session=db, **kwargs)

    with pytest.raises(ValueError, match="payout_not_found"):
        await perform(
            manual_payout.prepare,
            ref,
            None,
            principal=replace(actor, user_id=owner),
        )
    with pytest.raises(ValueError, match="financial_principal_changed"):
        await perform(
            manual_payout.prepare,
            ref,
            None,
            principal=replace(actor, external_id="bad"),
        )
    if physical:
        pending, details, _ = await perform(manual_payout.prepare, ref, None)
        assert pending["state"] == "reserved" and not details
    tax = 7800 if physical else None
    prepared, again = await asyncio.gather(
        *(perform(manual_payout.prepare, ref, tax) for _ in range(2))
    )
    assert {prepared[2], again[2]} == {False, True}
    assert prepared[0] == again[0]
    net = 60000 - (tax or 0)
    assert prepared[0]["net_minor"] == net
    execution = UUID(prepared[0]["execution_id"])
    account = config.financial.manual_bank_account_id
    assert prepared[0]["bank_account"] == account
    config.financial.manual_bank_account_id = "another-account"
    with pytest.raises(ValueError, match="payout_stale_execution"):
        await perform(manual_payout.prepare, ref, tax)
    config.financial.manual_bank_account_id = account
    clock = flow["clock"]
    clock.at += timedelta(minutes=1)
    proof = dict(
        message_id=15,
        digest=uuid4().hex + uuid4().hex,
        amount=net,
        reference=str(uuid4()),
        settled=clock.at,
    )
    with pytest.raises(ValueError, match="stale_execution"):
        await perform(manual_payout.attach, uuid4(), **proof)
    with pytest.raises(ValueError, match="settlement_proof_incomplete"):
        await perform(
            manual_payout.attach,
            execution,
            **(proof | {"settled": clock.at - timedelta(minutes=2)}),
        )
    with pytest.raises(ValueError, match="amount_or_currency"):
        await perform(
            manual_payout.attach, execution, **(proof | {"amount": 1})
        )
    receipt, current = await perform(manual_payout.attach, execution, **proof)
    assert (receipt, current) == await perform(
        manual_payout.attach, execution, **proof
    )
    with pytest.raises(ValueError, match="idempotency_payload_conflict"):
        await perform(
            manual_payout.attach,
            execution,
            **(proof | {"reference": "changed"}),
        )
    if physical:
        # A later review invalidates the first button. Reattach evidence
        # without sending money again.
        clock.at += timedelta(hours=72)
        await env["execute"](review_command(env, current, "escalate"))
        with pytest.raises(ValueError, match="stale_execution"):
            await perform(manual_payout.confirm, receipt)
        receipt, _ = await perform(
            manual_payout.attach, execution, **(proof | {"message_id": 16})
        )
    assert wallet(env, owner)["reserved_minor"] == 60000
    assert len(notices()) == 1
    config.financial.manual_bank_account_id = "another-account"
    with pytest.raises(ValueError, match="payout_stale_execution"):
        await perform(manual_payout.confirm, receipt)
    config.financial.manual_bank_account_id = account
    config.financial.payouts_enabled = False
    with pytest.raises(ValueError, match="disabled"):
        await perform(manual_payout.confirm, receipt)
    config.financial.payouts_enabled = True
    with pytest.raises(ValueError, match="payout_not_found"):
        await perform(
            manual_payout.confirm,
            receipt,
            principal=replace(actor, user_id=owner),
        )
    attempts = await asyncio.gather(
        *(perform(manual_payout.confirm, receipt) for _ in range(2)),
        return_exceptions=True,
    )
    assert sorted(
        str(r) if isinstance(r, Exception) else r["state"] for r in attempts
    ) == ["paid", "payout_state_not_reviewable"]
    assert wallet(env, owner)["paid_minor"] == 60000
    assert wallet(env, owner)["reserved_minor"] == 0
    assert (
        len([r for r in rows(env, "settlements") if r["request_id"] == ref])
        == 1
    )
    with pytest.raises(ValueError, match="payout_receipt_reused"):
        async with tx() as db:
            await service.repository.check_receipt(proof["digest"], session=db)
    assert len(notices()) == 2
    (paid,) = [e for e in notices() if e.payload["state"] == "paid"]
    if physical:
        config.max_bot = None
        with pytest.raises(RuntimeError, match="payout_notice_unavailable"):
            async with tx() as db:
                await delivery.handle(paid, session=db)
        config.max_bot = MaxBotConfig(MAX_BOT_TOKEN="test-only")
    with (
        patch("ugc_bot.payout_delivery.Bot"),
        patch.object(
            MaxNoticeReceipts if physical else TelegramNoticeReceipts,
            "send",
            new_callable=AsyncMock,
        ) as send,
    ):
        async with tx() as db:
            await delivery.handle(initial, session=db)
            await delivery.handle(paid, session=db)
        send.assert_awaited_once()
        assert ("522,00" if physical else "600,00") in send.await_args.args[
            0
        ].text
