"""Keyboard helpers. All button labels come from texts (bot_texts)."""

from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind
from ugc_bot.bot.partner_entry import partner_menu_button

if TYPE_CHECKING:
    from ugc_bot.domain.entities import Country, Language

# Keys per keyboard in docstrings. Use bot_texts_service.get_many(keys, locale).

# Inline callback_data (Telegram limit 64 bytes)
CALLBACK_SURVEY_MESSENGER_TG = "survey:msg:tg"
CALLBACK_SURVEY_MESSENGER_MAX = "survey:msg:max"
CALLBACK_SURVEY_MESSENGER_OWN_APP = "survey:msg:own_app"
CALLBACK_SURVEY_MESSENGER_OTHER = "survey:msg:other"
CALLBACK_ROLE_CREATOR = "role:creator"
CALLBACK_ROLE_ADVERTISER = "role:advertiser"
CALLBACK_CREATOR_CREATE = "creator:create"
CALLBACK_ADV_START = "adv:start"
CALLBACK_ADV_AGREE = "adv:agree"
CALLBACK_BLOGGER_AGREE = "blogger:agree"
CALLBACK_BLOGGER_RESUME = "blogger:resume"
CALLBACK_BLOGGER_GENDER_M = "blogger:gender:M"
CALLBACK_BLOGGER_GENDER_F = "blogger:gender:F"
CALLBACK_BLOGGER_AUDIENCE_F = "blogger:aud:F"
CALLBACK_BLOGGER_AUDIENCE_M = "blogger:aud:M"
CALLBACK_BLOGGER_AUDIENCE_A = "blogger:aud:A"
CALLBACK_BLOGGER_AGE_PREFIX = "blogger:age:"
CALLBACK_BLOGGER_AGE_0_17 = "blogger:age:0_17"
CALLBACK_BLOGGER_AGE_18_24 = "blogger:age:18_24"
CALLBACK_BLOGGER_AGE_25_34 = "blogger:age:25_34"
CALLBACK_BLOGGER_AGE_35_44 = "blogger:age:35_44"
CALLBACK_BLOGGER_AGE_45_99 = "blogger:age:45_99"
CALLBACK_BLOGGER_BARTER_Y = "blogger:barter:Y"
CALLBACK_BLOGGER_BARTER_N = "blogger:barter:N"
CALLBACK_BLOGGER_WORK_ADS = "blogger:work:ads"
CALLBACK_BLOGGER_WORK_UGC = "blogger:work:ugc"
CALLBACK_BLOGGER_REGION_PREFIX = "blogger:region:"
CALLBACK_BLOGGER_RETRY_INSTAGRAM = "blogger:retry_instagram"
CALLBACK_ORDER_AGREE = "order:agree"
CALLBACK_PROFILE_AGREE = "profile:agree"
CALLBACK_PROFILE_EDIT = "profile:menu:edit"
CALLBACK_PROFILE_MY_PROFILE = "profile:menu:profile"
CALLBACK_PROFILE_EDIT_TYPE_BLOGGER = "profile:type:blogger"
CALLBACK_PROFILE_EDIT_TYPE_ADVERTISER = "profile:type:advertiser"
CALLBACK_PROFILE_EDIT_FIELD_PREFIX = "profile:field:"
CALLBACK_PROFILE_MENU_CREATE_ORDER = "profile:menu:order"
CALLBACK_PROFILE_MENU_MY_ORDERS = "profile:menu:orders"
CALLBACK_PROFILE_CONFIRM_INSTAGRAM = "profile:confirm_ig"
PAY_ORDER_CALLBACK_PREFIX = "pay_order:"
# Edit choice fields (blogger)
CALLBACK_PROFILE_AUDIENCE_F = "profile:aud:F"
CALLBACK_PROFILE_AUDIENCE_M = "profile:aud:M"
CALLBACK_PROFILE_AUDIENCE_A = "profile:aud:A"
CALLBACK_PROFILE_BLOGGER_GENDER_M = "profile:bg:M"
CALLBACK_PROFILE_BLOGGER_GENDER_F = "profile:bg:F"
CALLBACK_PROFILE_AGE_0_17 = "profile:age:0_17"
CALLBACK_PROFILE_AGE_18_24 = "profile:age:18_24"
CALLBACK_PROFILE_AGE_25_34 = "profile:age:25_34"
CALLBACK_PROFILE_AGE_35_44 = "profile:age:35_44"
CALLBACK_PROFILE_AGE_45_99 = "profile:age:45_99"
CALLBACK_PROFILE_BARTER_Y = "profile:barter:Y"
CALLBACK_PROFILE_BARTER_N = "profile:barter:N"
CALLBACK_PROFILE_WORK_ADS = "profile:work:ads"
CALLBACK_PROFILE_WORK_UGC = "profile:work:ugc"
CALLBACK_PROFILE_REGION_PREFIX = "profile:region:"
CALLBACK_SUPPORT = "support"
CALLBACK_CHANGE_ROLE = "change_role"
CALLBACK_COUNTRY_PREFIX = "country:"
CALLBACK_CHANGE_COUNTRY_PREFIX = "chg_country:"
CALLBACK_LANG_PREFIX = "lang:"

