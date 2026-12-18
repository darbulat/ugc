"""No external delivery, even in the PostgreSQL end-to-end scenarios."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from tests.postgres_financial.test_manual_creator_transfers import setup
from tests.postgres_financial.test_order_intake import intake_env
from tests.postgres_financial.test_telegram_order_summary import fake_telegram
from ugc_bot.admin.contact_checks import annotate, histories
from ugc_bot.application.contact_buttons import decode_contact
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.contact_checks import answer, report
from ugc_bot.application.services.order_work_results import OrderWorkResults
from ugc_bot.bot.telegram.contact_checks import deliver
from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS
from ugc_bot.infrastructure.db.models import BloggerRatingModel, UserModel
from ugc_bot.infrastructure.db.order_result_models import WORK_RESULTS
from ugc_bot.infrastructure.db.repositories.order_work_results import (
    OrderWorkResultsRepository,
)
from ugc_bot.infrastructure.messenger.notice_receipts import _card

__all__ = ["intake_env"]


@pytest.mark.asyncio
async def test_reserve_check_has_one_warning_and_never_changes_selection(
    intake_env,
):
    env = intake_env
    transfers, transport, oid, candidates, _, client, _ = await setup(
        env, closed=True
    )
    cid = candidates[0]
    clock = env["clock"]
    service = OrderWorkResults(
        OrderWorkResultsRepository(), transfers.transactions, clock
    )
    with pytest.raises(PermissionError):
        await report(service, oid, cid, principal=client)
    await transfers.send(oid, cid, operator="admin")
    async with service.transactions.transaction() as db:
        blogger = await db.get(UserModel, cid)
        blogger.telegram = "example_creator"
    button = _card(transport.send.call_args.args[0]).callbacks[0]
    assert decode_contact(button.data) == (oid, cid) and len(button.data) <= 64
    creator = AuthenticatedMessengerPrincipal(
        cid, "telegram", str(cid.int % 10**12 + 1)
    )
    with pytest.raises(PermissionError):
        await report(service, oid, cid, principal=creator)
    await asyncio.gather(
        report(service, oid, cid, principal=client),
        report(service, oid, cid, admin=True, note="private"),
    )
    bot = fake_telegram()
    await asyncio.gather(deliver(service, bot), deliver(service, bot))
    bot.send_message.assert_awaited_once()
    warning = bot.send_message.call_args.kwargs
    assert warning["chat_id"] == int(creator.external_id)
    assert "private" not in warning["text"]
    assert "@example_creator" not in warning["text"]
    data = warning["reply_markup"].inline_keyboard[0][0].callback_data
    case = UUID(data.split(":")[-1])
    with pytest.raises(PermissionError):
        await answer(service, client, case, "warn", "refused")
    with pytest.raises(PermissionError):
        await answer(service, client, case, "final", "no")
    await answer(service, creator, case, "warn", "replied")
    await answer(service, creator, case, "warn", "refused")
    await deliver(service, bot)
    assert bot.send_message.call_args.kwargs["chat_id"] == int(
        client.external_id
    )
    label = "creator @example_creator (контакт от "
    assert label in bot.send_message.call_args.kwargs["text"]
    await answer(service, client, case, "early", "no")
    clock.at += timedelta(hours=23, minutes=59)
    await deliver(service, bot)
    assert bot.send_message.await_count == 2
    clock.at += timedelta(minutes=1)
    await deliver(service, bot)
    await deliver(service, bot)
    assert bot.send_message.await_count == 3
    assert label in bot.send_message.call_args.kwargs["text"]
    async with service.transactions.transaction() as db:
        history = (await histories(db, [cid]))[cid]
        assert not history["alert"]
        assert history["entries"][0]["note"] == "private"
        assert history["entries"][0]["kind"] == "pending"
    await answer(service, client, case, "final", "no")
    await answer(service, client, case, "early", "yes")
    clock.at += timedelta(days=365)
    async with service.transactions.transaction() as db:
        rows = [
            dict(
                creator_id=str(cid),
                profile_id=cid,
                delivered=False,
                source=None,
            ),
            dict(creator_id="instagram:external", profile_id=None),
        ]
        await annotate(db, rows, uuid4())
        assert rows[0]["history"]["summary"] == "⚠ Без ответа · 1"
        assert not rows[0]["can_report"]
        assert (await db.get(UserModel, cid)).status == "active"
        rows[0].update(delivered=True, source="reserve")
        await annotate(db, rows, oid)
        assert rows[0]["can_report"]
        assert rows[0]["incident"]["kind"] == "no_answer"
        assert not await db.scalar(
            select(BloggerRatingModel.score).where(
                BloggerRatingModel.blogger_id == cid
            )
        )
        assert not await db.scalar(
            select(WORK_RESULTS.c.client_answer).where(
                WORK_RESULTS.c.order_id == oid, WORK_RESULTS.c.creator_id == cid
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False])
async def test_resolution_cancels_the_next_question(intake_env, refused):
    env = intake_env
    transfers, _, oid, candidates, _, client, _ = await setup(env, closed=True)
    cid = candidates[0]
    await transfers.send(oid, cid, operator="admin")
    service = OrderWorkResults(
        OrderWorkResultsRepository(), transfers.transactions, env["clock"]
    )
    await report(service, oid, cid, admin=True)
    bot = fake_telegram()
    await deliver(service, bot)
    async with service.transactions.transaction() as db:
        blogger = await db.get(UserModel, cid)
        blogger.telegram = "@example_creator" if refused else None
        case = await db.scalar(
            select(CASES.c.id).where(CASES.c.order_id == oid)
        )
    creator = AuthenticatedMessengerPrincipal(
        cid, "telegram", str(cid.int % 10**12 + 1)
    )
    await answer(
        service, creator, case, "warn", "refused" if refused else "replied"
    )
    await deliver(service, bot)
    label = "creator @example_creator" if refused else "creator"
    assert f"{label} (контакт от " in bot.send_message.call_args.kwargs["text"]
    if not refused:
        await answer(service, client, case, "early", "yes")
    env["clock"].at += timedelta(days=2)
    await deliver(service, bot)
    assert bot.send_message.await_count == 2
    async with service.transactions.transaction() as db:
        assert (await histories(db, [cid]))[cid]["alert"] is refused


@pytest.mark.asyncio
async def test_feedback_archive_keeps_replaced_scores(
    intake_env,
):
    from sqlalchemy import update

    from ugc_bot.domain.enums import RaterRole

    transfers, _, oid, candidates, _, client, _ = await setup(
        intake_env, closed=True
    )
    cid = candidates[0]
    async with transfers.transactions.transaction() as db:
        await db.execute(
            WORK_RESULTS.insert().values(
                order_id=oid,
                creator_id=cid,
                client_answer="problem",
                client_answered_at=intake_env["clock"].now(),
                client_reason="Блогер не ответил",
            )
        )
        rating = BloggerRatingModel
        rid = uuid4()
        await db.execute(
            rating.__table__.insert().values(
                rating_id=rid,
                blogger_id=cid,
                order_id=oid,
                rater_id=client.user_id,
                rater_role=RaterRole.ADVERTISER,
                score=2,
                comment="Плохая связь",
            )
        )
        current = (await histories(db, [cid]))[cid]
        assert current["alert"]
        assert {e["kind"] for e in current["entries"]} == {"problem", "low"}
        await db.execute(
            update(rating)
            .where(rating.rating_id == rid)
            .values(score=5, comment=None)
        )
        await db.execute(
            update(WORK_RESULTS)
            .where(
                WORK_RESULTS.c.order_id == oid, WORK_RESULTS.c.creator_id == cid
            )
            .values(client_answer="worked", client_reason=None, client_rating=5)
        )
        old = (await histories(db, [cid]))[cid]
        assert not old["alert"]
        assert {e["details"] for e in old["entries"]} == {
            "Блогер не ответил",
            "Плохая связь",
        }
        assert (
            await db.scalar(select(rating.score).where(rating.rating_id == rid))
            == 5
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["retry", "answered", "exhausted", "crash", "rate", "permanent"]
)
async def test_contact_network_failure(intake_env, scenario):
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
    from aiogram.methods import SendMessage

    from ugc_bot.bot.telegram.contact_checks import claim

    env = intake_env
    transfers, _, oid, candidates, _, client, _ = await setup(env, closed=True)
    cid = candidates[0]
    await transfers.send(oid, cid, operator="admin")
    service = OrderWorkResults(
        OrderWorkResultsRepository(), transfers.transactions, env["clock"]
    )
    await report(service, oid, cid, admin=True)
    bot = fake_telegram()
    await deliver(service, bot)
    warning = bot.send_message.call_args.kwargs
    case = UUID(
        warning["reply_markup"]
        .inline_keyboard[0][0]
        .callback_data.split(":")[-1]
    )
    service.clock.at += timedelta(days=1)
    duty = env["admin"]

    async def run():
        await deliver(service, bot, duty.user_id, "https://example.test/admin")

    async def job():
        async with service.transactions.transaction() as db:
            return (
                (
                    await db.execute(
                        select(JOBS).where(
                            JOBS.c.case_id == case, JOBS.c.kind == "final"
                        )
                    )
                )
                .mappings()
                .one()
            )

    success = bot.send_message.side_effect
    seen = []

    def send(**kwargs):
        if kwargs["chat_id"] == int(client.external_id):
            seen.append(kwargs)
            if scenario == "rate" and len(seen) == 1:
                raise TelegramRetryAfter(
                    SendMessage(chat_id=1, text="x"), "private", 120
                )
            if scenario == "permanent":
                raise ValueError("private")
            if scenario == "exhausted" or (
                scenario != "crash" and len(seen) == 1
            ):
                raise TelegramNetworkError(
                    SendMessage(chat_id=1, text="x"), "private"
                )
        return success(**kwargs)

    bot.send_message.side_effect = send
    if scenario == "permanent":
        await deliver(service, bot, client.user_id)
        assert bot.send_message.await_count == 2 and (await job())["alert_at"]
        service.clock.at += timedelta(minutes=31)
        bot.send_message.side_effect = TimeoutError()
        await run()
        assert (await job())["alert_attempts"] == 1
        service.clock.at += timedelta(minutes=5)
        bot.send_message.side_effect = success
        await run()
        assert (await job())["alert_sent_at"]
        assert len(seen) == 1
        return
    if scenario == "rate":
        await run()
        assert (await job())["retry_at"] == service.clock.at + timedelta(
            seconds=120
        )
        service.clock.at += timedelta(minutes=2)
        await run()
        assert len(seen) == 2 and (await job())["sent_at"]
        return
    if scenario == "crash":
        assert await claim(service)
        service.clock.at += timedelta(minutes=5)
        await run()
        assert len(seen) == 1 and (await job())["sent_at"]
        assert "DeliveryTimeout" in (await job())["errors"]
        return
    await asyncio.gather(run(), run())
    assert len(seen) == 1
    assert (await job())["retry_at"] == service.clock.at + timedelta(minutes=1)
    if scenario == "answered":
        await answer(service, client, case, "final", "yes")
    service.clock.at += timedelta(minutes=1)
    await asyncio.gather(run(), run())
    if scenario == "answered":
        assert len(seen) == 1 and not (await job())["retry_at"]
        return
    assert len(seen) == 2 and seen[0] == seen[1]
    if scenario == "exhausted":
        assert (await job())["retry_at"] == service.clock.at + timedelta(
            minutes=5
        )
    service.clock.at += timedelta(minutes=6)
    await asyncio.gather(run(), run())
    await run()
    record = await job()
    assert "private" not in record["errors"]
    async with service.transactions.transaction() as db:
        history = (await histories(db, [cid]))[cid]
        assert "TelegramNetworkError" in history["entries"][0]["details"]
    if scenario == "retry":
        assert len(seen) == 2 and record["sent_at"]
        assert not record["alert_at"] and not record["alert_sent_at"]
    else:
        assert len(seen) == 3 and record["alert_sent_at"]
        assert not record["retry_at"] and not record["sent_at"]
        assert bot.send_message.await_count == 5
        alert = bot.send_message.call_args.kwargs
        assert alert["chat_id"] == int(duty.telegram_id)
        assert f"/orders/{oid}" in alert["text"]
        assert "TelegramNetworkError" in alert["text"]


@pytest.mark.asyncio
async def test_silence_is_unconfirmed_and_failed_warning_is_visible(intake_env):
    from types import SimpleNamespace

    from ugc_bot.admin.contact_checks import user_history

    transfers, _, oid, candidates, _, client, _ = await setup(
        intake_env, closed=True
    )
    cid = candidates[0]
    await transfers.send(oid, cid, operator="admin")
    service = OrderWorkResults(
        OrderWorkResultsRepository(),
        transfers.transactions,
        intake_env["clock"],
    )
    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(order_work_results=service))
    )
    assert not await user_history(req, cid)
    await report(service, oid, cid, principal=client)
    assert "Заметка" in await report(
        service, oid, cid, admin=True, note="private"
    )
    assert "уже" in await report(service, oid, cid, admin=True, note="ignored")
    with pytest.raises(ValueError):
        await report(service, oid, cid, principal=client, note="unauthorized")
    bot = fake_telegram()
    bot.send_message.side_effect = TimeoutError()
    await deliver(service, bot)
    await deliver(service, bot)
    bot.send_message.assert_awaited_once()
    service.clock.at += timedelta(days=2)
    await deliver(service, bot)
    service.clock.at += timedelta(days=400)
    await deliver(service, bot)
    assert bot.send_message.await_count == 2
    history = await user_history(req, cid)
    assert not history["alert"]
    (entry,) = history["entries"]
    assert entry["kind"] == "pending" and entry["note"] == "private"
    assert "Нет подтверждения" in entry["label"]
    assert "не подтверждена" in entry["details"]


def test_retry_migration_keeps_legacy_claims(financial_pg_engine):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    from tests.helpers.financial_environment import isolated_financial_database

    m = import_module(
        "ugc_bot.infrastructure.db.migrations.versions.0167_contact_retries"
    )
    url = financial_pg_engine.url.set(query={}).render_as_string(
        hide_password=False
    )
    with (
        isolated_financial_database(url) as engine,
        engine.begin() as db,
        Operations.context(MigrationContext.configure(db)),
    ):
        m.downgrade()
        db.execute(
            text("""
            INSERT INTO creator_contact_checks
            (id,order_id,creator_id,client_id,source,opened_at)
            VALUES(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                   gen_random_uuid(),'admin',now())
        """)
        )
        db.execute(
            text("""
            INSERT INTO creator_contact_notices(case_id,kind,due_at,claimed_at)
            SELECT id,'final',now(),now() FROM creator_contact_checks
        """)
        )
        m.upgrade()
        m.upgrade()
        row = db.execute(select(JOBS)).one()
        assert row.claimed_at and not row.retry_at and not row.alert_at
        assert row.attempts == 0 and not row.sending
        db.execute(JOBS.update().values(attempts=1))
        with pytest.raises(RuntimeError, match="Preserve contact"):
            m.downgrade()


@pytest.mark.asyncio
async def test_silence_is_neutral_only_72h_after_sent_final(intake_env):
    transfers, _, oid, candidates, _, client, _ = await setup(
        intake_env, closed=True
    )
    cid = candidates[0]
    await transfers.send(oid, cid, operator="admin")
    service = OrderWorkResults(
        OrderWorkResultsRepository(),
        transfers.transactions,
        intake_env["clock"],
    )
    await report(service, oid, cid, principal=client)
    bot = fake_telegram()
    await deliver(service, bot)
    service.clock.at += timedelta(days=5)
    await deliver(service, bot)
    service.clock.at += timedelta(hours=72, seconds=-1)
    await deliver(service, bot)
    async with service.transactions.transaction() as db:
        assert (await histories(db, [cid]))[cid]["entries"][0][
            "kind"
        ] == "pending"
    service.clock.at += timedelta(seconds=1)
    await asyncio.gather(deliver(service, bot), deliver(service, bot))
    async with service.transactions.transaction() as db:
        history = (await histories(db, [cid]))[cid]
        assert not history["alert"]
        assert history["entries"][0]["kind"] == "timeout"
    assert bot.send_message.await_count == 2
