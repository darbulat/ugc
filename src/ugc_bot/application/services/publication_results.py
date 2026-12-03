"""Receive and review a publication without closing the order."""

from ugc_bot.application.native_principal_ports import require_current_principal
from ugc_bot.domain.enums import OrderStatus
from ugc_bot.domain.publication_results import (
    publication_author,
    publication_deadline,
    publication_title,
    publication_url,
)


class PublicationResultsService:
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
            raise PermissionError("publication_result_forbidden")
        require_current_principal(
            principal,
            principal.user_id,
            user.user_id if user is not None else None,
            user.telegram_id if user is not None else None,
            user.max_id if user is not None else None,
        )

    @staticmethod
    def render(row, user_id, *, manager=False):
        return {
            "assignment_id": row["assignment_id"],
            "order_id": row["order_id"],
            "ordinal": row["ordinal"],
            "title": publication_title(
                row["creator_offer_card"], row["order_type"]
            ),
            "creator": publication_author(row),
            "role": "manager"
            if manager
            else "customer"
            if row["client_id"] == user_id
            else "creator",
            "deadline": row["due_at"]
            or publication_deadline(row["contact_at"], row["result_days"]),
            "url": row["url"],
            "source": row["source"],
            "status": row["decision"]
            or ("review" if row["url"] else "waiting"),
            "reason": row["reason"],
            "active": row["order_status"]
            in (OrderStatus.ACTIVE, OrderStatus.CLOSED),
            "delivery": (
                "sent"
                if row["review_message_id"]
                else "unconfirmed"
                if row["review_attempted_at"]
                else "pending"
            ),
        }

    async def list(
        self, principal, *, session, assignment_id=None, manager_order_id=None
    ):
        await self.verify(principal, session=session)
        if manager_order_id is not None:
            rows = await self.repository.manager_rows(
                principal.user_id, manager_order_id, session=session
            )
            return [
                self.render(row, principal.user_id, manager=True)
                for row in rows
            ]
        if assignment_id is None:
            rows = await self.repository.list(
                principal.user_id, session=session
            )
            return [self.render(row, principal.user_id) for row in rows]
        row = await self.repository.get(assignment_id, session=session)
        if row is None or principal.user_id not in (
            row["creator_id"],
            row["client_id"],
        ):
            raise PermissionError("publication_result_forbidden")
        return [self.render(row, principal.user_id)]

    async def _locked(self, assignment_id, *, session):
        first = await self.repository.get(
            assignment_id, session=session, lock=True
        )
        if first is None:
            raise ValueError("publication_result_not_found")
        row = await self.repository.get(assignment_id, session=session)
        if row is None:
            raise ValueError("publication_result_not_found")
        return row

    async def submit(
        self,
        assignment_id,
        value,
        *,
        session,
        principal=None,
        admin=None,
        reply=None,
    ):
        manager = False
        original_reply = False
        url = publication_url(value)
        row = await self._locked(assignment_id, session=session)
        if principal is not None:
            await self.verify(principal, session=session)
            if row["creator_id"] != principal.user_id:
                manager = reply is None and await self.repository.is_manager(
                    row, principal.user_id, session=session
                )
                if not manager:
                    raise PermissionError("publication_result_forbidden")
            if reply is not None and reply not in {
                (row["intro_chat"], row["intro_message_id"]),
                (row["reminder_chat"], row["reminder_message_id"]),
            }:
                original = await self.repository.offer_message(
                    row, session=session
                )
                original_reply = (
                    str(reply[0]) == principal.external_id
                    and str(reply[1]) == original
                )
                if not original_reply:
                    raise PermissionError("publication_reply_forbidden")
        elif not admin:
            raise PermissionError("publication_result_forbidden")

        actor = (
            principal.user_id if principal is not None else row["creator_id"]
        )
        if row["url"] == url:
            return self.render(row, actor, manager=manager)
        if row["url"]:
            raise ValueError("publication_result_unavailable")
        await self.repository.initialize(row, session=session)
        if original_reply:
            await self.repository.change(
                assignment_id,
                session=session,
                intro_attempted_at=self.clock.now(),
                intro_chat=reply[0],
                intro_message_id=reply[1],
                intro_is_offer=True,
            )
        await self.repository.change(
            assignment_id,
            session=session,
            url=url,
            submitted_at=self.clock.now(),
            source="admin"
            if principal is None
            else "manager"
            if manager
            else "creator",
            submitted_by=admin if principal is None else str(principal.user_id),
        )
        return self.render(
            await self.repository.get(assignment_id, session=session),
            actor,
            manager=manager,
        )

    async def review(
        self,
        assignment_id,
        principal,
        decision,
        reason=None,
        *,
        session,
        message=None,
    ):
        await self.verify(principal, session=session)
        row = await self._locked(assignment_id, session=session)
        if row["client_id"] != principal.user_id:
            raise PermissionError("publication_result_forbidden")
        if message is not None and message != (
            row["review_chat"],
            row["review_message_id"],
        ):
            raise PermissionError("publication_result_forbidden")
        reason = (reason or "").strip() if decision == "problem" else None
        if decision not in ("accepted", "problem") or (
            decision == "problem" and (not reason or len(reason) > 500)
        ):
            raise ValueError("invalid_publication_decision")
        if row["decision"] == decision and row["reason"] == reason:
            return self.render(row, principal.user_id)
        if not row["url"] or row["decision"]:
            raise ValueError("publication_result_unavailable")
        await self.repository.change(
            assignment_id,
            session=session,
            decision=decision,
            reason=reason,
            decided_at=self.clock.now(),
        )
        return self.render(
            await self.repository.get(assignment_id, session=session),
            principal.user_id,
        )