MINIAPP_OPEN_BUTTON_TEXT = "Открыть приложение"


def miniapp_open_inline_keyboard(
    miniapp_url: str,
    *,
    platform: str = "",
    subscriptions: bool = False,
) -> Keyboard:
    """Inline keyboard with single button to open Mini App."""
    if not (miniapp_url or miniapp_url.strip()):
        return Keyboard(kind=KeyboardKind.INLINE, rows=[])
    if platform == "max":
        url = miniapp_url.strip().rstrip("/") + "/miniapp/max_app.html"
    else:
        url = miniapp_url.strip().rstrip("/") + "/miniapp/app.html"
    if subscriptions:
        url += "?view=subscriptions"
    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text="Управление подпиской"
                    if subscriptions
                    else MINIAPP_OPEN_BUTTON_TEXT,
                    web_app_url=url,
                )
            ]
        ],
    )


def build_support_telegram_url(support_contact: str) -> str | None:
    """Build t.me URL for support chat from username (with or without @)."""
    username = (support_contact or "").strip().lstrip("@")
    if not username:
        return None
    return f"https://t.me/{username}"


def flow_keyboard_remove() -> Keyboard:
    """Remove keyboard during flow (no support button)."""

    return Keyboard(kind=KeyboardKind.REMOVE)


def flow_keyboard_phone_request(texts: dict[str, str]) -> Keyboard:
    """Reply KB: Share phone (request_contact). Key: btn_phone_request."""

    return Keyboard(
        kind=KeyboardKind.REPLY,
        rows=[
            [
                Button(
                    text=texts.get(
                        "btn_phone_request", "📱 Поделиться номером телефона"
                    ),
                    request_contact=True,
                )
            ]
        ],
        one_time=True,
        resize=True,
    )


def flow_inline_keyboard_phone_request(texts: dict[str, str]) -> Keyboard:
    """Inline KB: Share phone (request_contact). For Max messenger."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts.get(
                        "btn_phone_request", "📱 Поделиться номером телефона"
                    ),
                    request_contact=True,
                )
            ]
        ],
    )


def flow_keyboard_city_request(
    texts: dict[str, str],
    miniapp_location_url: str | None = None,
) -> Keyboard:
    """Reply KB: Share location and/or pick on map. Keys: btn_*."""

    rows: list[list[Button]] = [
        [
            Button(
                text=texts.get(
                    "btn_location_request", "📍 Поделиться геопозицией"
                ),
                request_location=True,
            )
        ]
    ]
    if miniapp_location_url and miniapp_location_url.strip():
        rows.append(
            [
                Button(
                    text=texts.get("btn_location_map", "🗺 Выбрать на карте"),
                    web_app_url=miniapp_location_url.strip(),
                )
            ]
        )
    return Keyboard(
        kind=KeyboardKind.REPLY,
        rows=rows,
        one_time=True,
        resize=True,
    )


def flow_inline_keyboard_location_request(texts: dict[str, str]) -> Keyboard:
    """Inline KB: Share location (request_geo_location). For Max messenger."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts.get(
                        "btn_location_request", "📍 Поделиться геопозицией"
                    ),
                    request_location=True,
                )
            ]
        ],
    )


def flow_inline_keyboard(rows: list[list[Button]]) -> Keyboard:
    """Inline keyboard for flow steps; buttons must have callback_data."""

    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def role_inline_keyboard(
    texts: dict[str, str], *, include_manager: bool = False
) -> Keyboard:
    """Role selection (inline). Needs: btn_creator, btn_advertiser."""

    keyboard = Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_creator"],
                    callback_data=CALLBACK_ROLE_CREATOR,
                )
            ],
            [
                Button(
                    text=texts["btn_advertiser"],
                    callback_data=CALLBACK_ROLE_ADVERTISER,
                )
            ],
            [partner_menu_button(texts)],
        ],
    )
    if include_manager:
        keyboard.rows.insert(
            1, [Button("Хочу стать менеджером", callback_data="mgr:open")]
        )
    return keyboard


