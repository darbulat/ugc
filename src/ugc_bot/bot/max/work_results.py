"""Private MAX delivery and verified contact replies."""

from uuid import UUID

import aiohttp

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.contact_checks import answer
from ugc_bot.bot.max.router import MaxRouter
from ugc_bot.domain.enums import MessengerType
from ugc_bot.infrastructure.messenger.max.client import MaxMessengerClient

router = MaxRouter()


async def send_private(config, user_id, text, keyboard):
    if not getattr(config, "max_bot", None):
        raise ValueError("max_unavailable")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=40)
    ) as session:
        client = MaxMessengerClient(token=config.max_bot.token, session=session)
        return await client.send_private_notice(str(user_id), text, keyboard)


async def send_contact(config, user_id, text, markup):
    keyboard = None
    if markup:
        keyboard = Keyboard(
            KeyboardKind.INLINE,
            [
                [
                    Button(text=b.text, callback_data=b.callback_data)
                    for b in line
                ]
                for line in markup.inline_keyboard
            ],
        )
    await send_private(config, user_id, text, keyboard)


@router.callback(lambda cb: (cb.data or "").startswith("cc:"))
async def contact_reply(cb, deps):
    service = deps.get("order_work_results_service")
    try:
        _, kind, choice, key = cb.data.split(":")
        user = await deps["user_role_service"].get_user(
            external_id=cb.user.external_id, messenger_type=MessengerType.MAX
        )
        if not user or not service:
            raise PermissionError
        principal = AuthenticatedMessengerPrincipal(
            user.user_id, "max", cb.user.external_id
        )
        text = await answer(service, principal, UUID(key), kind, choice)
    except (ValueError, PermissionError):
        text = "Эта отметка недоступна."
    await deps["messenger_client"].answer_callback(
        callback_id=cb.callback_id, text=text, show_alert=True
    )
