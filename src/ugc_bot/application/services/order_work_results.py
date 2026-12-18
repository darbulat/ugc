"""Collect answers, confirm delivery and finalize one result per pair."""

from uuid import uuid4

from ugc_bot.application.native_principal_ports import require_current_principal
from ugc_bot.domain.publication_results import publication_url
from ugc_bot.domain.work_completion import (
    FINAL,
    REVIEW,
    SIDES,
    decision,
    disputed,
)
from ugc_bot.infrastructure.db.repositories.invite_handoff import (
    public_telegram,
)

ANSWERS = frozenset(("worked", "working", "not_agreed", "problem"))
TERMINAL = frozenset(("worked", "not_agreed", "problem"))


def _snapshot(row):
    return {
        k: str(v) if v is not None else None
        for k, v in row.items()
        if k.endswith(("_answer", "_answered_at", "_reason", "_rating"))
        or k == "url"
    }


def result_state(row):
    if row.get("phase") == "archive":
        return "archive"
    if row.get("financial_assignment_id"):
        return "worked"
    if row.get("contract_handled") and not row.get("phase"):
        return "contract"
    if row.get("phase"):
        return row["phase"]
    creator, client = row["creator_answer"], row["client_answer"]
    if disputed({creator, client} - {None}, row["url"]):
        return "problem"
    if "working" in (creator, client):
        return "working"
    if creator != client:
        return "confirming"
    if "worked" in (creator, client) or row["url"]:
        return "worked"
    if "not_agreed" in (creator, client):
        return "not_agreed"
    return "waiting"


def result_title(row):
    card = row["creator_offer_card"] or {}
    title = card.get("title") or card.get("task") or row["offer_text"] or ""
    title = " ".join(title.split())
    if not title or title.startswith(("http://", "https://")):
        return "Заказ на контент"
    return title[:80]


