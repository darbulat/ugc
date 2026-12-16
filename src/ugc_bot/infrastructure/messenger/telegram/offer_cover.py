"""Delivery-only covers. Original attachments stay unchanged."""

import asyncio
from functools import cache, lru_cache
from io import BytesIO
from pathlib import Path
from uuid import UUID

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from ugc_bot.infrastructure.order_images import image_path

SIZE = (1024, 576)


def _seam(strip: Image.Image, rows: range) -> int | None:
    """Skip near-white JPEG ringing, requiring a distinct edge."""
    for row in rows:
        line = strip.crop((0, row, strip.width, row + 1))
        if sum(line.histogram()[:225]) > strip.width / 3:
            return row
    return None


def _unpad(image: Image.Image) -> Image.Image:
    """Undo the symmetric white canvas used by square order uploads."""
    side = image.width
    if side != image.height or side < 100:
        return image
    gray = image.convert("L")
    box = gray.point(lambda x: 255 if x < 245 else 0).getbbox()
    if not box:
        return image
    x, y, right, bottom = box
    tolerance = max(3, side // 150)
    # Require content across the other axis, and a distinct edge at
    # both seams. Leave white artwork and ambiguous borders intact.
    for vertical in (True, False):
        start, end = (y, bottom) if vertical else (x, right)
        span = right - x if vertical else bottom - y
        if (
            span < side - tolerance
            or min(start, side - end) < side * 0.02
            or abs(start - (side - end)) > tolerance
            or end - start < side // 12
        ):
            continue
        strip = gray if vertical else gray.transpose(Image.Transpose.TRANSPOSE)
        first = _seam(strip, range(start, start + tolerance))
        last = _seam(strip, range(end - 1, end - tolerance - 1, -1))
        if first is None or last is None:
            return image
        if vertical:
            return image.crop((0, first, side, last + 1))
        return image.crop((first, 0, last + 1, side))
    return image


def render_offer_cover(data: bytes) -> bytes:
    with Image.open(BytesIO(data), formats=("JPEG", "PNG")) as source:
        pixels = source.width * source.height
        if pixels > 12_000_000 or max(source.size) > 20 * min(source.size):
            raise ValueError("offer_photo_too_large")
        image = _unpad(ImageOps.exif_transpose(source).convert("RGB"))
    sharp = ImageOps.contain(image, SIZE, Image.Resampling.LANCZOS)
    if sharp.size == SIZE:
        cover = sharp
    else:
        background = image.resize((256, 144))
        background = background.filter(ImageFilter.GaussianBlur(10))
        cover = background.point(lambda x: x * 0.8).resize(SIZE)
        cover.paste(
            sharp,
            ((SIZE[0] - sharp.width) // 2, (SIZE[1] - sharp.height) // 2),
        )
    output = BytesIO()
    cover.save(output, format="JPEG", quality=91)
    return output.getvalue()


@lru_cache(maxsize=32)
def _render_file(path: Path, _mtime: int) -> bytes:
    return render_offer_cover(path.read_bytes())


async def private_offer_cover(reference: str) -> bytes:
    path = image_path(UUID(reference.removeprefix("order-image:")))

    def read() -> bytes:
        # Check existence even on cache hits, including after deletion.
        return _render_file(path, path.stat().st_mtime_ns)

    return await asyncio.to_thread(read)


@cache
def neutral_offer_cover() -> bytes:
    width, height = SIZE
    image = (
        Image.linear_gradient("L")
        .rotate(90, expand=True)
        .resize((width, height))
    )
    cover = Image.composite(
        Image.new("RGB", (width, height), "#dffac7"),
        Image.new("RGB", (width, height), "#a9e9cb"),
        image,
    )
    draw = ImageDraw.Draw(cover, "RGBA")
    for offset in (0, 54, 108):
        draw.ellipse(
            (555 + offset, -45, 1145 - offset, 615),
            outline=(28, 86, 55, 103),
            width=3,
        )
    draw.text(
        (72, 210),
        "UGC",
        font=ImageFont.load_default(size=104),
        fill="#153524",
    )
    draw.rounded_rectangle((78, 345, 201, 352), radius=4, fill="#153524")
    output = BytesIO()
    cover.save(output, format="JPEG", quality=90, optimize=True)
    return output.getvalue()
