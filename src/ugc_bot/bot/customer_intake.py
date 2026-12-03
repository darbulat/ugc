"""Shared Telegram/MAX completion of a saved, server-priced customer brief."""

import logging
from asyncio import to_thread
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from uuid import UUID, uuid4

from PIL import Image, ImageOps
from pillow_heif import HeifImageFile, get_file_mimetype

from ugc_bot.application.messenger.dto import Button, Keyboard, KeyboardKind
from ugc_bot.application.native_principal_ports import (
    AuthenticatedMessengerPrincipal,
)
from ugc_bot.application.services.order_image_service import MAX_IMAGE_BYTES
from ugc_bot.bot.telegram.handlers.order_creation_states import (
    OrderCreationStates,
)
from ugc_bot.bot.texts.defaults.customer import customer_text
from ugc_bot.domain.enums import OrderType
from ugc_bot.domain.order_display import public_order_number
from ugc_bot.domain.order_intake import OrderIntakeCommand
from ugc_bot.domain.order_targeting import OrderTargeting
from ugc_bot.domain.social import ORDER_TARGET_PLATFORMS, SocialPlatform

TELEGRAM_ORDER_IMAGE_SIZE = (1080, 1080)
ACCOMPANIMENT_CALLBACK_PREFIX = "order:manager:"
CONSULTATION_CALLBACK_PREFIX = "order:consult:"
logger = logging.getLogger(__name__)
UNAVAILABLE = (
    "Оформление сейчас недоступно. Обратитесь в поддержку через «Помощь». "
    "Бриф сохранён; вы можете повторить действие."
)


def _minor_as_decimal(value: int) -> Decimal:
    whole, cents = divmod(value, 100)
    return Decimal(f"{whole}.{cents:02d}")


def format_rubles(minor: int) -> str:
    whole, cents = divmod(minor, 100)
    amount = f"{whole:,}".replace(",", " ")
    return f"{amount},{cents:02d}" if cents else amount


def principal_for(incoming, user_id):
    return AuthenticatedMessengerPrincipal(
        user_id, incoming.user.messenger_type.value, incoming.user.external_id
    )


async def record_activity(
    incoming, user_id, service, event, order_id=None, *, intent_id=None
):
    if service is not None:
        try:
            extra = {"intent_id": UUID(str(intent_id))} if intent_id else {}
            await service.record_activity(
                user_id,
                event,
                order_id,
                principal=principal_for(incoming, user_id),
                **extra,
            )
        except Exception as exc:
            # Reminders are auxiliary; a transient failure must not block the
            # brief or conceal an order that has already been saved.
            logger.warning(
                "Customer activity unavailable",
                extra={
                    "platform": incoming.user.messenger_type.value,
                    "error_type": type(exc).__name__,
                },
            )


async def begin_intake(incoming, user_id, state, followup):
    intent_id = uuid4()
    await state.update_data(intake_funnel_id=str(intent_id))
    if followup is not None:
        try:
            registered = await followup.register_brief(
                user_id, principal=principal_for(incoming, user_id)
            )
            if isinstance(registered, UUID):
                intent_id = registered
                await state.update_data(intake_funnel_id=str(intent_id))
        except Exception as exc:
            logger.warning(
                "Customer brief registration unavailable",
                extra={"error_type": type(exc).__name__},
            )
    await record_activity(
        incoming, user_id, followup, "brief_opened", intent_id=intent_id
    )


async def ask_platforms(incoming, state, messenger, intake):
    data = await state.get_data()
    user_id = UUID(str(data["user_id"]))
    try:
        eligible = await intake.eligible_policies(
            user_id, principal=principal_for(incoming, user_id)
        )
    except (ValueError, PermissionError, LookupError):
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(
                data.get("locale", "ru"), "customer_unavailable"
            ),
        )
        return
    if eligible.writes_paused or not eligible.policies:
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(
                data.get("locale", "ru"), "customer_unavailable"
            ),
        )
        return
    policy = max(eligible.policies, key=lambda item: item.effective_from)
    # Snapshot all command inputs before creation. Network retries reuse them.
    await state.update_data(
        intake_policy=policy.version,
        intake_selection_minor=policy.selection_minor,
        intake_accompaniment_minor=policy.accompaniment_minor,
        intake_consultation_minor=getattr(eligible, "consultation_minor", None),
        intake_operation_key=data.get("intake_operation_key") or str(uuid4()),
        intake_due_at=data.get("intake_due_at")
        or (datetime.now(UTC) + timedelta(days=7)).isoformat(),
    )
    await messenger.send_text(
        chat_id=incoming.chat_id,
        text=customer_text(data.get("locale", "ru"), "customer_platforms"),
    )
    await state.set_state(OrderCreationStates.platforms.state)


