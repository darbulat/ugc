"""Telegram assignment cards, deadline reminders, and inline review."""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

from ugc_bot.application.creator_offer_cards import (
    _work_rules,
    https_link,
    offer_contact,
    render_saved_offer,
    telegram_contact_url,
)
from ugc_bot.application.messenger.dto import Button
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.publication_results import (
    PublicationResultsService,
)
from ugc_bot.bot.telegram.order_summary_runtime import provider_reference
from ugc_bot.domain.publication_results import (
    MOSCOW,
    publication_author,
    publication_deadline,
    publication_title,
)
from ugc_bot.infrastructure.db.repositories.publication_results import (
    PublicationResultsRepository,
)

logger = logging.getLogger(__name__)
router = Router(name="publication_results")
ACCEPT_PREFIX = "pr:accept:"


def build_service(config, transactions):
    if (
        transactions is None
        or getattr(
            getattr(config, "order", None),
            "publication_results_client_id",
            None,
        )
        is None
    ):
        return None
    from ugc_bot.infrastructure.clock import SystemClock

    return PublicationResultsService(
        PublicationResultsRepository(), transactions, SystemClock()
    )


def _web_button(label, base, assignment_id, action):
    return InlineKeyboardButton(
        text=label,
        web_app=WebAppInfo(
            url=(
                f"{base.rstrip('/')}/miniapp/app.html"
                f"?publication_result={assignment_id.hex}&result_action={action}"
            )
        ),
    )


def _offer_card(order, locale, row, base):
    card = render_saved_offer(order, locale, participating=True)
    text, markup = _creator_card(row, base, with_title=False)
    rows = list(card.keyboard.rows)
    if markup:
        button = markup.inline_keyboard[0][0]
        rows.append([Button(button.text, web_app_url=button.web_app.url)])
    return replace(
        card,
        text=card.text + "\n\n" + text,
        keyboard=replace(card.keyboard, rows=rows),
    )


async def current_offer_card(service, base, order, user, locale, message_id):
    async with service.transactions.transaction() as session:
        row = await service.repository.creator_row(
            order.order_id, user.user_id, session=session
        )
        if (
            row
            and await service.repository.offer_message(row, session=session)
            == message_id
        ):
            return _offer_card(order, locale, row, base)
    return None


def _creator_card(row, base, *, reminder=False, with_title=True):
    heading = (
        publication_title(row["creator_offer_card"], row["order_type"]) + "\n"
        if with_title
        else ""
    )
    if row["url"]:
        status = {
            "accepted": "Работа принята.",
            "problem": "Заказчик сообщил о проблеме. Подробности в мини-аппе.",
        }.get(row["decision"], "Ссылка на проверке у заказчика.")
        return heading + status, None
    if reminder:
        text = (
            "Срок сдачи прошёл. "
            "Если публикация уже вышла, пришлите ссылку. "
            "Если дата изменилась, согласуйте новый срок в переписке по заказу."
        )
    else:
        due = (
            (
                row["due_at"]
                or publication_deadline(row["contact_at"], row["result_days"])
            )
            .astimezone(MOSCOW)
            .strftime("%d.%m.%Y")
        )
        text = (
            f"Ссылка до {due} включительно. "
            "Когда публикация выйдет, ответьте на это сообщение одной ссылкой "
            "или нажмите «Сдать ссылку» для отправки в мини-аппе."
        )
    return heading + text, InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _web_button(
                    "Сдать ссылку", base, row["assignment_id"], "submit"
                ),
            ]
        ]
    )


