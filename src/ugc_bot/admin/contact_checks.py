"""Private order annotations, deliberately outside dispatch and scoring."""

from collections import defaultdict
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import select
from starlette.responses import RedirectResponse

from ugc_bot.admin.auth import admin_login_redirect
from ugc_bot.application.services.contact_checks import report
from ugc_bot.application.services.order_work_results import result_title
from ugc_bot.infrastructure.db.contact_checks import CASES, JOBS, PAST_FEEDBACK
from ugc_bot.infrastructure.db.models import BloggerRatingModel, OrderModel
from ugc_bot.infrastructure.db.order_result_models import WORK_RESULTS
from ugc_bot.infrastructure.db.repositories.order_result_contacts import (
    confirmed_order_contacts,
)


def register_work_reviews(app, auth, require_action_token, templates, config):
    from ugc_bot.domain.work_completion import REVIEW
    from ugc_bot.infrastructure.db.work_cycles import CYCLES

    @app.get("/admin/work-reviews")
    async def work_reviews(request: Request):
        if not await auth.authenticate(request):
            return admin_login_redirect(request)
        service = request.app.state.order_work_results
        rows = []
        if service:
            c = CYCLES.c
            async with service.transactions.transaction() as db:
                rows = (
                    (
                        await db.execute(
                            select(
                                c.order_id,
                                c.creator_id,
                                c.phase,
                                c.started_at,
                                OrderModel.offer_text,
                            )
                            .join(OrderModel, OrderModel.order_id == c.order_id)
                            .where(c.phase.in_(REVIEW), c.retired_at.is_(None))
                            .order_by(c.started_at)
                        )
                    )
                    .mappings()
                    .all()
                )
        return templates.TemplateResponse(
            request,
            "work_reviews.html",
            {"rows": rows},
            headers={"Cache-Control": "no-store"},
        )

    @app.post(
        "/admin/orders/{order_id}/creators/{creator_id}/review/{cycle_id}"
    )
    async def review_work(
        request: Request, order_id: UUID, creator_id: UUID, cycle_id: UUID
    ):
        if not await auth.authenticate(request):
            return admin_login_redirect(request)
        await require_action_token(request)
        form = await request.form()
        action, note = form.get("decision"), form.get("note")
        if not isinstance(action, str) or not isinstance(note, str):
            raise HTTPException(400, "Укажите решение и причину.")
        service = request.app.state.order_work_results
        if not service:
            raise HTTPException(503, "Итоги недоступны.")
        try:
            await service.review(
                order_id,
                creator_id,
                cycle_id,
                action,
                note,
                f"admin:{config.admin.admin_username}",
            )
        except ValueError:
            raise HTTPException(
                409, "Проверьте итог и причину решения."
            ) from None
        return RedirectResponse(
            str(request.url_for("admin_order_detail", order_id=order_id))
            + "#work-results",
            status_code=303,
        )


def register_contact_checks(app, auth, require_action_token):
    @app.post("/admin/orders/{order_id}/creators/{creator_id}/contact")
    async def admin_contact_report(
        request: Request, order_id: UUID, creator_id: UUID
    ):
        if not await auth.authenticate(request):
            return admin_login_redirect(request)
        await require_action_token(request)
        service = request.app.state.order_work_results
        if service is None:
            raise HTTPException(503, "Проверка связи недоступна.")
        note = (await request.form()).get("note", "")
        if not isinstance(note, str):
            raise HTTPException(400, "Проверьте текст заметки.")
        try:
            message = await report(
                service, order_id, creator_id, admin=True, note=note
            )
        except (ValueError, PermissionError):
            raise HTTPException(
                409, "Проверьте передачу контакта и длину заметки."
            ) from None
        request.session["creator_transfer_result"] = {
            "order_id": str(order_id),
            "message": message,
        }
        return RedirectResponse(
            str(request.url_for("admin_order_detail", order_id=order_id)),
            status_code=303,
        )


def case_entry(row, jobs):
    status = row["outcome"]
    label = {
        "resolved": "Связь восстановлена",
        "refused": "Блогер отказался",
        "timeout": "Закрыто без санкций · заказчик не ответил",
        "no_answer": "Заказчик подтвердил отсутствие ответа",
    }.get(status, "Проверяем связь")
    details = [
        "Сообщил администратор"
        if row["source"] == "admin"
        else "Сообщил заказчик"
    ]
    if row["creator_answer"] == "replied":
        details.append("Блогер сообщил, что ответил")
    if row["early_no_at"]:
        details.append("При первой проверке заказчик ответ не подтвердил")
    if status == "refused" and "refused" in jobs and not jobs["refused"]:
        details.append("Отправка отказа заказчику не подтверждена")
    if not status:
        if "final" in jobs:
            label = "Нет подтверждения от заказчика"
        if "warn" in jobs and not jobs["warn"]:
            details.append("Отправка блогеру не подтверждена")
        if "final" in jobs and not jobs["final"]:
            details.append("Отправка вопроса заказчику не подтверждена")
    return dict(
        order_id=row["order_id"],
        at=row["opened_at"],
        kind=status or "pending",
        note=row["note"],
        noted_at=row["noted_at"],
        creator_at=row["creator_at"],
        closed_at=row["closed_at"],
        details=" · ".join(details),
        label=label,
    )


