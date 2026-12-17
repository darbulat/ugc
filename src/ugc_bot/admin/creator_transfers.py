"""One explicit send action in the existing order workspace."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from aiogram import Bot
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from starlette.requests import Request

from ugc_bot.admin.auth import admin_login_redirect
from ugc_bot.admin.manual_deliveries import (
    load_manual_history,
    merge_manual_history,
)
from ugc_bot.application.services.creator_transfer_service import (
    CreatorTransferService,
)
from ugc_bot.domain.financial import utc
from ugc_bot.infrastructure.clock import SystemClock
from ugc_bot.infrastructure.db.creator_transfer_models import TRANSFERS
from ugc_bot.infrastructure.db.models import (
    OfferDispatchModel,
    OrderModel,
    UserModel,
)
from ugc_bot.infrastructure.db.repositories.creator_transfers import (
    SqlCreatorTransfers,
    can_transfer_from_order,
    delivery_history,
    main_contact_rows,
    transfer_candidate,
    transfers_installed,
)
from ugc_bot.infrastructure.messenger.notice_receipts import (
    TelegramNoticeReceipts,
)

STATES = {
    "sent": "Отправлено заказчице",
    "sending": "Отправка началась",
    "failed": "Не доставлено · можно повторить вручную",
    "unknown": "Результат неизвестен · проверьте Telegram перед повтором",
}

ERRORS = {
    "transfer_order_unavailable": (
        "Отправлять можно из активного или закрытого заказа."
    ),
    "transfer_already_assigned": (
        "Автор уже назначен. Используется обычная передача контакта."
    ),
    "transfer_creator_unavailable": (
        "Нужен активный автор с подтверждённым Instagram."
    ),
    "transfer_instagram_review_required": (
        "Instagram требует проверки. Контакт пока нельзя отправить."
    ),
    "transfer_customer_unavailable": "Telegram заказчицы сейчас недоступен.",
    "transfer_history_unavailable": "История передач пока недоступна.",
    "transfer_candidate_required": (
        "Автор должен быть в подтверждённом резерве или предложить свою цену."
    ),
}


async def transfer_activity(db, order_id):
    order = await db.get(OrderModel, order_id)
    if not order:
        return None
    if not await transfers_installed(db):
        return None
    history = await delivery_history(db, order_id)
    if order.financial_version and not order.complimentary:
        manual = await db.run_sync(load_manual_history, [order_id])
        history = merge_manual_history(history, manual)
    else:
        # Older introductions have a timestamp but no saved profile snapshot.
        # Prefer the original sent card when both sources identify one person.
        saved = {item["creator_id"] for item in history}
        history.extend(
            dict(
                creator_id=row.creator_id,
                sent_at=row.sent_at,
                source="interaction",
            )
            for row in await db.execute(main_contact_rows([order_id]))
            if row.creator_id not in saved
        )
        from ugc_bot.admin.manual_deliveries import direct_history
        from ugc_bot.infrastructure.db.work_cities import current_order

        if current_order(order) and db.get_bind().dialect.name == "postgresql":
            history = merge_manual_history(
                history, await db.run_sync(direct_history, order_id)
            )
    states = {
        row.creator_id: (
            "unknown"
            if row.state == "sending"
            and datetime.now(timezone.utc)
            >= utc(row.started_at) + timedelta(minutes=2)
            else row.state
        )
        for row in (
            await db.execute(
                select(
                    TRANSFERS.c.creator_id,
                    TRANSFERS.c.state,
                    TRANSFERS.c.started_at,
                ).where(TRANSFERS.c.order_id == order_id)
            )
        ).all()
    }
    delivered = {row["creator_id"] for row in history}
    candidates = (
        await db.execute(
            select(
                OfferDispatchModel.blogger_id,
                UserModel.username,
                OfferDispatchModel.accepted,
                OfferDispatchModel.desired_price,
            )
            .join(UserModel, UserModel.user_id == OfferDispatchModel.blogger_id)
            .where(transfer_candidate(order))
            .order_by(UserModel.username, OfferDispatchModel.blogger_id)
        )
    ).all()
    return dict(
        count=len(history),
        manual_count=sum(bool(row.get("manual")) for row in history),
        needed=order.bloggers_needed,
        history=history,
        candidates=[
            dict(
                creator_id=row.blogger_id,
                name=row.username,
                source="Резерв" if row.accepted else "Новая цена",
                price=row.desired_price,
                state="sent"
                if row.blogger_id in delivered
                else states.get(row.blogger_id),
            )
            for row in candidates
        ],
        labels=STATES,
        can_send=await can_transfer_from_order(db, order),
    )


async def _operator_choice(tm, bot, oid, cid, choice, operator):
    from ugc_bot.bot.selection_decisions import ask, finish
    from ugc_bot.infrastructure.db.selection_decisions import decide

    if choice == "ask":
        state = await ask(tm, bot, oid, cid, operator)
    else:
        async with tm.transaction() as db:
            state = await decide(db, oid, cid, choice, operator)
    return await finish(state, tm, bot, oid, cid, operator)


def register_creator_transfers(
    app,
    auth,
    require_action_token,
    config,
    transactions,
    *,
    instagram_offer_check=None,
):
    app.state.creator_transfers_enabled = bool(
        transactions
        and config.financial.core_enabled
        and config.order.customer_workflows_enabled
    )

    @app.post("/admin/orders/{order_id}/creators/{creator_id}/send-to-customer")
    async def admin_send_creator_to_customer(
        request: Request, order_id: UUID, creator_id: UUID
    ):
        if not await auth.authenticate(request):
            return admin_login_redirect(request)
        await require_action_token(request)
        if (
            transactions is None
            or not config.financial.core_enabled
            or not config.order.customer_workflows_enabled
        ):
            raise HTTPException(503, "Ручная отправка сейчас недоступна.")
        try:
            choice = (await request.form()).get("decision")
            if (
                choice not in ("reject", "reserve")
                and instagram_offer_check is not None
                and not await instagram_offer_check.before_contact(
                    order_id, creator_id
                )
            ):
                raise ValueError("transfer_instagram_review_required")
            async with Bot(token=config.bot.bot_token).context() as bot:
                if choice:
                    message = await _operator_choice(
                        transactions,
                        bot,
                        order_id,
                        creator_id,
                        choice,
                        f"admin:{config.admin.admin_username}",
                    )
                else:
                    message = await _send_extra(
                        bot, transactions, order_id, creator_id, config
                    )
        except ValueError as exc:
            message = ERRORS.get(
                str(exc),
                "Проверьте актуальность отклика, географию и наличие места.",
            )
        request.session["creator_transfer_result"] = {
            "order_id": str(order_id),
            "message": message,
        }
        return RedirectResponse(
            str(request.url_for("admin_order_detail", order_id=order_id)),
            status_code=303,
        )


async def _send_extra(bot, transactions, order_id, creator_id, config):
    service = CreatorTransferService(
        SqlCreatorTransfers(require_approval=True),
        transactions,
        TelegramNoticeReceipts(bot),
        SystemClock(),
    )
    state = await service.send(
        order_id,
        creator_id,
        operator=f"admin:{config.admin.admin_username}",
    )
    return STATES[state]