def _customer_card(row, base):
    title = publication_title(row["creator_offer_card"], row["order_type"])
    creator = publication_author(row)
    source = (
        "Ссылку внёс администратор"
        if row["source"] == "admin"
        else "Ссылку внёс менеджер"
        if row["source"] == "manager"
        else "Блогер прислал ссылку"
    )
    text = (
        f"{title}\n{creator}\n{source}. "
        "Посмотрите публикацию и отметьте результат."
    )
    buttons = [
        [InlineKeyboardButton(text="Открыть публикацию", url=row["url"])]
    ]
    if row["decision"]:
        status = (
            "Работа принята"
            if row["decision"] == "accepted"
            else "Есть проблема"
        )
        text = f"{title}\n{creator}\n{status}."
    else:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Принять работу",
                    callback_data=ACCEPT_PREFIX + row["assignment_id"].hex,
                ),
                _web_button(
                    "Есть проблема", base, row["assignment_id"], "problem"
                ),
            ]
        )
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def _claim_card_edits(repository, row, base, now, session):
    if row["edit_after"] and row["edit_after"] > now:
        return []
    edits = []
    state = row["decision"] or ("review" if row["url"] else "waiting")
    if (row["url"] or row["intro_is_offer"]) and row[
        "creator_synced_state"
    ] != state:
        recipient = await repository.recipient(
            row["creator_id"], session=session
        )
        text, markup = _creator_card(row, base)
        cards = [
            ("offer" if is_offer else "edit", int(chat), text, markup, mid)
            for chat, mid, is_offer in (
                (
                    row["intro_chat"],
                    row["intro_message_id"],
                    row["intro_is_offer"],
                ),
                (row["reminder_chat"], row["reminder_message_id"], False),
            )
            if chat and str(chat) == recipient and mid
        ]
        edits.append(("creator_synced_state", state, cards))
    if (
        row["decision"]
        and row["review_message_id"]
        and not row["customer_synced_at"]
    ):
        recipient = await repository.recipient(
            row["client_id"], session=session
        )
        cards = []
        if str(row["review_chat"]) == recipient:
            text, markup = _customer_card(row, base)
            cards.append(
                ("edit", int(recipient), text, markup, row["review_message_id"])
            )
        edits.append(("customer_synced_at", now, cards))
    if edits:
        await repository.change(
            row["assignment_id"],
            session=session,
            edit_after=now + timedelta(minutes=1),
        )
    return edits


async def _prepare(service, assignment_id, base):
    repository = service.repository
    async with service.transactions.transaction() as session:
        try:
            row = await service._locked(assignment_id, session=session)
        except ValueError:
            return []
        await repository.initialize(row, session=session)
        row = await repository.get(assignment_id, session=session)
        now = service.clock.now()
        edits = await _claim_card_edits(repository, row, base, now, session)
        if row["url"]:
            if row["decision"] or row["review_attempted_at"]:
                return edits
            kind, user_id = "review", row["client_id"]
            text, markup = _customer_card(row, base)
        elif row["intro_attempted_at"] is None and now <= row["due_at"]:
            kind, user_id = "intro", row["creator_id"]
            text, markup = _creator_card(row, base)
        elif row["reminder_attempted_at"] is None and now > row["due_at"]:
            kind, user_id = "reminder", row["creator_id"]
            text, markup = _creator_card(row, base, reminder=True)
            if row["intro_attempted_at"] is None:
                await repository.change(
                    assignment_id, session=session, intro_attempted_at=now
                )
        else:
            return edits
        mobile = await repository.recipient(user_id, session=session)
        await repository.change(
            assignment_id, session=session, **{f"{kind}_attempted_at": now}
        )
        if mobile and mobile.isdecimal() and int(mobile) > 0:
            if kind == "intro":
                original = await repository.offer_message(row, session=session)
                if original and original.isdecimal():
                    await repository.change(
                        assignment_id,
                        session=session,
                        intro_is_offer=True,
                        edit_after=now + timedelta(minutes=1),
                        intro_message_id=int(original),
                        intro_chat=int(mobile),
                    )
                    return [
                        *edits,
                        (
                            "creator_synced_state",
                            "waiting",
                            [
                                (
                                    "offer",
                                    int(mobile),
                                    text,
                                    markup,
                                    int(original),
                                )
                            ],
                        ),
                    ]
            return [
                *edits,
                (None, None, [(kind, int(mobile), text, markup, None)]),
            ]
        return edits


