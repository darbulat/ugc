"""Short Telegram flow over the same locked payout journal as the mini app."""

from datetime import datetime
from uuid import UUID, uuid4

from ugc_bot.application.payout_ports import (
    RecordPayoutResult,
    ReviewPayout,
    payout_payload_hash,
)
from ugc_bot.application.payout_requisites import requires_ndfl
from ugc_bot.domain.financial import utc


async def _locked(service, principal, ref, db):
    if not (service.config.core_enabled and service.config.payouts_enabled):
        raise ValueError("financial_payouts_disabled")
    repo, actor = service.repository, principal.user_id
    request = await repo.get("requests", ref, session=db)
    if (
        not request
        or actor == request["recipient_id"]
        or principal.platform != "telegram"
    ):
        raise ValueError("payout_not_found")
    await repo.lock_users((actor, request["recipient_id"]), session=db)
    await service._actor(actor, admin=True, principal=principal, session=db)
    view = await repo.view(ref, session=db)
    if view["block_reason"] or view["state"] not in (
        "reserved",
        "approved",
        "executing",
    ):
        raise ValueError("payout_state_not_reviewable")
    return view


async def _execution(service, principal, view, db):
    if view["state"] != "executing":
        raise ValueError("payout_stale_execution")
    intent = await service.repository.get(
        "intents", UUID(view["execution_id"]), session=db
    )
    if (
        not intent
        or intent["actor_id"] != principal.user_id
        or intent["bank_account"]
        != service.config.manual_bank_account_id.strip()
        or not service.config.manual_bank_source_id.strip()
        or str(intent["request_id"]) != view["request_id"]
    ):
        raise ValueError("payout_stale_execution")
    return intent


async def prepare(service, principal, ref, tax, *, session):
    """Only the same operator may resume an existing transfer."""
    actor = principal.user_id
    view = await _locked(service, principal, ref, session)
    resumed = view["state"] == "executing"
    if resumed:
        intent = await _execution(service, principal, view, session)
    details = await service.reveal_for_admin(
        ref,
        actor,
        operation_key=f"tg:reveal:{uuid4()}",
        reason="Проверка ручного перевода",
        session=session,
        principal=principal,
    )
    if not resumed and requires_ndfl(details) and tax is None:
        return view, None, False
    if not resumed:
        for action in (
            ("review", "start") if view["state"] == "reserved" else ("start",)
        ):
            view = await service.execute(
                ReviewPayout(
                    actor_id=actor,
                    request_id=ref,
                    action=action,
                    expected_version=view["version"],
                    operation_key=f"tg:{action}:{ref}:{view['version']}",
                    reason="Администратор взял заявку для ручного перевода",
                    evidence_reference=f"telegram:request:{ref}",
                    ndfl_minor=tax if action == "start" else None,
                ),
                session=session,
                principal=principal,
            )
            if view["state"] == "blocked":
                return view, None, False
        intent = await _execution(service, principal, view, session)
    view.pop("fence", None)
    view["bank_account"] = intent["bank_account"]
    return view, details, resumed


async def attach(
    service,
    principal,
    execution,
    *,
    message_id,
    digest,
    amount,
    reference,
    settled,
    session,
):
    """Persist the receipt digest and reference only, without the file."""
    repo, actor = service.repository, principal.user_id
    intent = await repo.get("intents", execution, session=session)
    if not intent:
        raise ValueError("payout_stale_execution")
    view = await _locked(service, principal, intent["request_id"], session)
    current = await _execution(service, principal, view, session)
    if current["execution_id"] != execution:
        raise ValueError("payout_stale_execution")
    if amount != intent["amount_minor"]:
        raise ValueError("payout_bank_amount_or_currency_mismatch")
    if not intent["prepared_at"] <= settled <= service._now():
        raise ValueError("payout_bank_settlement_proof_incomplete")
    proof = dict(
        request_id=view["request_id"],
        execution_id=str(execution),
        version=view["version"],
        amount=amount,
        reference=reference,
        settled=utc(settled).isoformat(),
        digest=digest,
        message_id=message_id,
    )
    key = f"tg:receipt:{message_id}"
    existing = await repo.command(actor, key, session=session)
    if existing:
        if existing["result"] != proof:
            raise ValueError("idempotency_payload_conflict")
        return existing["command_id"], view
    await repo.check_receipt(digest, session=session)
    receipt = uuid4()
    await repo.add(
        "commands",
        dict(
            command_id=receipt,
            actor_id=actor,
            operation_key=key,
            action="telegram_receipt",
            payload_hash=payout_payload_hash(proof),
            recorded_at=service._now(),
            result=proof,
        ),
        session=session,
    )
    return receipt, view


async def confirm(service, principal, receipt, *, session):
    repo, actor = service.repository, principal.user_id
    record = await repo.get("commands", receipt, session=session)
    if (
        not record
        or record["actor_id"] != actor
        or record["action"] != "telegram_receipt"
    ):
        raise ValueError("payout_not_found")
    proof = record["result"]
    ref = UUID(proof["request_id"])
    view = await _locked(service, principal, ref, session)
    intent = await _execution(service, principal, view, session)
    if (
        proof["version"] != view["version"]
        or proof["execution_id"] != view["execution_id"]
    ):
        raise ValueError("payout_stale_execution")
    await repo.check_receipt(proof["digest"], session=session)
    # The button explicitly attests the displayed destination, source and sum.
    details = await service.reveal_for_admin(
        ref,
        actor,
        operation_key=f"tg:verify:{receipt}",
        reason="Сверка получателя с чеком",
        session=session,
        principal=principal,
    )
    return await service.execute(
        RecordPayoutResult(
            actor_id=actor,
            operation_key=f"tg:paid:{receipt}",
            request_id=ref,
            expected_version=view["version"],
            execution_id=intent["execution_id"],
            fence=intent["fence"],
            status="paid",
            reason="Администратор подтвердил перевод по чеку",
            evidence_reference=f"telegram:receipt:{receipt}:{proof['message_id']}",
            evidence_hash=proof["digest"],
            bank_account=intent["bank_account"],
            bank_reference=proof["reference"],
            amount_minor=proof["amount"],
            currency="RUB",
            settled_at=datetime.fromisoformat(proof["settled"]),
            recipient_details=details,
        ),
        session=session,
        principal=principal,
    )
