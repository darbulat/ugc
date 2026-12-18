"""Record work outcomes without requiring a second message or user action."""

from ugc_bot.application.native_principal_ports import require_current_principal
from ugc_bot.domain.publication_results import publication_url
from ugc_bot.infrastructure.db.repositories.invite_handoff import (
    public_telegram,
)

ANSWERS = frozenset(("worked", "working", "not_agreed", "problem"))
TERMINAL = frozenset(("worked", "not_agreed", "problem"))


def result_state(row):
    creator, client = row["creator_answer"], row["client_answer"]
    if "problem" in (creator, client):
        return "problem"
    if {creator, client} == {"worked", "not_agreed"}:
        return "problem"
    if "worked" in (creator, client) or row["url"]:
        return "worked"
    if "not_agreed" in (creator, client):
        return "not_agreed"
    if "working" in (creator, client):
        return "working"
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
        changes = self._changes(
            row,
            side,
            principal.user_id,
            answer,
            url,
            reason,
            rating,
            self.clock.now(),
        )
        if changes:
            await self.repository.save(
                order_id, creator_id, changes, session=session
            )
        return self.render(dict(row) | changes, principal.user_id)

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