async def _standalone(service, identity, base, *, reminder):
    async with service.transactions.transaction() as session:
        row = await service.repository.get(identity, session=session)
        if not row or row["url"]:
            return None
        text, markup = _creator_card(row, base, reminder=reminder)
        order = await service.repository.offer_for(row, session=session)
        if order is None:
            return text, markup
        card = order.creator_offer_card or {}
        brief = (
            (card.get("brief") or card.get("task"))
            if card
            else order.offer_text
        )
        if brief and not reminder:
            text += "\n\nТЗ · " + brief[:2700]
        if not reminder:
            text += "\n" + _work_rules(order, True)
        buttons = []
        if brief_url := https_link(order.brief_link):
            buttons.append(
                [InlineKeyboardButton(text="Открыть ТЗ", url=brief_url)]
            )
        destination = await service.repository.invite_destination(
            row, service.clock.now(), session=session
        )
        if destination:
            role, handle = destination
            label = (
                "Написать менеджеру"
                if role == "Менеджер"
                else "Написать заказчику"
            )
        else:
            handle = offer_contact(card)
            label = {
                "manager": "Написать менеджеру",
                "client": "Написать заказчику",
            }.get(card.get("communication_role") or "", "Написать по заказу")
        if contact := telegram_contact_url(handle):
            buttons.append([InlineKeyboardButton(text=label, url=contact)])
        if destination and not handle:
            text += "\nПо вопросам заказа напишите тому, кто вас пригласил."
        return text, InlineKeyboardMarkup(
            inline_keyboard=buttons + markup.inline_keyboard
        )


async def _edit_offer(service, bot, identity, chat, mid, base):
    async with service.transactions.transaction() as session:
        row = await service.repository.get(identity, session=session)
        if not row or str(mid) != await service.repository.offer_message(
            row, session=session
        ):
            return
        order = await service.repository.offer_for(row, session=session)
        if not order or not order.creator_offer_card:
            return
        card = _offer_card(order, row["language"] or "ru", row, base)
    from ugc_bot.infrastructure.messenger.telegram.client import (
        TelegramMessengerClient,
    )

    await TelegramMessengerClient(bot).edit_offer_card(
        str(chat), str(mid), card
    )


async def _update_original(service, bot, identity, chat, mid, base):
    try:
        await _edit_offer(service, bot, identity, chat, mid, base)
        return True
    except TelegramBadRequest as exc:
        # Only a definitive rejection can fall back to a new message.
        if any(
            reason in exc.message.lower()
            for reason in (
                "message to edit not found",
                "message can't be edited",
                "there is no caption",
            )
        ):
            return False
        raise


async def _deliver_card(service, bot, identity, base, action):
    kind, chat, text, markup, mid = action
    if kind == "offer":
        if await _update_original(service, bot, identity, chat, mid, base):
            return
        # Fallback is allowed once, only for a definitively uneditable offer.
        async with service.transactions.transaction() as session:
            row = await service._locked(identity, session=session)
            if row["url"] or not row["intro_is_offer"]:
                return
            await service.repository.change(
                identity,
                session=session,
                intro_is_offer=False,
                intro_message_id=None,
                intro_chat=None,
            )
        kind = "intro"
    if kind == "edit":
        try:
            await bot.edit_message_text(
                chat_id=chat,
                message_id=mid,
                text=text,
                parse_mode=None,
                reply_markup=markup,
            )
        except TelegramBadRequest as exc:
            if not any(
                reason in exc.message.lower()
                for reason in (
                    "message is not modified",
                    "message to edit not found",
                    "message can't be edited",
                )
            ):
                raise
        return
    if kind in ("intro", "reminder"):
        standalone = await _standalone(
            service, identity, base, reminder=kind == "reminder"
        )
        if standalone is None:
            return
        text, markup = standalone
    message = await bot.send_message(
        chat_id=chat,
        text=text,
        parse_mode=None,
        reply_markup=markup,
        disable_web_page_preview=True,
    )
    reference = provider_reference(message, chat)
    if reference:
        async with service.transactions.transaction() as session:
            await service.repository.change(
                identity,
                session=session,
                **{
                    f"{kind}_message_id": int(reference),
                    f"{kind}_chat": chat,
                    **(
                        {"creator_synced_state": None}
                        if kind in ("intro", "reminder")
                        else {}
                    ),
                },
            )


async def deliver_batch(service, bot, client_id, base):
    if not base.startswith("https://"):
        return
    async with service.transactions.transaction() as session:
        rows = await service.repository.pending(
            client_id, service.clock.now(), session=session
        )
    for row in rows:
        identity = row["assignment_id"]
        for field, value, cards in await _prepare(service, identity, base):
            try:
                for action in cards:
                    await _deliver_card(service, bot, identity, base, action)
            except Exception:
                # Only edits can safely retry after an ambiguous response.
                logger.warning("Publication card delivery unconfirmed")
                continue
            if field:
                async with service.transactions.transaction() as session:
                    await service.repository.change(
                        identity,
                        session=session,
                        **{field: value, "edit_after": None},
                    )