async def choose_platforms(
    incoming, state, messenger, intake, *, accompaniment_buttons=False
):
    data = await state.get_data()
    raw = (incoming.text or "").lower().replace(" ", "")
    try:
        platforms = tuple(
            sorted({SocialPlatform(p).value for p in raw.split(",")})
        )
        if any(p not in ORDER_TARGET_PLATFORMS for p in platforms):
            raise ValueError("Invalid order platform")
    except ValueError:
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(data.get("locale", "ru"), "customer_platforms"),
        )
        return
    await state.update_data(platforms=list(platforms))
    data = await state.get_data()
    count = data["bloggers_needed"]
    if accompaniment_buttons:
        locale = data.get("locale", "ru")
        key = data["intake_operation_key"]
        selection = data["intake_selection_minor"] * count
        with_manager = selection + data["intake_accompaniment_minor"] * count
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(locale, "customer_manager_choice", count=count),
            parse_mode="HTML",
            keyboard=Keyboard(
                kind=KeyboardKind.INLINE,
                rows=[
                    [
                        Button(
                            text=customer_text(
                                locale,
                                f"customer_manager_{choice}",
                                total=format_rubles(total),
                            ),
                            callback_data=f"{ACCOMPANIMENT_CALLBACK_PREFIX}{choice}:{key}",
                        )
                    ]
                    for choice, total in (
                        ("no", selection),
                        ("yes", with_manager),
                    )
                ],
            ),
        )
        await state.set_state(OrderCreationStates.accompaniment_choice.state)
        return
    selection = _minor_as_decimal(data["intake_selection_minor"] * count)
    unit = _minor_as_decimal(data["intake_accompaniment_minor"])
    await messenger.send_text(
        chat_id=incoming.chat_id,
        text=customer_text(
            data.get("locale", "ru"),
            "customer_accompaniment",
            count=count,
            selection=selection,
            unit=unit,
        )
        + "\n"
        + customer_text(data.get("locale", "ru"), "customer_payment_together"),
    )
    await state.set_state(OrderCreationStates.accompaniment.state)


def command_from_state(data, incoming):
    count = data["bloggers_needed"]
    accompanied = data["accompaniment_count"]
    return OrderIntakeCommand(
        client_id=UUID(str(data["user_id"])),
        operation_key=data["intake_operation_key"],
        policy_version=data["intake_policy"],
        product_link=data["product_link"],
        offer_text=data["offer_text"],
        honorarium=Decimal(str(data.get("price", 0))),
        selection_due_at=datetime.fromisoformat(data["intake_due_at"]),
        contact_reference=f"{incoming.user.messenger_type.value}:{incoming.user.external_id}",
        service_mode="with_manager" if accompanied else "self_service",
        accompaniment_ordinals=frozenset(range(1, accompanied + 1)),
        position_count=count,
        consultation_requested=data.get("consultation_requested", False),
        order_type=OrderType(data["order_type"]),
        result_days=data.get("result_days"),
        barter_description=data.get("barter_description"),
        targeting=OrderTargeting(
            geography=data.get("geography"),
            platforms=tuple(data.get("platforms", ())),
            content_usage=data.get("content_usage"),
            deadlines=data.get("deadlines"),
        ),
        image_token=UUID(data["image_token"])
        if data.get("image_token")
        else None,
        funnel_id=UUID(data["intake_funnel_id"])
        if data.get("intake_funnel_id")
        else None,
    )