def summarize(entries):
    counts = []
    for kind, label in [
        ("no_answer", "Без ответа"),
        ("refused", "Отказы"),
        ("low", "Низкие оценки"),
        ("problem", "Замечания"),
        ("pending", "Без подтверждения"),
        ("timeout", "Закрыто без санкций"),
        ("archive", "Прошлые отзывы"),
    ]:
        n = len({e["order_id"] for e in entries if e["kind"] == kind})
        if n:
            counts.append(f"{label} · {n}")
    alert = any(
        e["kind"] not in ("resolved", "pending", "archive", "timeout")
        for e in entries
    )
    summary = " · ".join(counts) or "Связь восстановлена"
    return dict(
        summary=("⚠ " if alert else "") + summary,
        alert=alert,
        entries=sorted(
            entries,
            key=lambda e: e["at"] or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        ),
    )


def delivery_history(job):
    title = {
        "warn": "Блогеру",
        "early": "Первый вопрос",
        "final": "Вопрос через 24 часа",
        "refused": "Отказ",
    }[job["kind"]]
    state = (
        "доставлено после повтора"
        if job["sent_at"]
        else "отправка не подтверждена"
    )
    if job["retry_at"] and not job["sending"]:
        state += ", назначен повтор"
    if (
        job["alert_attempts"]
        and not job["alert_at"]
        and not job["alert_sent_at"]
    ):
        state += ", оповещение администратора не подтверждено"
    if job["alert_sent_at"]:
        state += ", администратор уведомлён"
    return f"{title} — {state} ({', '.join(job['errors'].split())})"


async def histories(db, ids):
    if not ids:
        return {}
    entries = defaultdict(list)
    cases = (
        (await db.execute(select(CASES).where(CASES.c.creator_id.in_(ids))))
        .mappings()
        .all()
    )
    jobs = defaultdict(dict)
    failures = defaultdict(list)
    if cases:
        for job in (
            await db.execute(
                select(JOBS).where(
                    JOBS.c.case_id.in_([r["id"] for r in cases]),
                    JOBS.c.claimed_at.is_not(None),
                )
            )
        ).mappings():
            jobs[job["case_id"]][job["kind"]] = job["sent_at"]
            if job["errors"]:
                failures[job["case_id"]].append(delivery_history(job))
    for row in cases:
        entry = case_entry(row, jobs[row["id"]])
        entry["details"] = " · ".join([entry["details"], *failures[row["id"]]])
        entries[row["creator_id"]].append(entry)
    for previous in (
        await db.execute(
            select(PAST_FEEDBACK).where(PAST_FEEDBACK.c.creator_id.in_(ids))
        )
    ).mappings():
        score = previous["score"]
        entries[previous["creator_id"]].append(
            dict(
                order_id=previous["order_id"],
                at=previous["recorded_at"],
                kind="archive",
                label=f"Прежняя оценка · {score}/5"
                if score
                else "Прежнее замечание",
                details=previous["comment"],
            )
        )
    rating = BloggerRatingModel
    for item in await db.scalars(
        select(rating).where(rating.blogger_id.in_(ids), rating.score <= 3)
    ):
        entries[item.blogger_id].append(
            dict(
                order_id=item.order_id,
                at=item.updated_at or item.created_at,
                kind="low",
                label=f"Оценка за заказ · {item.score}/5",
                details=item.comment,
            )
        )
    work = WORK_RESULTS.c
    for result in (
        await db.execute(
            select(WORK_RESULTS).where(
                work.creator_id.in_(ids),
                (work.client_rating <= 3) | (work.client_answer == "problem"),
            )
        )
    ).mappings():
        score = result["client_rating"]
        entries[result["creator_id"]].append(
            dict(
                order_id=result["order_id"],
                at=result["client_answered_at"],
                kind="low" if score else "problem",
                label=f"Оценка работы · {score}/5"
                if score
                else "Замечание заказчика",
                details=result["client_reason"],
            )
        )
    return {key: summarize(value) for key, value in entries.items()}


async def annotate(db, rows, order_id):
    manual = set()
    if any(r.get("profile_id") and r["source"] == "manual" for r in rows):
        contacts = confirmed_order_contacts(
            select(OrderModel.order_id).where(OrderModel.order_id == order_id)
        ).subquery()
        manual = set(await db.scalars(select(contacts.c.creator_id)))
    summaries = await histories(
        db, [UUID(r["creator_id"]) for r in rows if r.get("profile_id")]
    )
    for row in rows:
        if not row.get("profile_id"):
            continue
        history = summaries.get(UUID(row["creator_id"]))
        row["history"] = history
        row["can_report"] = row["delivered"] and (
            row["source"] != "manual" or UUID(row["creator_id"]) in manual
        )
        if history:
            row["incident"] = next(
                (
                    e
                    for e in history["entries"]
                    if e["order_id"] == order_id
                    and e["kind"] not in ("low", "problem", "archive")
                ),
                None,
            )


async def user_history(request, user_id):
    service = getattr(request.app.state, "order_work_results", None)
    if service is None:
        return None
    async with service.transactions.transaction() as db:
        history = (await histories(db, [user_id])).get(user_id)
        if not history:
            return None
        ids = {e["order_id"] for e in history["entries"]}
        titles = {
            row["order_id"]: result_title(row)
            for row in (
                await db.execute(
                    select(
                        OrderModel.order_id,
                        OrderModel.offer_text,
                        OrderModel.creator_offer_card,
                    ).where(OrderModel.order_id.in_(ids))
                )
            ).mappings()
        }
        for entry in history["entries"]:
            entry["title"] = titles.get(entry["order_id"], "Заказ")
        return history