async def run_enabled(config, container, bot):
    service = build_service(config, container.transaction_manager)
    if service is None:
        return
    while True:
        try:
            await deliver_batch(
                service,
                bot,
                config.order.publication_results_client_id,
                config.webhook.webhook_base_url,
            )
        except Exception as error:
            logger.warning(
                "Publication result worker error: %s", type(error).__name__
            )
        await asyncio.sleep(10)


def _card_assignment(message: Message):
    reply = message.reply_to_message
    if reply is None or reply.reply_markup is None or reply.from_user is None:
        return None
    if not reply.from_user.is_bot:
        return None
    from urllib.parse import parse_qs, urlsplit

    for line in reply.reply_markup.inline_keyboard:
        for button in line:
            if button.web_app is None:
                continue
            query = parse_qs(urlsplit(button.web_app.url).query)
            if query.get("result_action") == ["submit"]:
                return query.get("publication_result", [None])[0]
    return None


async def _principal(person, user_role_service):
    from ugc_bot.domain.enums import MessengerType

    user = await user_role_service.get_user(
        external_id=str(person.id), messenger_type=MessengerType.TELEGRAM
    )
    if user is None:
        raise PermissionError("publication_result_forbidden")
    return AuthenticatedMessengerPrincipal(
        user.user_id, "telegram", str(person.id)
    )


async def _publication_reply(
    message: Message, bot: Bot, publication_results_service=None
):
    reply = message.reply_to_message
    if (
        not publication_results_service
        or not reply
        or not reply.from_user
        or reply.from_user.id != bot.id
    ):
        return False
    identity = _card_assignment(message)
    if not identity:
        # Telegram may omit the inline keyboard from a nested reply.
        async with (
            publication_results_service.transactions.transaction() as session
        ):
            identity = (
                await publication_results_service.repository.reply_assignment(
                    message.chat.id, reply.message_id, session=session
                )
            )
    return {"publication_assignment": str(identity)} if identity else False


@router.message(F.chat.type == "private", F.text, _publication_reply)
async def submit_reply(
    message: Message,
    bot: Bot,
    user_role_service,
    publication_results_service=None,
    publication_assignment=None,
):
    reply = message.reply_to_message
    sender = message.from_user
    card = publication_assignment or _card_assignment(message)
    if (
        publication_results_service is None
        or reply is None
        or reply.from_user is None
        or reply.from_user.id != bot.id
        or sender is None
        or card is None
        or message.text is None
    ):
        return
    service = publication_results_service
    try:
        principal = await _principal(sender, user_role_service)
        async with service.transactions.transaction() as session:
            await service.submit(
                UUID(card),
                message.text,
                principal=principal,
                session=session,
                reply=(message.chat.id, reply.message_id),
            )
    except ValueError as error:
        if error.args == ("invalid_publication_url",):
            await message.answer(
                "Пришлите одну ссылку на публикацию, начиная с https://."
            )
        else:
            await message.answer(
                "Ссылка уже сохранена или назначение недоступно."
            )
    except PermissionError:
        return


@router.callback_query(F.data.startswith(ACCEPT_PREFIX))
async def accept_result(
    callback: CallbackQuery, user_role_service, publication_results_service=None
):
    service = publication_results_service
    if (
        service is None
        or not isinstance(callback.message, Message)
        or callback.data is None
    ):
        await callback.answer("Результат недоступен.")
        return
    if callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.")
        return
    try:
        principal = await _principal(callback.from_user, user_role_service)
        async with service.transactions.transaction() as session:
            await service.review(
                UUID(callback.data.removeprefix(ACCEPT_PREFIX)),
                principal,
                "accepted",
                session=session,
                message=(callback.message.chat.id, callback.message.message_id),
            )
    except (ValueError, PermissionError):
        await callback.answer("Результат недоступен или уже обработан.")
        return
    await callback.answer("Работа принята.")