async def complete_intake(
    incoming,
    state,
    messenger,
    intake,
    followup=None,
    *,
    selected_count=None,
    expected_key=None,
    consultation_requested=False,
    send_receipt=True,
):
    data = await state.get_data()
    if (
        expected_key is not None
        and data.get("intake_operation_key") != expected_key
    ):
        return None
    if selected_count is not None:
        data["accompaniment_count"] = selected_count
    elif "accompaniment_count" not in data:
        try:
            count = int(incoming.text or "")
            if not 0 <= count <= data["bloggers_needed"]:
                raise ValueError("count")
        except ValueError:
            await messenger.send_text(
                chat_id=incoming.chat_id,
                text=customer_text(
                    data.get("locale", "ru"),
                    "customer_count",
                    count=data["bloggers_needed"],
                ),
            )
            return None
        await state.update_data(accompaniment_count=count)
        data = await state.get_data()
    data["consultation_requested"] = consultation_requested
    try:
        command = command_from_state(data, incoming)
        result = await intake.create(
            command, principal=principal_for(incoming, command.client_id)
        )
    except (ValueError, PermissionError, LookupError):
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(
                data.get("locale", "ru"), "customer_unavailable"
            ),
        )
        return None
    if (
        expected_key is None
        or (await state.get_data()).get("intake_operation_key") == expected_key
    ):
        await state.update_data(saved_order_id=str(result.order_id))
    await record_activity(
        incoming,
        command.client_id,
        followup,
        "order_created",
        result.order_id,
        intent_id=command.funnel_id,
    )
    if not send_receipt:
        return result
    await messenger.send_text(
        chat_id=incoming.chat_id,
        text=customer_text(
            data.get("locale", "ru"),
            "customer_receipt",
            number=public_order_number(result.order_id),
            title=command.offer_text[:80],
            count=command.position_count,
            selection=_minor_as_decimal(result.selection_base_minor),
            accompanied=data["accompaniment_count"],
            accompaniment=_minor_as_decimal(
                result.total_minor - result.selection_base_minor
            ),
            total=_minor_as_decimal(result.total_minor),
        )
        + (
            "\n"
            + customer_text(
                data.get("locale", "ru"), "customer_payment_together"
            )
            if data["accompaniment_count"]
            else ""
        ),
    )
    return result


def _open_telegram_photo(buffer: BytesIO) -> Image.Image:
    if get_file_mimetype(buffer).startswith(("image/heic", "image/heif")):
        # Open HEIF directly to keep Pillow's registered formats unchanged.
        return HeifImageFile(buffer)
    return Image.open(buffer, formats=("JPEG", "PNG", "WEBP"))


def _fit_telegram_photo(data: bytes) -> bytes:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image_too_large")
    try:
        with BytesIO(data) as buffer, _open_telegram_photo(buffer) as source:
            if (
                Image.MAX_IMAGE_PIXELS is not None
                and source.width * source.height > Image.MAX_IMAGE_PIXELS
            ):
                raise ValueError("image_invalid")
            if (
                source.format == "JPEG"
                and source.size == TELEGRAM_ORDER_IMAGE_SIZE
                and source.getexif().get(274, 1) == 1
            ):
                return data

            source.draft("RGB", TELEGRAM_ORDER_IMAGE_SIZE)
            ImageOps.exif_transpose(source, in_place=True)
            side = TELEGRAM_ORDER_IMAGE_SIZE[0]
            scale = side / max(source.size)
            width = max(1, round(source.width * scale))
            height = max(1, round(source.height * scale))
            fitted = source.resize(
                (width, height), Image.Resampling.LANCZOS
            ).convert("RGBA")
            with Image.new("RGB", TELEGRAM_ORDER_IMAGE_SIZE, "white") as square:
                square.paste(
                    fitted,
                    ((side - width) // 2, (side - height) // 2),
                    fitted.getchannel("A"),
                )
                with BytesIO() as result:
                    square.save(result, format="JPEG", quality=86)
                    return result.getvalue()
    except (
        EOFError,
        OSError,
        RuntimeError,
        SyntaxError,
        ValueError,
        Image.DecompressionBombError,
    ) as exc:
        raise ValueError("image_invalid") from exc


async def upload_telegram_image(message, incoming, state, messenger, images):
    data = await state.get_data()
    document = getattr(message, "document", None)
    photos = getattr(message, "photo", None)
    media = document or (photos[-1] if photos else None)
    if media is None:
        return False
    try:
        if images is None:
            raise ValueError("image_upload_unavailable")
        size = getattr(media, "file_size", None)
        if size is not None and size > MAX_IMAGE_BYTES:
            raise ValueError("image_too_large")
        buffer = await message.bot.download(media.file_id)
        if buffer is None:
            raise ValueError("image_invalid")
        with buffer:
            source = buffer.read(MAX_IMAGE_BYTES + 1)
        jpeg = await to_thread(_fit_telegram_photo, source)
        data = await state.get_data()
        user_id = UUID(str(data["user_id"]))
        image = await images.upload(
            user_id, jpeg, principal=principal_for(incoming, user_id)
        )
    except (ValueError, PermissionError, LookupError) as exc:
        reason = (
            str(exc)
            if str(exc) in {"image_too_large", "image_invalid"}
            else "image_upload_unavailable"
        )
        await messenger.send_text(
            chat_id=incoming.chat_id,
            text=customer_text(data.get("locale", "ru"), reason)
            + " "
            + customer_text(data.get("locale", "ru"), "customer_image_hint"),
        )
        return False
    await state.update_data(
        image_token=str(image.token), product_photo_file_id=None
    )
    return True