def _profile_registration_keyboard(
    texts: dict[str, str],
    *,
    role: str,
    callback_data: str,
    miniapp_base_url: str,
) -> Keyboard:
    """Offer the role's app form first and keep the chat flow available."""
    rows: list[list[Button]] = []
    try:
        base = urlsplit(miniapp_base_url.strip())
        valid_url = (
            base.scheme == "https"
            and bool(base.hostname)
            and not base.username
            and not base.password
            and not base.query
            and not base.fragment
        )
    except ValueError:
        valid_url = False
    if valid_url:
        url = urlunsplit(
            (
                base.scheme,
                base.netloc,
                base.path.rstrip("/") + "/miniapp/app.html",
                f"view=register-{role}",
                "",
            )
        )
        rows.append(
            [Button(text=texts["btn_fill_profile_app"], web_app_url=url)]
        )
    # MAX supplies one start action. Its consent check selects app or chat.
    start_key = (
        "btn_create_profile" if role == "blogger" else "btn_advertiser_start"
    )
    label = texts.get("btn_fill_profile_chat") or texts[start_key]
    rows.append([Button(text=label, callback_data=callback_data)])
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def creator_start_keyboard(
    texts: dict[str, str], *, miniapp_base_url: str = ""
) -> Keyboard:
    """Creator profile entry for Telegram and MAX."""
    return _profile_registration_keyboard(
        texts,
        role="blogger",
        callback_data=CALLBACK_CREATOR_CREATE,
        miniapp_base_url=miniapp_base_url,
    )


def main_menu_inline_keyboard(
    texts: dict[str, str],
    support_url: str | None = None,
) -> Keyboard:
    """Inline: Support (link if support_url), Change role. Needs: btn_*."""

    support_button = (
        Button(text=texts["btn_support"], url=support_url)
        if support_url
        else Button(
            text=texts["btn_support"],
            callback_data=CALLBACK_SUPPORT,
        )
    )
    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [support_button],
            [
                Button(
                    text=texts["btn_change_role"],
                    callback_data=CALLBACK_CHANGE_ROLE,
                )
            ],
            [partner_menu_button(texts)],
        ],
    )


def creator_filled_profile_inline_keyboard(
    texts: dict[str, str],
    support_url: str | None = None,
) -> Keyboard:
    """Creator filled profile (inline): Edit, Profile, Orders. Needs: btn_*."""

    support_btn = (
        Button(text=texts["btn_support"], url=support_url)
        if support_url
        else Button(
            text=texts["btn_support"],
            callback_data=CALLBACK_SUPPORT,
        )
    )
    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_edit_profile"],
                    callback_data=CALLBACK_PROFILE_EDIT,
                )
            ],
            [
                Button(
                    text=texts["btn_my_profile"],
                    callback_data=CALLBACK_PROFILE_MY_PROFILE,
                )
            ],
            [
                Button(
                    text=texts["btn_my_orders"],
                    callback_data=CALLBACK_PROFILE_MENU_MY_ORDERS,
                )
            ],
            [support_btn],
            [partner_menu_button(texts)],
        ],
    )


def advertiser_start_keyboard(
    texts: dict[str, str], *, miniapp_base_url: str = ""
) -> Keyboard:
    """Advertiser profile entry for Telegram and MAX."""
    return _profile_registration_keyboard(
        texts,
        role="advertiser",
        callback_data=CALLBACK_ADV_START,
        miniapp_base_url=miniapp_base_url,
    )


def confirm_agreement_inline_keyboard(
    callback_data: str,
    texts: dict[str, str],
) -> Keyboard:
    """Inline: Confirm agreement. Needs: btn_confirm_agreement."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_confirm_agreement"],
                    callback_data=callback_data,
                )
            ]
        ],
    )


def blogger_menu_inline_keyboard(
    texts: dict[str, str],
    confirmed: bool,
    verification_started: bool = False,
) -> Keyboard:
    """Inline blogger menu. Needs: btn_confirm_instagram, btn_my_profile."""

    rows: list[list[Button]] = []
    if not confirmed and not verification_started:
        rows.append(
            [
                Button(
                    text=texts["btn_confirm_instagram"],
                    callback_data=CALLBACK_PROFILE_CONFIRM_INSTAGRAM,
                )
            ]
        )
    rows.append(
        [
            Button(
                text=texts["btn_my_profile"],
                callback_data=CALLBACK_PROFILE_MY_PROFILE,
            )
        ]
    )
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def blogger_after_registration_inline_keyboard(
    texts: dict[str, str],
) -> Keyboard:
    """Inline: Confirm Instagram, My profile after blogger reg."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_confirm_instagram"],
                    callback_data=CALLBACK_PROFILE_CONFIRM_INSTAGRAM,
                )
            ],
            [
                Button(
                    text=texts["btn_my_profile"],
                    callback_data=CALLBACK_PROFILE_MY_PROFILE,
                )
            ],
        ],
    )


