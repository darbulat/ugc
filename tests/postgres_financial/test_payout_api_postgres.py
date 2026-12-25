"""Signed TG/MAX runtime requirements, reservation and actual outcome proof."""

from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from tests.e2e.miniapp_helpers import generate_init_data
from tests.helpers.payout_contracts import acceptance_json, publication_json
from tests.postgres_financial.conftest import (
    financial_pg_engine as _financial_pg_engine,
)
from tests.postgres_financial.test_payout_runtime import (
    capture_env as capture_env,
)
from tests.postgres_financial.test_payout_runtime import (
    payout_env as payout_env,
)
from ugc_bot.config import MaxBotConfig
from ugc_bot.infrastructure.db.models import UserModel
from ugc_bot.miniapp.api import router

__all__ = ["capture_env", "payout_env"]

PATH = "/miniapp/api/payouts"


@pytest.fixture(scope="module")
def financial_pg_engine(request):
    """Legacy first-100 queue assertions require their own actual schema.

    Other real reader tests intentionally produce over 100 retained requests.
    Keep those facts and production pagination intact; use the existing exact
    URL checks, migration graph and teardown for this module's private schema.
    """
    yield from _financial_pg_engine.__wrapped__(request)


def own_api(env, platform="telegram"):
    config = env["config"]
    config.max_bot = MaxBotConfig(MAX_BOT_TOKEN="synthetic-max-token")
    identities = {
        uid: str(uuid4().int % 10**12 + 1)
        for uid in (
            env["client"],
            env["flow"]["manager"],
            env["flow"]["creator"],
        )
    }
    with Session(env["pg"]) as db, db.begin():
        for uid, external in identities.items():
            db.execute(
                update(UserModel)
                .where(UserModel.user_id == uid)
                .values(telegram_id=external, max_id=external)
            )

    def auth(uid):
        return {
            "platform": platform,
            "init_data": generate_init_data(
                "test-token"
                if platform == "telegram"
                else "synthetic-max-token",
                int(identities[uid]),
                "synthetic",
            ),
        }

    app = FastAPI()
    app.include_router(router, prefix="/miniapp")
    app.state.config = config
    app.state.dispatcher = env["flow"]["container"].build_bot_services()
    return app, auth


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "max"])
@pytest.mark.parametrize(
    "status,tax,mismatch,method",
    [
        ("Физическое лицо", 7800, False, "СБП"),
        ("Физическое лицо", 7800, False, "Счёт"),
        ("Физическое лицо", 0, False, "Счёт"),
        ("Физическое лицо", 9000, True, "СБП"),
        ("ИП", None, False, "СБП"),
        ("ИП", None, False, "Счёт"),
        ("Самозанятый", None, False, "СБП"),
        ("Самозанятый", None, False, "Счёт"),
        ("synthetic-fixture", 0, False, None),
        ("synthetic-fixture", 7800, False, None),
    ],
)
async def test_signed_runtime_publication_owner_reserve_admin_prepare_and_paid(
    payout_env, platform, status, tax, mismatch, method
):
    from tests.postgres_financial.test_work_entitlement_runtime import wallet
    from ugc_bot.application.payout_requisites import rub_bank_draft

    env = payout_env
    recipient = env["details"] | {"legal_status": status}
    template = publication_json() | {"required_fields": list(recipient)}
    if method:
        template = rub_bank_draft() | {"document": template["document"]}
        route = (
            dict(sbp_phone="+70000001234", sbp_bank="Тестовый банк")
            if method == "СБП"
            else dict(ru_bank_bik="012345678", bank_account="0" * 16 + "1234")
        )
        recipient = dict(
            recipient_name="Тестовый Получатель",
            legal_status=status,
            rub_method=method,
            **route,
        )
    app, auth = own_api(env, platform)
    admin = auth(env["client"])
    owner = auth(env["flow"]["manager"])
    stranger = auth(env["flow"]["creator"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        publication = await client.post(
            PATH + "/admin/requirements/publish",
            json=admin
            | dict(
                operation_key="api:publish",
                expected_version=env["requirements"]["version"],
                effective_from=env["flow"]["clock"].at.isoformat(),
                legal_reference="synthetic:legal-policy-api",
                terms_reference="synthetic:payout-api-terms",
                evidence_reference="synthetic:actual-api-publication-proof",
                reason="Synthetic current admin published payout requirements",
                enabled=True,
                **template,
            ),
        )
        assert publication.status_code == 200, publication.text
        requirements = publication.json()
        details = await client.post(
            PATH + "/requisites",
            json=owner
            | dict(
                operation_key="api:details",
                requirements_id=requirements["requirements_id"],
                accepted_terms_reference="synthetic:payout-api-terms",
                details=recipient,
                **acceptance_json(requirements),
            ),
        )
        assert details.status_code == 200, details.text
        payload = owner | dict(
            operation_key="api:request",
            requisites_id=details.json()["requisites_id"],
            amount_minor=60000,
            currency="RUB",
        )
        before = money_history(env["pg"])
        for stale in (59999, 60001):
            denied = await client.post(
                PATH + "/request", json=payload | {"amount_minor": stale}
            )
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"] == (
                "payout_full_balance_required"
                if stale < 60000
                else "payout_available_insufficient"
            )
        assert money_history(env["pg"]) == before
        created = await client.post(PATH + "/request", json=payload)
        assert created.status_code == 200, created.text
        state = created.json()
        assert state["state"] == "reserved"
        assert (
            await client.post(PATH + "/request", json=payload)
        ).json() == state
        assert (
            recipient.get("bank_account") or recipient["sbp_phone"]
        ) not in created.text
        assert "recipient_name" not in created.text
        request_id = state["request_id"]
        assert (
            await client.post(PATH + f"/{request_id}/status", json=stranger)
        ).status_code == 403
        assert (
            await client.post(
                PATH + "/request",
                json=payload | {"actor_id": str(env["client"])},
            )
        ).status_code == 422
        assert (
            await client.post(
                PATH + f"/admin/{request_id}/requisites",
                json=owner
                | dict(
                    operation_key="own-reveal", reason="forged admin access"
                ),
            )
        ).status_code == 403
        revealed = await client.post(
            PATH + f"/admin/{request_id}/requisites",
            json=admin
            | dict(
                operation_key="api:reveal",
                reason="Review actual frozen beneficiary",
            ),
        )
        assert revealed.status_code == 200 and revealed.json() == recipient
        assert revealed.headers["cache-control"] == "no-store"
        for action in ("review", "start"):
            url = PATH + "/admin/command"
            body = admin | dict(
                operation_key="api:" + action,
                request_id=request_id,
                expected_version=state["version"],
                action=action,
                reason="Reviewed synthetic payout scope",
                evidence_reference="synthetic:review-proof",
            )
            if action == "start":
                detail = await client.post(
                    PATH + f"/read/{request_id}/detail", json=admin
                )
                assert detail.json()["ndfl_required"] is (tax is not None), (
                    detail.text
                )
                invalid = (
                    [None, "1", "60000", "61000", True]
                    if tax is not None
                    else ["0", "7800"]
                )
                for wrong in invalid:
                    rejected = await client.post(
                        url,
                        json=body
                        | ({"ndfl_minor": wrong} if wrong is not None else {}),
                    )
                    assert rejected.status_code in (409, 422), rejected.text
                if tax is not None:
                    body["ndfl_minor"] = str(tax)
                assert (
                    await client.post(url, json=body | owner)
                ).status_code == 403
            response = await client.post(url, json=body)
            assert (await client.post(url, json=body)).json() == response.json()
            assert response.status_code == 200, response.text
            state = response.json()
        if tax is not None:
            changed = await client.post(url, json=body | {"ndfl_minor": "100"})
            assert changed.status_code == 409
            assert changed.json()["detail"] == "idempotency_payload_conflict"
        net = 60000 - (tax or 0)
        assert state["amount_minor"] == "60000"
        assert state["ndfl_minor"] == str(tax or 0) and state[
            "net_minor"
        ] == str(net)
        paid = await client.post(
            PATH + "/admin/result",
            json=admin
            | dict(
                operation_key="api:paid",
                request_id=request_id,
                execution_id=state["execution_id"],
                fence=state["fence"],
                expected_version=state["version"],
                status="paid",
                reason="Actual synthetic settled bank record",
                evidence_reference="synthetic:bank-evidence",
                evidence_hash="b" * 64,
                bank_account="synthetic-origin-account",
                bank_reference=str(uuid4()),
                amount_minor=60000 if mismatch else net,
                currency="RUB",
                settled_at=env["flow"]["clock"].at.isoformat(),
                recipient_details=recipient,
            ),
        )
        assert paid.status_code == 200, paid.text
        expected = "unknown" if mismatch else "paid"
        assert paid.json()["state"] == expected
        history = (await client.post(PATH + "/list", json=owner)).json()[0]
        assert (
            history["state"] == expected and history["amount_minor"] == "60000"
        )
        assert history["net_minor"] == str(net) and history[
            "ndfl_minor"
        ] == str(tax or 0)
        detail = (
            await client.post(PATH + f"/read/{request_id}/detail", json=owner)
        ).json()
        assert detail["net_minor"] == str(net) and detail["ndfl_minor"] == str(
            tax or 0
        )
        balance = wallet(env, env["flow"]["manager"])
        assert balance["reserved_minor"] == (60000 if mismatch else 0)
        assert balance["paid_minor"] == (0 if mismatch else 60000)
        assert balance["available_minor"] == 0


def money_history(engine):
    tables = (
        "financial_movements",
        "financial_wallets",
        "financial_obligations",
        "financial_payout_requests",
        "financial_payout_settlements",
        "financial_payout_events",
        "payout_requests",
        "referral_income_entries",
        "legacy_balance_transfers",
    )
    with engine.connect() as db:
        return {
            name: db.execute(
                text(f"SELECT to_jsonb(t) FROM {name} AS t ORDER BY 1")
            ).all()
            for name in tables
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "max"])
async def test_rub_draft_routes_and_history(payout_env, platform):
    env = payout_env
    app, auth = own_api(env, platform)
    admin = auth(env["client"])
    creator = auth(env["flow"]["creator"])
    manager = auth(env["flow"]["manager"])
    before = money_history(env["pg"])
    config = env["config"].financial
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        config.payouts_enabled = False
        url = PATH + "/read/admin/requirements"
        for user in (manager, creator):
            assert (await client.post(url, json=user)).status_code == 403
        page = await client.post(url, json=admin)
        assert page.status_code == 200
        draft = page.json()["rub_bank_draft"]
        assert set(draft) == {"required_fields", "field_definitions"}
        publication = admin | dict(
            operation_key="test:rub",
            expected_version=env["requirements"]["version"],
            effective_from=env["flow"]["clock"].at.isoformat(),
            legal_reference="synthetic:legal",
            terms_reference="synthetic:terms",
            evidence_reference="synthetic:evidence",
            reason="Synthetic publication only",
            enabled=True,
            document=publication_json()["document"],
            **draft,
        )
        url = PATH + "/admin/requirements/publish"
        paused = await client.post(url, json=publication)
        assert paused.status_code == 503
        assert paused.json()["detail"] == "financial_payouts_disabled"
        config.payouts_enabled = True
        forbidden = await client.post(url, json=publication | creator)
        assert forbidden.status_code == 403
        incomplete = publication | {
            "required_fields": [
                k for k in draft["required_fields"] if k != "sbp_phone"
            ],
            "field_definitions": [
                f for f in draft["field_definitions"] if f["key"] != "sbp_phone"
            ],
        }
        # A malformed template cannot become an effective publication.
        bad = await client.post(url, json=incomplete)
        assert bad.status_code == 409
        assert bad.json()["detail"] == "payout_field_definitions_invalid"
        published = await client.post(url, json=publication)
        assert published.status_code == 200
        req = published.json()
        # Exercise the advertiser as an ordinary account after publishing.
        with Session(env["pg"]) as db, db.begin():
            db.execute(
                update(UserModel)
                .where(UserModel.user_id == env["client"])
                .values(admin=False)
            )
        customer = auth(env["client"])
        assert (await client.post(url, json=publication)).status_code == 403
        base = dict(
            requirements_id=req["requirements_id"],
            accepted_terms_reference=req["terms_reference"],
            **acceptance_json(req),
        )
        bank = dict(
            rub_method="Счёт",
            ru_bank_bik="012345678",
            bank_account="0" * 16 + "1234",
        )
        sbp = dict(
            rub_method="СБП", sbp_phone="+70000001234", sbp_bank="Тестовый банк"
        )
        common = dict(recipient_name="Тестовый Получатель", legal_status="ИП")
        url = PATH + "/requisites"
        for details in (
            bank | sbp,
            bank | {"bank_account": "1" * 16},
            sbp | {"sbp_phone": "1234"},
            sbp | {"sbp_bank": "123"},
            bank | {"ru_bank_bik": "123"},
            bank | {"legal_status": "unknown"},
            {"rub_method": "СБП"},
            {"rub_method": "other"},
        ):
            failed = await client.post(
                url,
                json=creator
                | base
                | dict(operation_key="test:invalid", details=common | details),
            )
            assert failed.status_code == 409
            assert "Тестовый" not in failed.text
        for user, route, status, label in (
            (manager, bank, "Самозанятый", "Счёт"),
            (creator, sbp, "Физическое лицо", "СБП"),
            (customer, bank, "ИП", "Счёт"),
        ):
            payload = (
                user
                | base
                | dict(
                    operation_key="test:store",
                    details=common | route | {"legal_status": status},
                )
            )
            saved = await client.post(url, json=payload)
            assert saved.status_code == 200
            assert saved.json()["masked_label"] == label + " ••••1234"
            assert saved.headers["cache-control"] == "no-store"
            assert (await client.post(url, json=payload)).json() == saved.json()
            masks = await client.post(PATH + "/read/masked", json=user)
            assert masks.status_code == 200
            assert label + " ••••1234" in masks.text
            current = next(
                row
                for row in masks.json()["entries"]
                if row["requisites_id"] == saved.json()["requisites_id"]
            )
            assert current["usable"], current["unusable_reasons"]
            for private in (*route.values(), common["recipient_name"]):
                if private != label:
                    assert private not in masks.text + saved.text
    assert money_history(env["pg"]) == before
    assert await env["execute"](env["store"]) == env["requisites"]


