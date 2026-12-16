"""Real PostgreSQL request atomicity, leased delivery, activity and payment."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from tests.helpers.factories import create_test_order
from tests.helpers.fakes import (
    FakeCallback,
    FakeFSMContext,
    FakeMessage,
    FakeUser,
)
from tests.postgres_financial.test_order_intake import command, service
from tests.postgres_financial.test_order_intake import intake_env as _intake_env
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.notice_delivery_ports import (
    DeliveryFailure,
    DeliveryReceipt,
)
from ugc_bot.application.services.customer_workflow_delivery import (
    CustomerWorkflowDelivery,
)
from ugc_bot.application.services.financial_policy_service import (
    FinancialPolicyService,
)
from ugc_bot.bot.customer_actions import PAYMENT_SUPPORT_PREFIX, SUPPORT_REASON
from ugc_bot.bot.telegram.handlers.order_creation import (
    handle_customer_problem,
    handle_customer_problem_reason,
)
from ugc_bot.container.customer_workflow_factory import (
    build_customer_workflow_delivery,
    build_customer_workflows,
)
from ugc_bot.domain.customer_workflows import ServiceLeadInput, SupportInput
from ugc_bot.domain.enums import PaymentStatus
from ugc_bot.infrastructure.db.browser_checkout_models import BROWSER_ATTEMPTS
from ugc_bot.infrastructure.db.customer_workflow_models import (
    INTENTS,
    JOBS,
    REQUESTS,
    SERIES,
)
from ugc_bot.infrastructure.db.models import (
    OrderModel,
    OutboxEventModel,
    PaymentModel,
    UserModel,
)
from ugc_bot.infrastructure.db.order_funnel_models import FUNNEL
from ugc_bot.infrastructure.db.repositories.customer_workflows import (
    SqlAlchemyCustomerWorkflowRepository,
)
from ugc_bot.infrastructure.db.repositories.financial_capture import (
    SqlAlchemyFinancialCaptureRepository,
)
from ugc_bot.infrastructure.db.repositories.order_summary import (
    SqlOrderSummary,
)


@pytest_asyncio.fixture
async def intake_env(financial_pg_engine):
    # Only this module's new operational tables in its private UUID schema.
    with Session(financial_pg_engine) as db, db.begin():
        for table in (JOBS, INTENTS, SERIES, REQUESTS):
            db.execute(table.delete())
    async for env in _intake_env.__wrapped__(financial_pg_engine):
        yield env


class Receiver:
    def __init__(self, env, failure=None):
        self.env, self.messages, self.failure = env, [], failure

    async def send(self, message):
        assert (
            self.env["container"].session_factory.kw["bind"].pool.checkedout()
            == 0
        )
        self.messages.append(message)
        if self.failure:
            raise self.failure
        return DeliveryReceipt(message.channel, "synthetic:accepted")


def services(env):
    return build_customer_workflows(
        env["container"].transaction_manager, env["clock"]
    )


def worker(env, receiver):
    return CustomerWorkflowDelivery(
        SqlAlchemyCustomerWorkflowRepository(),
        env["container"].transaction_manager,
        receiver,
        env["clock"],
        {
            "telegram": "https://example.test/miniapp/app.html",
            "max": "https://example.test/miniapp/max_app.html",
        },
        lease_seconds=10,
    )


def rows(env, table):
    with Session(env["pg"]) as db:
        return [dict(row) for row in db.execute(select(table)).mappings()]


async def order(env):
    return await create_test_order(
        env["repos"]["order_repo"], advertiser_id=env["user"].user_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_chunks", [False, True])
async def test_automatic_order_summary_sends_one_readable_admin_notification(
    intake_env, legacy_chunks
):
    env = intake_env
    created = await order(env)
    reports = [
        {
            "paid_item_id": str(uuid4()),
            "reason": "contact_or_refund_unconfirmed",
        }
        for _ in range(30)
    ]
    receiver = Receiver(env)
    delivery = worker(env, receiver)
    delivery.admin_base_url = "https://admin.example.test"
    now = env["clock"].now()
    async with delivery.transactions.transaction() as db:
        case_id = await SqlOrderSummary().enqueue_review(
            created.order_id,
            env["user"].user_id,
            "selection-deadline",
            [*reports, reports[0]],
            now,
            session=db,
        )
        if legacy_chunks:
            await db.execute(
                update(REQUESTS)
                .where(REQUESTS.c.request_id == case_id)
                .values(expanded_at=now)
            )
            await db.execute(
                insert(JOBS),
                [
                    dict(
                        job_id=uuid4(),
                        request_id=case_id,
                        recipient_id=env["admin"].user_id,
                        part=part,
                        text=f"{part + 1}/2\n{{technical JSON}}",
                        due_at=now,
                        state="ready",
                    )
                    for part in range(2)
                ],
            )

    await delivery.run_once()
    assert await delivery.run_once() == 0
    (message,) = receiver.messages
    assert message.text.startswith("Истёк срок подбора · UMC-")
    assert "30 поз. · Передача контакта или полный возврат" in message.text
    assert str(case_id) in message.text
    assert f"https://admin.example.test/admin/orders/{created.order_id}" in (
        message.text
    )
    assert "{" not in message.text
    assert reports[0]["paid_item_id"] not in message.text
    states = {row["part"]: row["state"] for row in rows(env, JOBS)}
    assert states == (
        {0: "accepted", 1: "obsolete"} if legacy_chunks else {0: "accepted"}
    )


@pytest.mark.asyncio
async def test_cancelled_order_drops_already_queued_payment_reminder(
    intake_env,
):
    env = intake_env
    user = env["user"]
    owned = await order(env)
    workflow = services(env)
    follow = workflow["client_followup_service"]
    await follow.record_activity(user.user_id, "order_created", owned.order_id)
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    delivery = worker(env, receiver)
    job = await delivery.prepare()
    assert job is not None
    assert (
        await workflow["order_cancellation_service"].cancel(
            user.user_id,
            owned.order_id,
            principal=AuthenticatedMessengerPrincipal(
                user.user_id, "telegram", user.telegram_id
            ),
            confirm=True,
        )
        == "cancelled"
    )
    assert await delivery.deliver(job) is False
    assert receiver.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event", ["manual", "active", "closed", "bank", "dispatch"]
)
async def test_sales_stop_after_claim_is_scoped_to_order(intake_env, event):
    from ugc_bot.infrastructure.db.dispatch_control import CONTROLS
    from ugc_bot.infrastructure.db.order_bank_transfers import BANK_TRANSFERS

    env = intake_env
    uid = env["user"].user_id
    clock = env["clock"]
    follow = services(env)["client_followup_service"]
    oid = (await order(env)).order_id
    series = await follow.record_activity(uid, "order_created", oid)
    receiver = Receiver(env)
    delivery = worker(env, receiver)
    clock.at += timedelta(hours=1)
    job = await delivery.prepare()
    assert job is not None
    with Session(env["pg"]) as db, db.begin():
        if event == "bank":
            attempt = uuid4()
            db.execute(
                BROWSER_ATTEMPTS.insert().values(
                    attempt_id=attempt,
                    order_id=oid,
                    client_id=uid,
                    shop_id="synthetic",
                    test_mode=False,
                    amount_minor=100,
                    state="canceled",
                    created_at=clock.at,
                    expires_at=clock.at + timedelta(minutes=15),
                )
            )
            db.execute(
                BANK_TRANSFERS.insert().values(
                    order_id=oid,
                    invoice_attempt_id=attempt,
                    amount_minor=100,
                    currency="RUB",
                    recorded_by="operator",
                    recorded_at=clock.at,
                )
            )
        elif event == "dispatch":
            db.execute(
                CONTROLS.insert().values(
                    order_id=oid, run=1, paused=True, audience_ready=True
                )
            )
        else:
            db.execute(
                update(OrderModel)
                .where(OrderModel.order_id == oid)
                .values(
                    status="closed" if event == "closed" else "active",
                    complimentary=event == "manual",
                )
            )
    assert not await delivery.deliver(job)
    current = await follow.state(uid)
    assert current["stop_reason"] == ("paid" if event == "bank" else "launched")
    assert current["next_stage"] is None
    clock.at += timedelta(days=4)
    await delivery.run_once()
    assert not receiver.messages
    second = await create_test_order(
        env["repos"]["order_repo"], advertiser_id=uid, created_at=clock.at
    )
    fresh = await follow.record_activity(uid, "order_created", second.order_id)
    assert fresh["series_id"] != series["series_id"]
    assert (await follow.state(uid))["next_stage"] == 1


@pytest.mark.asyncio
async def test_support_replay_conflict_owner_and_failed_delivery(intake_env):
    env = intake_env
    support = services(env)["order_support_service"]
    owned = await order(env)
    command = SupportInput(
        order_id=owned.order_id,
        operation_key="same",
        reason="Need help",
        contact_reference="@client",
    )
    result, replay = await asyncio.gather(
        support.create(env["user"].user_id, command),
        support.create(env["user"].user_id, command),
    )
    assert result["request_id"] == replay["request_id"]
    with pytest.raises(ValueError, match="idempotency_payload_conflict"):
        await support.create(
            env["user"].user_id,
            command.model_copy(update={"reason": "different"}),
        )
    with pytest.raises(PermissionError):
        await support.create(
            env["user"].user_id,
            command.model_copy(update={"order_id": uuid4()}),
        )
    receiver = Receiver(env, DeliveryFailure("synthetic", uncertain=True))
    await worker(env, receiver).run_once()
    own = [
        row
        for row in rows(env, REQUESTS)
        if row["request_id"] == result["request_id"]
    ]
    assert own[0]["state"] == "new"
    assert [
        row
        for row in rows(env, JOBS)
        if row["request_id"] == result["request_id"]
    ][0]["state"] == "unknown"
    assert await worker(env, receiver).run_once() == 0
    assert len(await support.list(env["user"].user_id, owned.order_id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_telegram_payment_help_from_input_to_provider_receipt(
    intake_env, event_adapter, messenger_client, legacy
):
    env = intake_env
    owned = await order(env)
    requester, admin = env["user"], env["admin"]
    contact = FakeUser(int(requester.telegram_id), "client")
    roles = SimpleNamespace(get_user=AsyncMock(return_value=requester))
    orders = SimpleNamespace(get_order=AsyncMock(return_value=owned))
    support = services(env)["order_support_service"]
    state = FakeFSMContext()
    reason = "Платёж завис 😕\nНа экране <ошибка> & «повторите»."
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(UserModel)
            .where(UserModel.user_id != admin.user_id)
            .values(admin=False)
        )
        db.add(
            PaymentModel(
                order_id=owned.order_id,
                status=PaymentStatus.PENDING,
                provider="synthetic",
                external_id="payment-help-regression",
                amount=1,
                currency="RUB",
            )
        )
    await handle_customer_problem(
        FakeCallback(
            f"{PAYMENT_SUPPORT_PREFIX}{owned.order_id}",
            contact,
            FakeMessage(user=contact),
        ),
        state,
        roles,
        orders,
        messenger_client,
        event_adapter,
    )
    for text in ("   ", f"  {reason}  "):
        await handle_customer_problem_reason(
            FakeMessage(text=text, user=contact),
            state,
            roles,
            support,
            messenger_client,
            event_adapter,
        )
        if not text.strip():
            assert await state.get_state() == SUPPORT_REASON
            assert rows(env, REQUESTS) == []

    (request,) = rows(env, REQUESTS)
    rid = request["request_id"]
    number = rid.hex[:8].upper()
    assert request["payload"]["reason"] == reason
    assert request["payload"]["payment_state"] == "processing"
    assert await state.get_state() is None
    assert messenger_client.sent_text[-1]["chat_id"] == requester.telegram_id
    assert (
        f"Обращение №{number} сохранено"
        in (messenger_client.sent_text[-1]["text"])
    )

    if legacy:
        now = env["clock"].now()
        with Session(env["pg"]) as db, db.begin():
            db.execute(update(REQUESTS).values(expanded_at=now))
            db.execute(
                insert(JOBS),
                [
                    dict(
                        job_id=uuid4(),
                        request_id=rid,
                        recipient_id=admin.user_id,
                        part=part,
                        text=f'{part + 1}/2\n{{"operation_key": "old JSON"}}',
                        due_at=now,
                        state="ready",
                    )
                    for part in range(2)
                ],
            )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(
        chat=SimpleNamespace(id=int(admin.telegram_id)), message_id=123
    )
    delivery = build_customer_workflow_delivery(
        env["config"], env["container"].transaction_manager, bot
    )
    delivery.clock = env["clock"]
    delivery.admin_base_url = "https://admin.example.test/admin/"
    runs = await asyncio.gather(delivery.run_once(), delivery.run_once())
    assert sum(runs) == 1
    assert await delivery.run_once() == 0
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == int(admin.telegram_id)
    assert kwargs["parse_mode"] is None
    assert kwargs["text"].startswith(
        f"⚠️ Проблема с оплатой · №{number}\n\n{reason}\n\n"
    )
    assert f"Заказ: UMC-{owned.order_id.hex[:8].upper()}" in kwargs["text"]
    assert "Контакт клиента: @client" in kwargs["text"]
    assert "Оплата на момент обращения: обрабатывается" in kwargs["text"]
    (heading,) = kwargs["entities"]
    assert heading.type == "bold" and heading.offset == 0
    assert (
        heading.length
        == len(kwargs["text"].splitlines()[0].encode("utf-16-le")) // 2
    )
    assert kwargs["link_preview_options"].is_disabled
    (order_row, profile_row) = kwargs["reply_markup"].inline_keyboard
    assert (order_row[0].text, order_row[0].url) == (
        "Открыть заказ",
        f"https://admin.example.test/admin/orders/{owned.order_id}",
    )
    assert (profile_row[0].text, profile_row[0].url) == (
        "Профиль клиента",
        f"tg://user?id={requester.telegram_id}",
    )
    assert "operation_key" not in kwargs["text"] and "1/1" not in kwargs["text"]
    jobs = sorted(rows(env, JOBS), key=lambda row: row["part"])
    assert jobs[0]["provider_reference"] == f"{admin.telegram_id}:123"
    assert [job["state"] for job in jobs] == (
        ["accepted", "obsolete"] if legacy else ["accepted"]
    )


@pytest.mark.asyncio
async def test_pending_legacy_support_can_expand_without_losing_attachments(
    intake_env,
):
    env = intake_env
    owned = await order(env)
    references = [
        f"https://example.test/{index}/" + "😕" * 950 for index in range(4)
    ]
    request = await services(env)["order_support_service"].create(
        env["user"].user_id,
        SupportInput(
            order_id=owned.order_id,
            operation_key="legacy-with-attachments",
            reason="Помогите разобраться",
            contact_reference="@client",
            attachments=[
                dict(reference=url, label="Скриншот") for url in references
            ],
        ),
    )
    rid = request["request_id"]
    raw = f"Обращение #{rid}\n" + json.dumps(
        request["payload"], ensure_ascii=False, indent=2
    )
    old_parts = [
        raw[index : index + 1500] for index in range(0, len(raw), 1500)
    ]
    assert len(old_parts) == 3
    now = env["clock"].now()
    with Session(env["pg"]) as db, db.begin():
        db.execute(update(REQUESTS).values(expanded_at=now))
        db.execute(
            insert(JOBS),
            [
                dict(
                    job_id=uuid4(),
                    request_id=rid,
                    recipient_id=env["admin"].user_id,
                    part=part,
                    text=f"{part + 1}/{len(old_parts)}\n{text}",
                    due_at=now,
                    state="ready",
                )
                for part, text in enumerate(old_parts)
            ],
        )

    receiver = Receiver(env)
    delivery = worker(env, receiver)
    assert await delivery.run_once() == 4
    assert await delivery.run_once() == 0
    for url in references:
        assert sum(url in message.text for message in receiver.messages) == 1
    assert all(
        '"attachments"' not in message.text for message in receiver.messages
    )
    assert {job["state"] for job in rows(env, JOBS)} == {"accepted"}


@pytest.mark.asyncio
async def test_result_lead_preserves_all_fields_and_sends_readable_details(
    intake_env,
):
    env = intake_env
    lead = services(env)["service_lead_service"]
    payload = dict(
        name="Name",
        telegram="@client",
        company="Brand",
        niche="Niche",
        product="Product",
        expected_benefit="Leads",
        website="https://example.test",
        geography="Earth",
        average_check="100",
        margin_or_cac="10",
        current_sales="5",
        goal="CPL",
        tracking="UTM",
    )
    result = await lead.create(
        env["user"].user_id,
        ServiceLeadInput(
            service_code="result",
            operation_key=str(uuid4()),
            contact_reference="@client",
            source="miniapp",
            parameters=payload,
            consent=True,
        ),
    )
    assert result["payload"]["parameters"] == payload
    assert result["order_id"] is None
    receiver = Receiver(env)
    await worker(env, receiver).run_once()
    delivered = "".join(message.text for message in receiver.messages)
    assert "Услуга: Оплата за результат" in delivered
    assert "Компания: Brand" in delivered
    assert "operation_key" not in delivered and '"parameters"' not in delivered
    for value in payload.values():
        assert value in delivered


@pytest.mark.asyncio
async def test_followup_absolute_boundaries_remaining_stages_and_workers(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    start = env["clock"].at
    series = await follow.record_activity(env["user"].user_id, "menu")
    current = await follow.state(env["user"].user_id)
    assert current["next_stage"] == 1 and current["next_action"] == "orders"
    receiver = Receiver(env)
    env["clock"].at = start + timedelta(seconds=3599)
    assert await worker(env, receiver).run_once() == 0
    env["clock"].at = start + timedelta(hours=1)
    # Separate commits prove restart and cross-worker ownership.
    jobs = await asyncio.gather(
        worker(env, receiver).prepare(), worker(env, receiver).prepare()
    )
    assert len([job for job in jobs if job]) == 1
    await worker(env, receiver).deliver(next(job for job in jobs if job))
    env["clock"].at = start + timedelta(hours=2)
    await follow.record_activity(env["user"].user_id, "brief_changed")
    env["clock"].at = start + timedelta(hours=25, seconds=3599)
    assert await worker(env, receiver).run_once() == 0
    env["clock"].at = start + timedelta(hours=26)
    assert await worker(env, receiver).run_once() == 1
    env["clock"].at = start + timedelta(hours=74)
    assert await worker(env, receiver).run_once() == 1
    assert len(receiver.messages) == 3
    assert (await follow.state(env["user"].user_id))["next_stage"] is None
    assert (
        len(
            [
                row
                for row in rows(env, JOBS)
                if row["series_id"] == series["series_id"]
            ]
        )
        == 3
    )


@pytest.mark.asyncio
async def test_activity_between_claim_and_send_reschedules_not_discards(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    series = await follow.record_activity(env["user"].user_id, "menu")
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    job = await worker(env, receiver).prepare()
    assert job is not None
    await follow.record_activity(env["user"].user_id, "brief_opened")
    assert await worker(env, receiver).deliver(job) is False
    own = [
        row
        for row in rows(env, JOBS)
        if row["series_id"] == series["series_id"] and row["stage"] == 1
    ][0]
    assert own["state"] == "ready" and own["generation"] == 2
    env["clock"].at += timedelta(hours=1)
    assert await worker(env, receiver).run_once() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop", ["optout", "paid", "blocked", "expired_lease", "expired_send"]
)
async def test_presend_stop_and_expired_lease(intake_env, stop):
    env = intake_env
    follow = services(env)["client_followup_service"]
    owned = await order(env)
    series = await follow.record_activity(
        env["user"].user_id, "order_created", owned.order_id
    )
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    job = await worker(env, receiver).prepare()
    assert job is not None
    if stop == "optout":
        await follow.optout(env["user"].user_id)
    elif stop == "paid":
        with Session(env["pg"]) as db, db.begin():
            db.add(
                PaymentModel(
                    payment_id=uuid4(),
                    order_id=owned.order_id,
                    provider="test",
                    status="paid",
                    amount=100,
                    currency="RUB",
                    external_id=str(uuid4()),
                    paid_at=env["clock"].at,
                )
            )
    elif stop == "blocked":
        with Session(env["pg"]) as db, db.begin():
            db.execute(
                update(UserModel)
                .where(UserModel.user_id == env["user"].user_id)
                .values(status="blocked")
            )
    else:
        if stop == "expired_send":
            with Session(env["pg"]) as db, db.begin():
                db.execute(
                    update(JOBS)
                    .where(JOBS.c.job_id == job["job_id"])
                    .values(state="sending")
                )
        env["clock"].at += timedelta(seconds=11)
        assert await worker(env, receiver).run_once() == 0
    assert await worker(env, receiver).deliver(job) is False
    assert receiver.messages == []
    if stop in ("expired_lease", "expired_send"):
        own = [
            row
            for row in rows(env, JOBS)
            if row["series_id"] == series["series_id"] and row["stage"] == 1
        ][0]
        assert own["state"] == (
            "ready" if stop == "expired_lease" else "unknown"
        )


@pytest.mark.asyncio
async def test_owner_principal_status_and_blogger_permissions(intake_env):
    from ugc_bot.application.native_principal_ports import (
        AuthenticatedMessengerPrincipal,
    )

    env = intake_env
    support = services(env)["order_support_service"]
    own = await order(env)
    command = SupportInput(
        order_id=own.order_id,
        operation_key="new",
        reason="Help",
        contact_reference="@me",
    )
    principal = AuthenticatedMessengerPrincipal(
        env["user"].user_id, "telegram", env["user"].telegram_id
    )
    result = await support.create(
        env["user"].user_id, command, principal=principal
    )
    with pytest.raises(ValueError, match="financial_principal_changed"):
        await support.create(
            env["user"].user_id,
            command,
            principal=AuthenticatedMessengerPrincipal(
                env["user"].user_id, "telegram", "wrong"
            ),
        )
    with pytest.raises(PermissionError, match="customer_blogger_forbidden"):
        await support.create(
            env["user"].user_id,
            command.model_copy(update={"blogger_id": uuid4()}),
        )
    await support.update_status(
        env["admin"].user_id, result["request_id"], "in_progress"
    )
    assert (await support.list(env["user"].user_id, own.order_id))[0][
        "state"
    ] == "in_progress"
    with pytest.raises(PermissionError):
        await support.update_status(
            env["user"].user_id, result["request_id"], "resolved"
        )
    with pytest.raises(ValueError):
        await support.update_status(
            env["admin"].user_id, result["request_id"], "invalid"
        )
    with pytest.raises(ValueError, match="customer_request_not_found"):
        await support.update_status(env["admin"].user_id, uuid4(), "resolved")
    catalog = await services(env)["service_lead_service"].catalog(
        env["user"].user_id
    )
    assert catalog["services"][0]["title"] == "Автоподбор"
    with pytest.raises(PermissionError):
        await services(env)["service_lead_service"].catalog(uuid4())


@pytest.mark.asyncio
async def test_order_list_payment_states_use_owned_payment_facts(intake_env):
    env = intake_env
    view = services(env)["client_order_view_service"]
    owner = env["user"]
    principal = AuthenticatedMessengerPrincipal(
        owner.user_id, "telegram", owner.telegram_id
    )
    (
        awaiting,
        processing,
        failed,
        paid,
        browser,
        browser_failed,
        complimentary,
    ) = [await order(env) for _ in range(7)]
    invoice = await service(env).create(command(env))
    async with env["container"].transaction_manager.transaction() as session:
        capture = SqlAlchemyFinancialCaptureRepository(
            FinancialPolicyService(env["config"].financial)
        )
        await capture.issue(
            invoice.order_id, owner.user_id, "synthetic", session=session
        )
    with Session(env["pg"]) as db, db.begin():
        for row, status in (
            (processing, PaymentStatus.PENDING),
            (failed, PaymentStatus.FAILED),
            (paid, PaymentStatus.PAID),
            (browser, PaymentStatus.FAILED),
        ):
            db.add(
                PaymentModel(
                    order_id=row.order_id,
                    status=status,
                    provider="synthetic",
                    external_id=str(uuid4()),
                    amount=1,
                    currency="RUB",
                )
            )
        for row, state in ((browser, "review"), (browser_failed, "failed")):
            db.execute(
                BROWSER_ATTEMPTS.insert().values(
                    attempt_id=uuid4(),
                    order_id=row.order_id,
                    client_id=owner.user_id,
                    shop_id="synthetic",
                    test_mode=True,
                    amount_minor=100,
                    state=state,
                    created_at=env["clock"].at,
                    expires_at=env["clock"].at + timedelta(minutes=15),
                )
            )
        db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == complimentary.order_id)
            .values(complimentary=True)
        )
    expected = {
        awaiting.order_id: "unpaid",
        invoice.order_id: "unpaid",
        processing.order_id: "processing",
        failed.order_id: "failed",
        paid.order_id: "paid",
        browser.order_id: "processing",
        browser_failed.order_id: "failed",
    }
    assert await view.payment_states(principal, list(expected)) == expected
    page = await view.list(owner.user_id, principal=principal)
    assert {
        row["order_id"]: row["payment_state"] for row in page["orders"]
    } == {
        str(order_id): state
        for order_id, state in (
            expected | {complimentary.order_id: "complimentary"}
        ).items()
    }
    async with env["container"].transaction_manager.transaction() as session:
        assert (
            await SqlAlchemyCustomerWorkflowRepository().payment_state(
                failed.order_id, session=session
            )
            == "unpaid"
        )
    with pytest.raises(PermissionError, match="customer_order_forbidden"):
        await view.payment_states(principal, [awaiting.order_id, uuid4()])


@pytest.mark.asyncio
async def test_optout_before_activity_and_trusted_paid_hook(intake_env):
    env = intake_env
    follow = services(env)["client_followup_service"]
    assert await follow.state(env["user"].user_id) is None
    with pytest.raises(ValueError, match="followup_event_invalid"):
        await follow.record_activity(env["user"].user_id, "paid")
    await follow.optout(env["user"].user_id)
    assert (await follow.record_activity(env["user"].user_id, "menu"))[
        "stop_reason"
    ] == "optout"
    owned = await order(env)
    await follow.record_paid(env["user"].user_id, owned.order_id)
    assert (await follow.state(env["user"].user_id))["stop_reason"] == "paid"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["state", "activity"])
async def test_followup_stops_on_paid_order_before_worker_runs(
    intake_env, entry
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    owned = await order(env)
    series = await follow.record_activity(
        env["user"].user_id, "order_created", owned.order_id
    )
    env["clock"].at += timedelta(minutes=5)
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=owned.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
    current = (
        await follow.state(env["user"].user_id)
        if entry == "state"
        else await follow.record_activity(env["user"].user_id, "menu")
    )
    assert current["stop_reason"] == "paid"
    assert current["generation"] == series["generation"]
    assert (await follow.state(env["user"].user_id))["next_stage"] is None
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 0
    assert receiver.messages == []


@pytest.mark.asyncio
async def test_payment_before_followup_series_does_not_cancel_new_activity(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    owned = await order(env)
    earlier = env["clock"].at - timedelta(hours=1)
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=owned.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=earlier,
                created_at=earlier,
            )
        )
    await follow.record_activity(env["user"].user_id, "brief_opened")
    current = await follow.state(env["user"].user_id)
    assert current["stop_reason"] is None
    assert current["next_stage"] == 1


@pytest.mark.asyncio
async def test_new_unpaid_order_after_payment_has_its_own_followup_stages(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    first = await order(env)
    first_series = await follow.record_activity(
        env["user"].user_id, "order_created", first.order_id
    )
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 1
    env["clock"].at += timedelta(minutes=5)
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=first.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
    paid_state = await follow.state(env["user"].user_id)
    assert paid_state["stop_reason"] == "paid"
    env["clock"].at += timedelta(minutes=1)
    second = await order(env)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == second.order_id)
            .values(created_at=env["clock"].at)
        )
    env["clock"].at += timedelta(seconds=1)
    await follow.record_paid(env["user"].user_id, first.order_id)
    assert (await follow.state(env["user"].user_id))[
        "stopped_at"
    ] == paid_state["stopped_at"]
    current, duplicate = await asyncio.gather(
        follow.record_activity(
            env["user"].user_id, "order_created", second.order_id
        ),
        follow.record_activity(
            env["user"].user_id, "order_created", second.order_id
        ),
    )
    assert current["stop_reason"] is None
    assert current["series_id"] == duplicate["series_id"]
    assert current["series_id"] != first_series["series_id"]
    assert (await follow.state(env["user"].user_id))["next_stage"] == 1
    for stale_event in (
        "order_created",
        "menu",
        "brief_opened",
        "brief_changed",
    ):
        await follow.record_activity(
            env["user"].user_id, stale_event, first.order_id
        )
        state = await follow.state(env["user"].user_id)
        assert state["stop_reason"] is None
        assert state["order_id"] == second.order_id
    # A replay of the old paid event must not stop the new purchase.
    await follow.record_paid(env["user"].user_id, first.order_id)
    assert (await follow.state(env["user"].user_id))["stop_reason"] is None
    env["clock"].at += timedelta(hours=1)
    assert await worker(env, receiver).run_once() == 1
    assert len(receiver.messages) == 2
    assert str(second.order_id) in receiver.messages[-1].action_url
    assert len([row for row in rows(env, JOBS) if row["series_id"]]) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_event", [False, True])
async def test_new_order_after_payment_before_state_refresh_starts_followup(
    intake_env, capture_event
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    first = await order(env)
    delayed_payment_order = await order(env)
    await follow.record_activity(
        env["user"].user_id, "order_created", first.order_id
    )
    env["clock"].at += timedelta(minutes=5)
    payment_id = uuid4()
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=payment_id,
                order_id=first.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
        if capture_event:
            db.add(
                OutboxEventModel(
                    event_id=uuid4(),
                    event_type="financial.client_snapshot_requested",
                    aggregate_id=str(first.order_id),
                    aggregate_type="order",
                    payload={"payment_id": str(payment_id)},
                    created_at=env["clock"].at,
                )
            )
    env["clock"].at += timedelta(minutes=1)
    second = await order(env)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == second.order_id)
            .values(created_at=env["clock"].at)
        )
    # This is the first activity after capture; state() did not run in between.
    current = await follow.record_activity(
        env["user"].user_id, "order_created", second.order_id
    )
    assert current["stop_reason"] is None
    assert current["order_id"] == second.order_id
    assert (await follow.state(env["user"].user_id))["next_stage"] == 1
    env["clock"].at += timedelta(minutes=1)
    delayed_payment_id = uuid4()
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=delayed_payment_id,
                order_id=delayed_payment_order.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at - timedelta(minutes=2),
                created_at=env["clock"].at - timedelta(minutes=2),
            )
        )
        db.add(
            OutboxEventModel(
                event_id=uuid4(),
                event_type="financial.client_snapshot_requested",
                aggregate_id=str(delayed_payment_order.order_id),
                aggregate_type="order",
                payload={"payment_id": str(delayed_payment_id)},
                created_at=env["clock"].at,
            )
        )
    assert (await follow.state(env["user"].user_id))["stop_reason"] == "paid"


@pytest.mark.asyncio
async def test_new_brief_after_payment_starts_followups_without_old_replays(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    first = await order(env)
    old_intent = await follow.register_brief(env["user"].user_id)
    delayed_intent = await follow.register_brief(env["user"].user_id)
    first_series = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=old_intent
    )
    await follow.record_activity(
        env["user"].user_id,
        "order_created",
        first.order_id,
        intent_id=old_intent,
    )
    env["clock"].at += timedelta(minutes=5)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            FUNNEL.insert().values(
                client_id=env["user"].user_id,
                funnel_id=delayed_intent,
                stage="opened",
                recorded_at=env["clock"].at - timedelta(minutes=1),
            )
        )
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=first.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
    assert (await follow.state(env["user"].user_id))["stop_reason"] == "paid"
    env["clock"].at += timedelta(minutes=1)
    replay = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=old_intent
    )
    assert replay["stop_reason"] == "paid"
    delayed = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=delayed_intent
    )
    assert delayed["stop_reason"] == "paid"
    unregistered = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=uuid4()
    )
    assert unregistered["stop_reason"] == "paid"
    new_intent = await follow.register_brief(env["user"].user_id)
    parallel_intent = await follow.register_brief(env["user"].user_id)
    second = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=new_intent
    )
    assert second["stop_reason"] is None
    assert second["series_id"] != first_series["series_id"]
    for event in ("brief_opened", "brief_changed"):
        delayed = await follow.record_activity(
            env["user"].user_id, event, intent_id=uuid4()
        )
        assert delayed["series_id"] == second["series_id"]
        assert delayed["generation"] == second["generation"]
        legacy = await follow.record_activity(env["user"].user_id, event)
        assert legacy["generation"] == second["generation"]
    parallel = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=parallel_intent
    )
    assert parallel["series_id"] == second["series_id"]
    assert parallel["generation"] == second["generation"] + 1
    for event in ("order_created", "menu", "brief_opened", "brief_changed"):
        current = await follow.record_activity(
            env["user"].user_id, event, first.order_id
        )
        assert current["series_id"] == second["series_id"]
        assert current["stop_reason"] is None
        assert current["order_id"] is None
    await follow.record_paid(env["user"].user_id, first.order_id)
    assert (await follow.state(env["user"].user_id))["stop_reason"] is None
    await follow.record_activity(
        env["user"].user_id, "brief_changed", intent_id=old_intent
    )
    assert (await follow.state(env["user"].user_id))["series_id"] == second[
        "series_id"
    ]
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 1
    assert len(receiver.messages) == 1


@pytest.mark.asyncio
async def test_second_order_from_same_brief_has_new_followup(intake_env):
    env = intake_env
    follow = services(env)["client_followup_service"]
    intent = uuid4()
    first = await order(env)
    await follow.record_activity(
        env["user"].user_id, "order_created", first.order_id, intent_id=intent
    )
    env["clock"].at += timedelta(minutes=5)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            FUNNEL.insert().values(
                client_id=env["user"].user_id,
                funnel_id=intent,
                stage="created",
                order_id=first.order_id,
                recorded_at=env["clock"].at,
            )
        )
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=first.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
    assert (await follow.state(env["user"].user_id))["stop_reason"] == "paid"
    env["clock"].at += timedelta(minutes=1)
    second = await order(env)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == second.order_id)
            .values(created_at=env["clock"].at)
        )
    current = await follow.record_activity(
        env["user"].user_id, "order_created", second.order_id, intent_id=intent
    )
    assert current["stop_reason"] is None
    assert current["order_id"] == second.order_id


@pytest.mark.asyncio
async def test_late_unrecorded_brief_for_paid_order_cannot_start_new_series(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    intent = uuid4()
    first = await order(env)
    await follow.record_activity(
        env["user"].user_id, "order_created", first.order_id
    )
    env["clock"].at += timedelta(minutes=5)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            FUNNEL.insert().values(
                client_id=env["user"].user_id,
                funnel_id=intent,
                stage="created",
                recorded_at=env["clock"].at - timedelta(minutes=1),
                order_id=first.order_id,
            )
        )
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=first.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=env["clock"].at,
                created_at=env["clock"].at,
            )
        )
    assert (await follow.state(env["user"].user_id))["stop_reason"] == "paid"
    env["clock"].at += timedelta(minutes=1)
    late = await follow.record_activity(
        env["user"].user_id, "brief_opened", intent_id=intent
    )
    assert late["stop_reason"] == "paid"
    assert (await follow.state(env["user"].user_id))["next_stage"] is None


@pytest.mark.asyncio
async def test_paid_customer_optout_stays_in_force_for_new_orders(intake_env):
    env = intake_env
    follow = services(env)["client_followup_service"]
    first = await order(env)
    await follow.record_activity(
        env["user"].user_id, "order_created", first.order_id
    )
    await follow.optout(env["user"].user_id)
    await follow.record_paid(env["user"].user_id, first.order_id)
    env["clock"].at += timedelta(minutes=1)
    second = await order(env)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(OrderModel)
            .where(OrderModel.order_id == second.order_id)
            .values(created_at=env["clock"].at)
        )
    current = await follow.record_activity(
        env["user"].user_id, "order_created", second.order_id
    )
    assert current["opted_out"] is True
    assert (
        await follow.record_activity(
            env["user"].user_id, "brief_opened", intent_id=uuid4()
        )
    )["opted_out"] is True
    assert (await follow.state(env["user"].user_id))["next_stage"] is None
    env["clock"].at += timedelta(hours=72)
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 0
    assert receiver.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_series", [False, True])
async def test_late_order_activity_cannot_restart_reminders_after_payment(
    intake_env, existing_series
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    owned = await order(env)
    earlier = env["clock"].at - timedelta(minutes=1)
    with Session(env["pg"]) as db, db.begin():
        db.add(
            PaymentModel(
                payment_id=uuid4(),
                order_id=owned.order_id,
                provider="test",
                status="paid",
                amount=100,
                currency="RUB",
                external_id=str(uuid4()),
                paid_at=earlier,
                created_at=earlier,
            )
        )
    if existing_series:
        await follow.record_activity(env["user"].user_id, "menu")
    result = await follow.record_activity(
        env["user"].user_id, "order_created", owned.order_id
    )
    assert result["stop_reason"] == "paid"
    assert (await follow.state(env["user"].user_id))["next_stage"] is None
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 0
    assert receiver.messages == []


@pytest.mark.asyncio
async def test_multiple_orders_one_series_max_and_double_dispatch(intake_env):
    from ugc_bot.application.native_principal_ports import (
        AuthenticatedMessengerPrincipal,
    )

    env = intake_env
    follow = services(env)["client_followup_service"]
    first, second = await order(env), await order(env)
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == env["user"].user_id)
            .values(max_id="999999", messenger_type="max")
        )
    principal = AuthenticatedMessengerPrincipal(
        env["user"].user_id, "max", "999999"
    )
    series = await follow.record_activity(
        env["user"].user_id,
        "order_created",
        first.order_id,
        principal=principal,
    )
    next_series = await follow.record_activity(
        env["user"].user_id,
        "order_created",
        second.order_id,
        principal=principal,
    )
    assert (
        next_series["series_id"] == series["series_id"]
        and next_series["order_id"] == second.order_id
    )
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    sender = worker(env, receiver)
    job = await sender.prepare()
    assert job
    assert await sender.deliver(job)
    assert not await sender.deliver(job)
    assert len(receiver.messages) == 1 and receiver.messages[0].channel == "max"
    assert receiver.messages[0].address_kind == "user_id"
    assert str(second.order_id) in receiver.messages[0].action_url


@pytest.mark.asyncio
async def test_admin_removed_before_send_and_no_admin_keeps_pending(intake_env):
    env = intake_env
    support = services(env)["order_support_service"]
    owned = await order(env)
    command = SupportInput(
        order_id=owned.order_id,
        operation_key="pending",
        reason="Why",
        contact_reference="@me",
    )
    result = await support.create(env["user"].user_id, command)
    with Session(env["pg"]) as db, db.begin():
        db.execute(update(UserModel).values(admin=False))
    receiver = Receiver(env)
    assert await worker(env, receiver).run_once() == 0
    assert [
        row
        for row in rows(env, REQUESTS)
        if row["request_id"] == result["request_id"]
    ][0]["expanded_at"] is None
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == env["admin"].user_id)
            .values(admin=True)
        )
    job = await worker(env, receiver).prepare()
    assert job
    with Session(env["pg"]) as db, db.begin():
        db.execute(
            update(UserModel)
            .where(UserModel.user_id == env["admin"].user_id)
            .values(admin=False)
        )
    assert not await worker(env, receiver).deliver(job)
    assert receiver.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["optout", "paid", "activity", "blocked"])
async def test_followup_rechecks_changes_during_message_preparation(
    intake_env, change
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    owned = await order(env)
    series = await follow.record_activity(
        env["user"].user_id, "order_created", owned.order_id
    )
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    delivery = worker(env, receiver)

    async def change_while_preparing(_current):
        if change == "optout":
            await follow.optout(env["user"].user_id)
        elif change == "activity":
            await follow.record_activity(env["user"].user_id, "brief_changed")
        else:
            with Session(env["pg"]) as db, db.begin():
                if change == "blocked":
                    db.execute(
                        update(UserModel)
                        .where(UserModel.user_id == env["user"].user_id)
                        .values(status="blocked")
                    )
                else:
                    db.add(
                        PaymentModel(
                            payment_id=uuid4(),
                            order_id=owned.order_id,
                            provider="test",
                            status="paid",
                            amount=100,
                            currency="RUB",
                            external_id=str(uuid4()),
                            paid_at=env["clock"].at,
                        )
                    )
        return

    delivery.offer_loader = change_while_preparing
    job = await delivery.prepare()
    assert job is not None
    assert not await delivery.deliver(job)
    assert receiver.messages == []
    current = next(
        row
        for row in rows(env, JOBS)
        if row["series_id"] == series["series_id"] and row["stage"] == 1
    )
    assert current["state"] == ("ready" if change == "activity" else "obsolete")


@pytest.mark.asyncio
async def test_preparation_failure_retries_with_delay_and_limit(intake_env):
    env = intake_env
    follow = services(env)["client_followup_service"]
    series = await follow.record_activity(env["user"].user_id, "menu")
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    delivery = worker(env, receiver)

    async def failed_preparation(_current):
        raise RuntimeError("temporary local failure")

    delivery.offer_loader = failed_preparation
    for attempt in range(3):
        assert await delivery.run_once() == 1
        current = next(
            row
            for row in rows(env, JOBS)
            if row["series_id"] == series["series_id"] and row["stage"] == 1
        )
        assert current["state"] == ("ready" if attempt < 2 else "failed")
        if attempt < 2:
            assert await delivery.run_once() == 0
            env["clock"].at = current["due_at"]
    assert not receiver.messages


@pytest.mark.asyncio
async def test_changed_address_before_transport_is_retried(intake_env):
    env = intake_env
    follow = services(env)["client_followup_service"]
    series = await follow.record_activity(env["user"].user_id, "menu")
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    delivery = worker(env, receiver)
    repository = delivery.repository

    class ChangedAddress:
        def __getattr__(self, name):
            return getattr(repository, name)

        async def eligible(self, job, at, *, session, mark_sending=True):
            result = await repository.eligible(
                job, at, session=session, mark_sending=mark_sending
            )
            if result is not None and mark_sending:
                result["address"] = "changed-address"
            return result

    delivery.repository = ChangedAddress()
    assert await delivery.run_once() == 0
    current = next(
        row
        for row in rows(env, JOBS)
        if row["series_id"] == series["series_id"] and row["stage"] == 1
    )
    assert current["state"] == "ready"
    assert current["due_at"] == env["clock"].at + timedelta(seconds=30)
    assert not receiver.messages


@pytest.mark.asyncio
async def test_expired_preparation_lease_is_retried_without_losing_followup(
    intake_env,
):
    env = intake_env
    follow = services(env)["client_followup_service"]
    series = await follow.record_activity(env["user"].user_id, "menu")
    env["clock"].at += timedelta(hours=1)
    receiver = Receiver(env)
    delivery = worker(env, receiver)
    job = await delivery.prepare()

    async def slow_preparation(_current):
        env["clock"].at += timedelta(seconds=11)

    delivery.offer_loader = slow_preparation
    assert not await delivery.deliver(job)
    current = next(
        row
        for row in rows(env, JOBS)
        if row["series_id"] == series["series_id"] and row["stage"] == 1
    )
    assert current["state"] == "ready"
    assert current["due_at"] == env["clock"].at + timedelta(seconds=30)
    assert not receiver.messages
    env["clock"].at = current["due_at"]
    delivery.offer_loader = None
    assert await delivery.run_once() == 1
    assert len(receiver.messages) == 1


@pytest.mark.asyncio
async def test_rate_limit_retries_after_delay_with_limit(
    intake_env,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    from ugc_bot.infrastructure.messenger.notice_receipts import (
        TelegramNoticeReceipts,
    )

    env = intake_env
    follow = services(env)["client_followup_service"]
    series = await follow.record_activity(env["user"].user_id, "menu")
    env["clock"].at += timedelta(hours=1)
    error = TelegramRetryAfter(
        method=SendMessage(chat_id=123, text="test"),
        message="limited",
        retry_after=120,
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    delivery = worker(env, TelegramNoticeReceipts(bot))
    for attempt in range(3):
        assert await delivery.run_once() == 1
        current = next(
            row
            for row in rows(env, JOBS)
            if row["series_id"] == series["series_id"] and row["stage"] == 1
        )
        assert current["state"] == ("ready" if attempt < 2 else "failed")
        if attempt < 2:
            assert current["due_at"] >= env["clock"].at + timedelta(seconds=120)
            assert await delivery.run_once() == 0
            env["clock"].at = current["due_at"]
    assert bot.send_message.await_count == 3
