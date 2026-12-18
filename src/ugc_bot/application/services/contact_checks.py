"""One private report per delivered contact. Never change selection or work."""

from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS
from ugc_bot.infrastructure.db.models import OrderModel
from ugc_bot.infrastructure.db.repositories.order_result_contacts import (
    confirmed_order_contacts,
)
from ugc_bot.infrastructure.db.work_cycles import CYCLES


async def contact(db, order_id, creator_id):
    orders = select(OrderModel.order_id).where(OrderModel.order_id == order_id)
    rows = confirmed_order_contacts(orders).subquery()
    return (
        await db.execute(
            select(rows.c.client_id, rows.c.contact_at).where(
                rows.c.creator_id == creator_id
            )
        )
    ).one_or_none()


async def enqueue(db, case_id, kind, due):
    await db.execute(
        insert(JOBS)
        .values(case_id=case_id, kind=kind, due_at=due)
        .on_conflict_do_nothing()
    )


async def report(
    service, order_id, creator_id, *, principal=None, admin=False, note=""
):
    note = note.strip()
    if len(note) > 500 or (not admin and (principal is None or note)):
        raise ValueError("invalid_contact_report")
    async with service.transactions.transaction() as db:
        if not admin:
            await service.verify(principal, session=db)
        handoff = await contact(db, order_id, creator_id)
        if not handoff or (
            not admin and handoff.client_id != principal.user_id
        ):
            raise PermissionError("contact_not_delivered")
        if await db.scalar(
            select(CYCLES.c.cycle_id).where(
                CYCLES.c.order_id == order_id,
                CYCLES.c.creator_id == creator_id,
                CYCLES.c.phase == "archive",
                CYCLES.c.retired_at.is_(None),
            )
        ):
            raise PermissionError("contact_archived")
        now = service.clock.now()
        case_id = await db.scalar(
            insert(CASES)
            .values(
                id=uuid4(),
                order_id=order_id,
                creator_id=creator_id,
                client_id=handoff.client_id,
                opened_at=now,
                source="admin" if admin else "client",
                note=note or None,
                noted_at=now if note else None,
            )
            .on_conflict_do_nothing()
            .returning(CASES.c.id)
        )
        if case_id is None:
            if note:
                saved = await db.scalar(
                    update(CASES)
                    .where(
                        CASES.c.order_id == order_id,
                        CASES.c.creator_id == creator_id,
                        CASES.c.note.is_(None),
                    )
                    .values(note=note, noted_at=now)
                    .returning(CASES.c.id)
                )
                if saved:
                    return "Заметка сохранена без повторной отправки."
            return "По этому контакту уже есть отметка."
        await enqueue(db, case_id, "warn", now)
        return "Отметка сохранена. Проверим связь через 24 часа."


def transition(row, kind, choice, now):
    if row["outcome"]:
        return {}, None, "Проверка уже завершена."
    if kind == "warn" and choice in ("replied", "refused"):
        if row["creator_answer"]:
            return {}, None, "Ваш ответ уже сохранён."
        changes = dict(creator_answer=choice, creator_at=now)
        if choice == "refused":
            changes.update(outcome="refused", closed_at=now)
            return changes, "refused", "Отказ сохранён. Сообщим заказчику."
        return changes, "early", "Спасибо! Уточним у заказчика."
    if kind in ("early", "final") and choice in ("yes", "no"):
        if choice == "yes":
            return (
                dict(outcome="resolved", closed_at=now),
                None,
                "Спасибо! Вопрос закрыт.",
            )
        if kind == "early":
            return (
                ({} if row["early_no_at"] else dict(early_no_at=now)),
                None,
                "Спросим ещё раз через 24 часа после предупреждения.",
            )
        return (
            dict(outcome="no_answer", closed_at=now),
            None,
            "Спасибо. Отметка о недоступности сохранена.",
        )
    raise ValueError("invalid_contact_answer")


async def answer(service, principal, case_id, kind, choice):
    async with service.transactions.transaction() as db:
        await service.verify(principal, session=db)
        row = (
            (
                await db.execute(
                    select(CASES).where(CASES.c.id == case_id).with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        side = "creator_id" if kind == "warn" else "client_id"
        if not row or row[side] != principal.user_id:
            raise PermissionError("contact_unavailable")
        handoff = await contact(db, row["order_id"], row["creator_id"])
        if not handoff or handoff.client_id != row["client_id"]:
            raise PermissionError("contact_unavailable")
        now = service.clock.now()
        if not row["outcome"]:
            from ugc_bot.domain.work_completion import WINDOW

            sent = await db.scalar(
                select(JOBS.c.sent_at).where(
                    JOBS.c.case_id == case_id, JOBS.c.kind == "final"
                )
            )
            if sent and sent + WINDOW <= now:
                await db.execute(
                    update(CASES)
                    .where(CASES.c.id == case_id)
                    .values(outcome="timeout", closed_at=now)
                )
                return "Проверка уже завершена без санкций."
        job = await db.scalar(
            select(JOBS.c.claimed_at).where(
                JOBS.c.case_id == case_id,
                JOBS.c.kind == kind,
                JOBS.c.due_at <= now,
            )
        )
        if not job:
            raise PermissionError("contact_not_requested")
        changes, followup, message = transition(row, kind, choice, now)
        if changes:
            await db.execute(
                update(CASES).where(CASES.c.id == case_id).values(**changes)
            )
        if followup:
            deadline = await db.scalar(
                select(JOBS.c.due_at).where(
                    JOBS.c.case_id == case_id, JOBS.c.kind == "final"
                )
            )
            if followup == "refused" or now < deadline:
                await enqueue(db, case_id, followup, now)
        return message


async def expire_silent_checks(db, now):
    """Only confirmed final questions count. An unanswered check is neutral."""
    from ugc_bot.domain.work_completion import WINDOW

    sent = select(JOBS.c.case_id).where(
        JOBS.c.kind == "final", JOBS.c.sent_at <= now - WINDOW
    )
    await db.execute(
        update(CASES)
        .where(CASES.c.outcome.is_(None), CASES.c.id.in_(sent))
        .values(outcome="timeout", closed_at=now)
    )