@pytest.mark.asyncio
async def test_protected_operational_reads_queue_and_inflight_emergency_stop(
    payout_env,
):
    from datetime import timedelta

    from tests.postgres_financial.test_payout_runtime import request_command

    env = payout_env
    state = await env["execute"](request_command(env))
    app, auth = own_api(env)
    admin, owner = auth(env["client"]), auth(env["flow"]["manager"])
    ref = state["request_id"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        public = await client.post(PATH + "/requirements", json=owner)
        assert (
            public.status_code == 200
            and "evidence_reference" not in public.json()
        )
        policy = await client.post(PATH + "/admin/requirements", json=admin)
        assert (
            policy.status_code == 200
            and policy.json()[0]["version"] == env["requirements"]["version"]
        )
        assert (
            await client.post(PATH + "/admin/requirements", json=owner)
        ).status_code == 403
        assert (
            await client.post(PATH + f"/{ref}/status", json=owner)
        ).status_code == 200
        assert (
            await client.post(PATH + f"/{uuid4()}/status", json=owner)
        ).status_code == 404
        assert (
            await client.post(PATH + "/list?recipient=forged", json=owner)
        ).status_code == 422
        assert (
            await client.post(PATH + "/list", json={"init_data": "forged"})
        ).status_code == 401
        stored = app.state.dispatcher.pop("payout_service")
        assert (
            await client.post(PATH + "/list", json=owner)
        ).status_code == 503
        app.state.dispatcher["payout_service"] = stored
        queue = await client.post(PATH + "/admin/queue", json=admin)
        own = next(r for r in queue.json() if r["request_id"] == ref)
        assert not own["overdue"]
        assert (
            await client.post(PATH + "/admin/queue", json=owner)
        ).status_code == 403
        env["flow"]["clock"].at += timedelta(hours=72)
        queue = await client.post(PATH + "/admin/queue", json=admin)
        assert next(r for r in queue.json() if r["request_id"] == ref)[
            "overdue"
        ]
        for action in ("review", "start"):
            response = await client.post(
                PATH + "/admin/command",
                json=admin
                | dict(
                    operation_key="queue-api:" + action,
                    request_id=ref,
                    expected_version=state["version"],
                    action=action,
                    reason="Review actual queued payout",
                    evidence_reference="synthetic:review-proof",
                ),
            )
            assert response.status_code == 200, response.text
            state = response.json()
        env["config"].financial.payouts_enabled = False
        assert (
            await client.post(
                PATH + "/request",
                json=owner
                | dict(
                    operation_key="off",
                    requisites_id=env["requisites"]["requisites_id"],
                    amount_minor=1,
                ),
            )
        ).status_code == 503
        observed = await client.post(
            PATH + "/admin/result",
            json=admin
            | dict(
                operation_key="inflight-off",
                request_id=ref,
                execution_id=state["execution_id"],
                fence=state["fence"],
                expected_version=state["version"],
                status="paid",
                reason="Observed actual synthetic bank result after stop",
                evidence_reference="synthetic:after-stop-bank-statement",
                evidence_hash="c" * 64,
                bank_account="synthetic-origin-account",
                bank_reference=str(uuid4()),
                amount_minor=60000,
                currency="RUB",
                settled_at=env["flow"]["clock"].at.isoformat(),
                recipient_details=env["details"],
            ),
        )
        assert observed.status_code == 200, observed.text
        assert observed.json()["state"] == "unknown"
        history = await client.post(PATH + f"/admin/{ref}/history", json=admin)
        assert history.status_code == 200, history.text
        assert history.json()["outcomes"][0]["status"] == "paid"
        assert not history.json()["outcomes"][0]["applied"]
        assert (
            "ciphertext" not in history.text
            and env["details"]["bank_account"] not in history.text
        )
        assert (
            await client.post(PATH + f"/admin/{ref}/history", json=owner)
        ).status_code == 403
        assert (
            await client.post(PATH + f"/admin/{uuid4()}/history", json=admin)
        ).status_code == 404
        with Session(env["pg"]) as db, db.begin():
            db.execute(
                update(UserModel)
                .where(UserModel.user_id == env["client"])
                .values(admin=False)
            )
        assert (
            await client.post(PATH + f"/admin/{ref}/history", json=admin)
        ).status_code == 403
