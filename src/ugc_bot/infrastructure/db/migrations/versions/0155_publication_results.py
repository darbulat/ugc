"""Record publication deadlines and links on pilot orders."""

import sqlalchemy as sa
from alembic import op

from ugc_bot.infrastructure.db.publication_result_models import (
    PILOT_ORDERS,
    RESULTS,
)

revision = "0155_publication_results"
down_revision = "0154_order_dispatch_geography"
branch_labels = None
depends_on = None


CONTACT_KEYS = (
    "msg_advertiser_new_response_what_next",
    "msg_blogger_after_response_what_next",
    "msg_blogger_selection_interest_saved",
    "msg_fb_postpone_ok_adv",
    "msg_offer_accepted",
    "msg_order_created",
    "offer_how_it_works",
)

CONTACT_COPY = {
    "ru": [
        (
            "Связь начинается с вашей стороны",
            "Напишите автору, чтобы согласовать детали",
        ),
        (
            "Связь всегда начинается с вашей стороны",
            "Напишите автору, чтобы согласовать детали",
        ),
        (
            "Креатор не видит ваши контакты и не может написать первым",
            "После передачи контактов обсудите условия напрямую",
        ),
        (
            "Ожидайте сообщения заказчика.",
            "Свяжитесь по доступному контакту или проверьте Direct.",
        ),
        (
            "Ожидайте связи от рекламодателя.",
            "Свяжитесь по доступному контакту или проверьте Direct.",
        ),
        (
            "Ожидайте сообщение от заказчика — он получил ссылку на"
            " Instagram и напишет первым",
            "Свяжитесь по доступному контакту или проверьте Direct.",
        ),
        (
            "Заказчик получает ваш профиль и пишет вам первым",
            "После передачи контактов обсудите условия напрямую",
        ),
    ],
    "en": [
        (
            "You need to initiate contact",
            "Message the creator to agree on the details",
        ),
        (
            "You always initiate contact",
            "Message the creator to agree on the details",
        ),
        ("You initiate contact", "Message the creator to agree on the details"),
        (
            "The creator cannot see your contacts and cannot message first",
            "Once contacts are shared, discuss the terms directly",
        ),
        (
            "Please wait for the client to contact you.",
            "Use the available contact or check your Direct requests.",
        ),
        (
            "Wait for the advertiser to contact you.",
            "Use the available contact or check your Direct requests.",
        ),
        (
            "Wait for the advertiser to message — they have your"
            " Instagram link and will reach out first",
            "Use the available contact or check your Direct requests.",
        ),
        (
            "The advertiser gets your profile and contacts you first",
            "Once contacts are shared, discuss the terms directly",
        ),
    ],
    "be": [
        (
            "Сувязь пачынаецца з вашага боку",
            "Напішыце аўтару, каб узгадніць дэталі",
        ),
        (
            "Сувязь заўсёды пачынаецца з вашага боку",
            "Напішыце аўтару, каб узгадніць дэталі",
        ),
        (
            "Крэатар не бачыць вашы кантакты і не можа напісаць першым",
            "Пасля абмену кантактамі абмяркуйце ўмовы наўпрост",
        ),
        (
            "Чакайце паведамлення заказчыка.",
            "Напішыце па даступным кантакце або праверце Direct.",
        ),
        (
            "Чакайце сувязі ад рэкламадаўцы.",
            "Напішыце па даступным кантакце або праверце Direct.",
        ),
        (
            "Чакайце паведамленне ад заказчыка — ён атрымаў спасылку на"
            " Instagram і напіша першым",
            "Напішыце па даступным кантакце або праверце Direct.",
        ),
        (
            "Заказчык атрымлівае ваш профіль і піша вам першым",
            "Пасля абмену кантактамі абмяркуйце ўмовы наўпрост",
        ),
    ],
    "kk": [
        ("Байланыс сізден басталады", "Шарттарды келісу үшін авторға жазыңыз"),
        (
            "Байланыс әрқашан сізден басталады",
            "Шарттарды келісу үшін авторға жазыңыз",
        ),
        ("Байланысты сіз бастайсыз", "Шарттарды келісу үшін авторға жазыңыз"),
        (
            "Креатор сіздің контактыларыңызды көрмейді және бірінші жаза"
            " алмайды",
            "Байланыс деректерін алған соң шарттарды тікелей келісіңіз",
        ),
        (
            "Тапсырыс берушінің хабарын күтіңіз.",
            "Көрсетілген байланыс арқылы жазыңыз немесе Direct сұрауларын"
            " тексеріңіз.",
        ),
        (
            "Жарнама берушінің байланысын күтіңіз.",
            "Көрсетілген байланыс арқылы жазыңыз немесе Direct сұрауларын"
            " тексеріңіз.",
        ),
        (
            "Жарнама берушінің хабарламасын күтіңіз — оған Instagram"
            " сілтемесі бар және ол алдымен жазады",
            "Көрсетілген байланыс арқылы жазыңыз немесе Direct сұрауларын"
            " тексеріңіз.",
        ),
        (
            "Жарнама беруші профиліңізді алып сізге алдымен жазады",
            "Байланыс деректерін алған соң шарттарды тікелей келісіңіз",
        ),
    ],
    "uz": [
        (
            "Muloqotni siz boshlashingiz kerak",
            "Tafsilotlarni kelishish uchun muallifga yozing",
        ),
        (
            "Muloqot doimo sizdan boshlanadi",
            "Tafsilotlarni kelishish uchun muallifga yozing",
        ),
        (
            "Muloqotni siz boshlaysiz",
            "Tafsilotlarni kelishish uchun muallifga yozing",
        ),
        (
            "Kreator sizning kontaktlaringizni ko'rmaydi va birinchi yoza"
            " olmaydi",
            "Kontaktlar berilgach, shartlarni bevosita kelishing",
        ),
        (
            "Buyurtmachining xabarini kuting.",
            "Ko‘rsatilgan kontaktga yozing yoki Direct so‘rovlarini"
            " tekshiring.",
        ),
        (
            "Reklamachining xabarini kuting.",
            "Ko‘rsatilgan kontaktga yozing yoki Direct so‘rovlarini"
            " tekshiring.",
        ),
        (
            "Buyurtmachidan xabar kuting — u Instagram havolangizni oldi"
            " va birinchi o'zi yozadi",
            "Ko‘rsatilgan kontaktga yozing yoki Direct so‘rovlarini"
            " tekshiring.",
        ),
        (
            "Buyurtmachi profilingizni oladi va birinchi o'zi yozadi",
            "Kontaktlar berilgach, shartlarni bevosita kelishing",
        ),
    ],
}


def upgrade() -> None:
    # Freeze the original one-client pilot schema at this revision.
    op.create_table(
        "publication_pilot_orders",
        sa.Column(
            "order_id",
            sa.Uuid,
            sa.ForeignKey("orders.order_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "client_id",
            sa.Uuid,
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("result_days", sa.Integer, nullable=False),
        sa.CheckConstraint("result_days IN (3, 7, 14)"),
    )
    RESULTS.create(op.get_bind())
    texts = sa.table(
        "bot_texts", sa.column("key"), sa.column("locale"), sa.column("value")
    )
    for locale, replacements in CONTACT_COPY.items():
        for old, new in replacements:
            op.get_bind().execute(
                texts.update()
                .where(
                    texts.c.locale == locale,
                    texts.c.key.in_(CONTACT_KEYS),
                    texts.c.value.contains(old),
                )
                .values(value=sa.func.replace(texts.c.value, old, new))
            )


def downgrade() -> None:
    RESULTS.drop(op.get_bind())
    PILOT_ORDERS.drop(op.get_bind())