class OrderWorkResults:
    def __init__(self, repository, transactions, clock):
        self.repository = repository
        self.transactions = transactions
        self.clock = clock

    async def verify(self, principal, *, session):
        user = await self.repository.user(principal.user_id, session=session)
        if user is None or user.status not in {
            "active",
            "pause",
            "bot_blocked",
        }:
            raise PermissionError("order_work_result_not_found")
        require_current_principal(
            principal,
            principal.user_id,
            user.user_id,
            user.telegram_id,
            user.max_id,
        )

    @staticmethod
    def render(row, actor_id):
        side = "client" if actor_id == row["client_id"] else "creator"
        other = "creator" if side == "client" else "client"
        return dict(
            order_id=row["order_id"],
            creator_id=row["creator_id"],
            creator_name=row["creator_name"],
            creator_telegram=(
                public_telegram(row.get("creator_telegram"))
                if side == "client"
                else None
            ),
            role=side,
            title=result_title(row),
            url=row["url"],
            contact_at=row["contact_at"],
            state=result_state(row),
            answer=row[f"{side}_answer"],
            other_answer=row[f"{other}_answer"],
            reason=row[f"{side}_reason"],
            rating=row[f"{side}_rating"],
        )

    async def list(self, principal, order_id, *, session):
        await self.verify(principal, session=session)
        return [
            self.render(row, principal.user_id)
            for row in await self.repository.list(
                principal.user_id, order_id, session=session
            )
        ]

    async def answer(
        self,
        principal,
        order_id,
        creator_id,
        *,
        answer=None,
        url=None,
        reason=None,
        rating=None,
        session,
    ):
        await self.verify(principal, session=session)
        order = await self.repository.lock_order(order_id, session=session)
        row = (
            await self.repository.get(order_id, creator_id, session=session)
            if order is not None
            else None
        )
        if row is None or principal.user_id not in (
            row["client_id"],
            creator_id,
        ):
            raise PermissionError("order_work_result_not_found")
        side = "client" if principal.user_id == row["client_id"] else "creator"
        if row.get("phase") == "archive":
            raise ValueError("work_result_already_recorded")
        if row.get("cycle_client") and row["cycle_client"] != row["client_id"]:
            raise PermissionError("order_work_result_not_found")
        now = self.clock.now()
        changes = self._changes(
            row,
            side,
            principal.user_id,
            answer,
            url,
            reason,
            rating,
            now,
        )
        outcome_changed = f"{side}_answer" in changes
        if outcome_changed and (
            (row.get("cycle_id") and decision(row, now)[0] in FINAL)
            or row.get("contract_handled")
            or row.get("financial_assignment_id")
            or row.get("phase") in FINAL | REVIEW
        ):
            raise ValueError("work_result_already_recorded")
        if (
            outcome_changed
            and not row.get("cycle_id")
            and any(row[f"{s}_answer"] for s in SIDES)
        ):
            # Preserve a pre-migration answer even if it is edited before the
            # first scheduler pass.
            row = dict(row)
            await self._cycle(row, now, session)
        if changes:
            await self.repository.save(
                order_id, creator_id, changes, session=session
            )
        updated = dict(row) | changes
        if outcome_changed:
            await self._cycle(updated, now, session, restart=True)
        elif changes and row.get("cycle_id"):
            await self.repository.store_cycle(
                row,
                dict(cycle_id=row["cycle_id"], snapshot=_snapshot(updated)),
                now,
                session=session,
            )
        return self.render(updated, principal.user_id)

    async def _cycle(
        self, row, now, session, *, restart=False, renewed=False, claim=False
    ):
        values = {}
        if restart or not row.get("cycle_id"):
            values = dict(
                cycle_id=uuid4(),
                started_at=now,
                renewed=renewed,
                snapshot=_snapshot(row),
                creator_claim=None,
                client_claim=None,
                creator_sent=None,
                client_sent=None,
                phase=None,
            )
        else:
            values["cycle_id"] = row["cycle_id"]
        current = row | values
        phase, due = decision(current, now)
        sends = []
        if claim and phase in ("confirming", "waiting") and due <= now:
            for side in SIDES:
                if current[f"{side}_answer"] is None and not current.get(
                    f"{side}_claim"
                ):
                    values[f"{side}_claim"] = now
                    sends.append(side)
            phase, due = decision(current | values, now)
        values.update(
            phase=phase,
            next_at=due,
            finished_at=now if phase in FINAL else None,
        )
        await self.repository.store_cycle(row, values, now, session=session)
        row.update(values)
        return sends

    async def review(self, oid, cid, cycle_id, action, note, operator):
        """An operator can request new evidence, never grant a bonus."""
        if (
            action not in ("retry", "close")
            or not 1 <= len(note.strip()) <= 500
        ):
            raise ValueError("invalid_review")
        repo = self.repository
        async with self.transactions.transaction() as session:
            await repo.lock_order(oid, session=session)
            current = await repo.get(oid, cid, session=session)
            if (
                not current
                or current["cycle_id"] != cycle_id
                or current["phase"] not in REVIEW
                or current["financial_assignment_id"]
                or current["cycle_client"] != current["client_id"]
            ):
                raise ValueError("work_result_unavailable")
            row = dict(current)
            now = self.clock.now()
            review = dict(
                cycle_id=cycle_id, review_note=note.strip(), reviewer=operator
            )
            if action == "close":
                review.update(phase="silent", finished_at=now)
            await repo.store_cycle(row, review, now, session=session)
            if action == "retry":
                if row["phase"] == "problem":
                    # Preserve both contested answers in the retired generation.
                    changes = {
                        f"{s}_{k}": None
                        for s in SIDES
                        for k in ("answer", "answered_at", "reason", "rating")
                    }
                    await repo.save(oid, cid, changes, session=session)
                    row.update(changes)
                await self._cycle(row, now, session, restart=True, renewed=True)

    @staticmethod
    def _pending(row, now):
        if row.get("financial_assignment_id") or row.get("contract_handled"):
            return False
        return not row.get("cycle_id") or (
            row["next_at"] and row["next_at"] <= now
        )

    async def prepare(self, order_id):
        """Serialize with both participants. Group client reminders by order."""
        async with self.transactions.transaction() as session:
            repo = self.repository
            if not await repo.lock_order(order_id, session=session):
                return []
            now = self.clock.now()
            jobs = {}
            for original in await repo.for_order(order_id, session=session):
                row = dict(original)
                if not self._pending(row, now):
                    continue
                if (
                    row.get("cycle_client")
                    and row["cycle_client"] != row["client_id"]
                ):
                    await repo.store_cycle(
                        row,
                        dict(
                            cycle_id=row["cycle_id"],
                            phase="problem",
                            next_at=None,
                        ),
                        now,
                        session=session,
                    )
                    continue
                phase, due = decision(row, now)
                renew = phase == "working" and due <= now
                if renew:
                    if not row.get("cycle_id"):
                        await self._cycle(row, now, session)
                    changes = {
                        f"{s}_{field}": None
                        for s in SIDES
                        if row[f"{s}_answer"] == "working"
                        for field in ("answer", "answered_at")
                    }
                    await repo.save(
                        order_id, row["creator_id"], changes, session=session
                    )
                    row.update(changes)
                for side in await self._cycle(
                    row, now, session, restart=renew, renewed=renew, claim=True
                ):
                    jobs.setdefault((side, row[f"{side}_id"]), []).append(row)
            return [(side, rows) for (side, _), rows in jobs.items()]

    @staticmethod
    def _changes(row, side, actor_id, answer, url, reason, rating, at):
        current = row[f"{side}_answer"]
        if url is not None:
            url = publication_url(url)
            if answer not in (None, "worked"):
                raise ValueError("work_result_link_requires_success")
            answer = "worked"
        if answer is not None and answer not in ANSWERS:
            raise ValueError("invalid_work_result_answer")
        if answer == "working" and current in TERMINAL:
            raise ValueError("work_result_already_recorded")
        answer = answer or current
        changes = {}
        if current != answer:
            changes[f"{side}_answer"] = answer
            changes[f"{side}_answered_at"] = at
            changes[f"{side}_reason"] = None
            changes[f"{side}_rating"] = None
        if url is not None and url != row["url"]:
            if row["url"]:
                raise ValueError("work_result_link_already_recorded")
            changes.update(url=url, url_saved_at=at, url_saved_by=str(actor_id))
        return changes | OrderWorkResults._feedback(
            row, side, answer, reason, rating
        )

    @staticmethod
    def _feedback(row, side, answer, reason, rating):
        changes = {}
        if reason is not None:
            reason = reason.strip()
            if answer not in {"not_agreed", "problem"} or len(reason) > 500:
                raise ValueError("invalid_work_result_reason")
            if reason != row[f"{side}_reason"]:
                changes[f"{side}_reason"] = reason or None
        if rating is not None:
            if (
                answer != "worked"
                or type(rating) is not int
                or not 1 <= rating <= 5
            ):
                raise ValueError("invalid_work_result_rating")
            if rating != row[f"{side}_rating"]:
                changes[f"{side}_rating"] = rating
        return changes
