"""An editable draft, without documents, payment authority or user data."""

import re
from dataclasses import asdict

from ugc_bot.application.payout_contract_ports import PayoutFieldDefinition

METHODS = {
    "Счёт": {"bank_account", "ru_bank_bik"},
    "СБП": {"sbp_phone", "sbp_bank"},
}
STATUSES = ("Физическое лицо", "Самозанятый", "ИП")
ROUTE_FIELDS = set().union(*METHODS.values())


def requires_ndfl(details: dict[str, str]) -> bool:
    # Older templates allowed free text. An unknown status needs an explicit
    # calculation (possibly zero), never an implicit exemption.
    return details.get("legal_status") not in ("Самозанятый", "ИП")


def confirmed_ndfl(details, gross: int, amount: int | None) -> int:
    """Only an operator may supply the accountant's whole-ruble calculation."""
    if not requires_ndfl(details):
        if amount is not None:
            raise ValueError("payout_ndfl_invalid")
        return 0
    if type(amount) is not int or not 0 <= amount < gross or amount % 100:
        raise ValueError("payout_ndfl_invalid")
    return amount


def _labels(ru, en, kk, be, uz):
    return dict(ru=ru, en=en, kk=kk, be=be, uz=uz)


def rub_bank_draft():
    fields = (
        PayoutFieldDefinition(
            key="recipient_name",
            labels=_labels(
                "ФИО получателя как в банке",
                "Full name as registered with the bank",
                "Банктегі толық аты-жөніңіз",
                "Поўнае імя атрымальніка як у банку",
                "Bankda ko‘rsatilgan to‘liq ism",
            ),
        ),
        PayoutFieldDefinition(
            key="legal_status",
            labels=_labels(
                "Статус получателя",
                "Recipient status",
                "Алушының мәртебесі",
                "Статус атрымальніка",
                "Oluvchi maqomi",
            ),
            allowed_values=STATUSES,
        ),
        PayoutFieldDefinition(
            key="rub_method",
            labels=_labels(
                "Способ получения",
                "Payout method",
                "Төлем алу тәсілі",
                "Спосаб атрымання",
                "To‘lov usuli",
            ),
            allowed_values=tuple(METHODS),
        ),
        PayoutFieldDefinition(
            key="sbp_phone",
            labels=_labels(
                "Телефон для СБП",
                "SBP phone number",
                "СБП үшін телефон",
                "Тэлефон для СБП",
                "SBP telefon raqami",
            ),
            help=_labels(
                "Введите +7 и 10 цифр без пробелов. Не сообщайте коды из СМС.",
                "Enter +7 and 10 digits without spaces. Never share SMS codes.",
                "+7 және 10 санды бос орынсыз енгізіңіз. SMS кодын жібермеңіз.",
                "+7 і 10 лічбаў без прабелаў. Не паведамляйце коды з СМС.",
                "+7 va 10 ta raqam, bo‘sh joysiz. SMS kodini bermang.",
            ),
        ),
        PayoutFieldDefinition(
            key="sbp_bank",
            labels=_labels(
                "Название банка получателя в СБП",
                "Recipient bank name in SBP",
                "СБП жүйесіндегі алушы банкінің атауы",
                "Назва банка атрымальніка ў СБП",
                "Oluvchi bankining SBPdagi nomi",
            ),
        ),
        PayoutFieldDefinition(
            key="ru_bank_bik",
            labels=_labels(
                "БИК банка получателя (9 цифр)",
                "Recipient bank BIK (9 digits)",
                "Алушы банкінің БСК (9 сан)",
                "БІК банка атрымальніка (9 лічбаў)",
                "Oluvchi bankining BIK kodi (9 ta raqam)",
            ),
        ),
        PayoutFieldDefinition(
            key="bank_account",
            labels=_labels(
                "Счёт получателя (20 цифр)",
                "Recipient account (20 digits)",
                "Алушының шоты (20 сан)",
                "Рахунак атрымальніка (20 лічбаў)",
                "Oluvchining hisob raqami (20 ta raqam)",
            ),
            help=_labels(
                "Введите номер счёта без пробелов. Не указывайте данные карты.",
                "Enter the account number without spaces. Omit card details.",
                "Шот нөмірін бос орынсыз енгізіңіз. Карта деректерін жазбаңыз.",
                "Увядзіце нумар рахунку без прабелаў. Не ўводзьце даныя карты.",
                "Hisob raqamini bo‘sh joysiz kiriting. Karta raqamini yozmang.",
            ),
        ),
    )
    return {
        "required_fields": [f.key for f in fields],
        "field_definitions": [asdict(f) for f in fields],
    }


def validate_routes(definitions):
    """Reserve the new method selector for complete, unambiguous forms."""
    fields = {d["key"]: d["allowed_values"] for d in definitions}
    if "rub_method" not in fields:
        return
    if (
        not fields.keys() >= ROUTE_FIELDS
        or set(fields["rub_method"] or ()) != METHODS.keys()
        or set(fields["legal_status"] or ()) != set(STATUSES)
        or any(fields[k] is not None for k in ROUTE_FIELDS | {"recipient_name"})
    ):
        raise ValueError("payout_field_definitions_invalid")


def _named(value: str) -> bool:
    return value.isprintable() and any(c.isalpha() for c in value)


def validate_details(required, details: dict[str, str]) -> None:
    # Legacy contracts still require exactly their original fields.
    expected = set(required)
    if "rub_method" in expected:
        method = details.get("rub_method", "")
        if method not in METHODS:
            raise ValueError("payout_requisites_permitted_value_required")
        expected = (expected - ROUTE_FIELDS) | METHODS[method]
    if set(details) != expected:
        raise ValueError("payout_accepted_terms_and_fields_required")
    if "rub_method" not in expected:
        return
    name = details["recipient_name"]
    if not _named(name) or any(c.isnumeric() for c in name):
        raise ValueError("payout_requisites_fields_invalid")
    if details["rub_method"] == "СБП":
        if not re.fullmatch(
            r"\+7[0-9]{10}", details["sbp_phone"]
        ) or not _named(details["sbp_bank"]):
            raise ValueError("payout_requisites_fields_invalid")
    elif not re.fullmatch(
        r"[0-9]{9}", details["ru_bank_bik"]
    ) or not re.fullmatch(r"[0-9]{20}", details["bank_account"]):
        raise ValueError("payout_requisites_fields_invalid")


def masked_destination(details):
    if details.get("rub_method") == "СБП":
        return "СБП ••••" + details.get("sbp_phone", "")[-4:]
    prefix = "Счёт " if details.get("rub_method") == "Счёт" else ""
    return prefix + "••••" + details.get("bank_account", "")[-4:]


def mask(value):
    if isinstance(value, str) and re.fullmatch(
        r"••••[\s\S]{0,4}|(?:СБП|Счёт) ••••[0-9]{4}", value
    ):
        return value
    return None
