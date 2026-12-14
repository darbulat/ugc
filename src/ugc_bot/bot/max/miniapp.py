"""Launch the configured MAX bot. Payload selects a screen, never a user."""

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind


def max_bot_name(config) -> str:
    name = getattr(
        getattr(config, "referral", None), "max_referral_bot_username", ""
    )
    return name.strip().lstrip("@") if isinstance(name, str) else ""


def app_keyboard(config, label, payload=None):
    target = max_bot_name(config)
    if not target:
        return None
    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [Button(text=label, web_app_url=target, max_app_payload=payload)]
        ],
    )


async def open_registration_if_needed(deps, user, chat_id, role):
    """Use the signed MAX form for a new subject before collecting fields."""
    from ugc_bot.legal import explicit_registration_for, registration_allowed

    if not explicit_registration_for(
        deps.get("config"), getattr(user, "country", None), "max"
    ):
        return False
    evidence = deps.get("legal_evidence")
    if evidence is not None and await registration_allowed(
        evidence, user.user_id, deps.get("manager_applications")
    ):
        return False
    keyboard = app_keyboard(
        deps["config"], "Открыть анкету", "register-" + role
    )
    await deps["messenger_client"].send_text(
        chat_id=chat_id,
        text=(
            "Откройте анкету в MAX, чтобы ознакомиться с документами "
            "и дать согласие на обработку персональных данных."
            if keyboard
            else "Пока не удалось открыть анкету. Попробуйте позже."
        ),
        keyboard=keyboard,
    )
    return True