def blogger_verification_sent_inline_keyboard(
    texts: dict[str, str],
    direct_url: str | None = None,
    *,
    code: str | None = None,
    allow_renew: bool = True,
) -> Keyboard:
    rows: list[list[Button]] = []
    if code:
        rows.append(
            [
                Button(
                    texts.get("btn_copy_ig_code", "Скопировать код"),
                    copy_text=code,
                )
            ]
        )
    if direct_url:
        rows.append(
            [
                Button(
                    texts.get("btn_open_direct", "Открыть Direct"),
                    url=direct_url,
                )
            ]
        )
    else:
        rows.append(
            [
                Button(
                    texts["btn_my_profile"],
                    callback_data=CALLBACK_PROFILE_MY_PROFILE,
                )
            ]
        )
    if code:
        if allow_renew:
            rows.append(
                [
                    Button(
                        texts.get("btn_renew_ig_code", "Получить новый код"),
                        callback_data=CALLBACK_PROFILE_CONFIRM_INSTAGRAM,
                    )
                ]
            )
        rows.append(
            [
                Button(
                    texts.get("btn_ig_help", "Не получается? Поддержка"),
                    callback_data=CALLBACK_SUPPORT,
                )
            ]
        )
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def advertiser_menu_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Inline: Create order, My orders, Profile, Edit. Needs: btn_*."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_create_order"],
                    callback_data=CALLBACK_PROFILE_MENU_CREATE_ORDER,
                )
            ],
            [
                Button(
                    text=texts["btn_my_orders"],
                    callback_data=CALLBACK_PROFILE_MENU_MY_ORDERS,
                )
            ],
            [
                Button(
                    text=texts["btn_my_profile"],
                    callback_data=CALLBACK_PROFILE_MY_PROFILE,
                ),
                Button(
                    text=texts["btn_edit_profile"],
                    callback_data=CALLBACK_PROFILE_EDIT,
                ),
            ],
            [
                Button(
                    text=texts.get("btn_help", "Помощь"),
                    callback_data="customer:help",
                ),
                Button(
                    text=texts.get("btn_all_services", "Все услуги"),
                    callback_data="customer:services",
                ),
            ],
            [
                Button(
                    text=texts.get("btn_rate_creators", "Оценить авторов"),
                    callback_data="customer:ratings",
                ),
                partner_menu_button(texts),
            ],
        ],
    )


def blogger_profile_view_inline_keyboard(
    texts: dict[str, str],
    confirmed: bool,
) -> Keyboard:
    """Inline: Edit, Confirm Instagram, Back. Needs: btn_*."""

    rows: list[list[Button]] = [
        [
            Button(
                text=texts["btn_edit_profile"],
                callback_data=CALLBACK_PROFILE_EDIT,
            )
        ],
    ]
    if not confirmed:
        rows.append(
            [
                Button(
                    text=texts["btn_confirm_instagram"],
                    callback_data=CALLBACK_PROFILE_CONFIRM_INSTAGRAM,
                )
            ]
        )
    rows.append(
        [
            Button(
                text=texts["btn_my_profile"],
                callback_data=CALLBACK_PROFILE_MY_PROFILE,
            )
        ]
    )
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def edit_profile_type_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Edit type keys: btn_edit_profile_blogger, btn_edit_profile_advertiser."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_edit_profile_blogger"],
                    callback_data=CALLBACK_PROFILE_EDIT_TYPE_BLOGGER,
                )
            ],
            [
                Button(
                    text=texts["btn_edit_profile_advertiser"],
                    callback_data=CALLBACK_PROFILE_EDIT_TYPE_ADVERTISER,
                )
            ],
            [
                Button(
                    text=texts["btn_my_profile"],
                    callback_data=CALLBACK_PROFILE_MY_PROFILE,
                )
            ],
        ],
    )


def edit_field_inline_keyboard(
    field_rows: list[list[tuple[str, str]]],
    texts: dict[str, str],
) -> Keyboard:
    """Profile fields (label, key). Needs: btn_my_profile."""

    rows: list[list[Button]] = []
    for row in field_rows:
        rows.append(
            [
                Button(
                    text=label,
                    callback_data=CALLBACK_PROFILE_EDIT_FIELD_PREFIX + key,
                )
                for label, key in row
            ]
        )
    rows.append(
        [
            Button(
                text=texts["btn_my_profile"],
                callback_data=CALLBACK_PROFILE_MY_PROFILE,
            ),
        ]
    )
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def edit_audience_gender_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Audience. Needs: btn_audience_f, btn_audience_m, btn_audience_a."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_audience_f"],
                    callback_data=CALLBACK_PROFILE_AUDIENCE_F,
                ),
                Button(
                    text=texts["btn_audience_m"],
                    callback_data=CALLBACK_PROFILE_AUDIENCE_M,
                ),
            ],
            [
                Button(
                    text=texts["btn_audience_a"],
                    callback_data=CALLBACK_PROFILE_AUDIENCE_A,
                )
            ],
        ],
    )


def edit_blogger_gender_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Blogger gender choice. Needs: btn_gender_m, btn_gender_f."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_gender_m"],
                    callback_data=CALLBACK_PROFILE_BLOGGER_GENDER_M,
                ),
                Button(
                    text=texts["btn_gender_f"],
                    callback_data=CALLBACK_PROFILE_BLOGGER_GENDER_F,
                ),
            ],
        ],
    )


def edit_audience_age_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Audience age choice. Needs: btn_age_*."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_age_0_17"],
                    callback_data=CALLBACK_PROFILE_AGE_0_17,
                ),
                Button(
                    text=texts["btn_age_18_24"],
                    callback_data=CALLBACK_PROFILE_AGE_18_24,
                ),
                Button(
                    text=texts["btn_age_25_34"],
                    callback_data=CALLBACK_PROFILE_AGE_25_34,
                ),
            ],
            [
                Button(
                    text=texts["btn_age_35_44"],
                    callback_data=CALLBACK_PROFILE_AGE_35_44,
                ),
                Button(
                    text=texts["btn_age_45_99"],
                    callback_data=CALLBACK_PROFILE_AGE_45_99,
                ),
            ],
        ],
    )


def edit_barter_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Barter choice. Needs: btn_barter_yes, btn_barter_no."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_barter_yes"],
                    callback_data=CALLBACK_PROFILE_BARTER_Y,
                ),
                Button(
                    text=texts["btn_barter_no"],
                    callback_data=CALLBACK_PROFILE_BARTER_N,
                ),
            ],
        ],
    )


def edit_work_format_inline_keyboard(texts: dict[str, str]) -> Keyboard:
    """Work format. Needs: btn_work_format_ads, btn_work_format_ugc_only."""

    return Keyboard(
        kind=KeyboardKind.INLINE,
        rows=[
            [
                Button(
                    text=texts["btn_work_format_ads"],
                    callback_data=CALLBACK_PROFILE_WORK_ADS,
                )
            ],
            [
                Button(
                    text=texts["btn_work_format_ugc_only"],
                    callback_data=CALLBACK_PROFILE_WORK_UGC,
                )
            ],
        ],
    )


def language_inline_keyboard(languages: "list[Language]") -> Keyboard:
    """Inline keyboard with language buttons (2 per row).

    Button text: name_native. Callback: lang:<code>
    """
    buttons = [
        Button(
            text=lang.name_native,
            callback_data=f"{CALLBACK_LANG_PREFIX}{lang.code}",
        )
        for lang in languages
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def country_inline_keyboard(countries: "list[Country]") -> Keyboard:
    """Inline keyboard with country buttons (2 per row).

    Button text: name_native (currency_symbol).
    Callback: country:<code>
    """
    buttons = [
        Button(
            text=f"{c.name_native} ({c.currency_symbol})",
            callback_data=f"{CALLBACK_COUNTRY_PREFIX}{c.code}",
        )
        for c in countries
    ]
    # 2 per row
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)


def country_change_inline_keyboard(countries: "list[Country]") -> Keyboard:
    """Inline keyboard for /country command (2 per row).

    Button text: name_native (currency_symbol).
    Callback: chg_country:<code>
    """
    buttons = [
        Button(
            text=f"{c.name_native} ({c.currency_symbol})",
            callback_data=f"{CALLBACK_CHANGE_COUNTRY_PREFIX}{c.code}",
        )
        for c in countries
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return Keyboard(kind=KeyboardKind.INLINE, rows=rows)
