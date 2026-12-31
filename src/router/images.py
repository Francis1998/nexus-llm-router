"""Image parts of chat messages: strict parsing, size limits, and a token bound.

Only base64 data URLs are accepted. The gateway never fetches a URL, so it cannot
be used to reach internal hosts, and it can check every image before a provider
sees it. Error messages name a field and a limit, never image data.
"""

from __future__ import annotations

import binascii
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal, get_args

VISION_CAPABILITY = "vision"
"""Capability name (``/v1/models`` ``nexus.capabilities``) of models that read images."""

MAX_IMAGES_PER_REQUEST = 20
"""Anthropic applies a stricter size limit to every image of a request with more than 20."""
MAX_IMAGE_BYTES = 5 * 1024 * 1024
"""Decoded size of one image (Anthropic accepts 10 MB base64-encoded)."""
MAX_REQUEST_IMAGE_BYTES = 12 * 1024 * 1024
"""Decoded size of all images: 16 MiB as base64."""
MAX_IMAGE_REQUEST_BYTES = 19_000_000
"""Base64 images plus text and tools. Gemini accepts 20 MB for a whole request with inline
data; the difference is left for field names and escaping."""
MAX_IMAGE_SIDE_PX = 8000
"""Anthropic's largest image side."""
MAX_IMAGE_PATCHES = 30_000
"""OpenAI refuses an image that needs more 32 x 32 pixel patches."""

IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")

ImageDetail = Literal["auto", "low", "high", "original"]

_DATA_URL = re.compile(r"data:([a-z0-9.+/-]{1,64});base64,", re.IGNORECASE)
_MIME_ALIASES = {"image/jpg": "image/jpeg"}
_GEMINI_IMAGE_TOKENS = 1120
_MAX_PART_TYPE_CHARS = 40
_MAX_JPEG_SEGMENTS = 4096
# Start-of-frame markers carry the size; C4, C8, and CC share the range but are not frames.
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD9)})


class ContentPartError(ValueError):
    """An invalid content part; ``path`` locates it inside the message."""

    def __init__(self, path: str, reason: str, code: str = "invalid_value") -> None:
        """Initialize the error.

        Args:
            path: Location such as ``content[1].image_url.url``.
            reason: What is wrong, without quoting image data.
            code: OpenAI-style error code.
        """
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason
        self.code = code


@dataclass(frozen=True, slots=True)
class ImageInput:
    """One checked image. ``data`` (base64) is left out of ``repr`` so logs cannot show it."""

    mime_type: str
    data: str = field(repr=False)
    detail: ImageDetail | None
    size_bytes: int
    width: int
    height: int
    sha256: str

    @property
    def data_url(self) -> str:
        """Return the image as a ``data:`` URL."""
        return f"data:{self.mime_type};base64,{self.data}"

    @property
    def token_bound(self) -> int:
        """Return the most input tokens a provider should bill for this image.

        The largest of OpenAI's 1.2 tokens per 32-pixel patch, Anthropic's one token
        per 28-pixel patch, and Gemini's fixed 1,120. Downscaling by a provider or a
        lower ``detail`` only reduces the bill, so neither is modelled.
        """
        openai = -(-6 * _patches(self.width, self.height, 32) // 5)
        return max(openai, _patches(self.width, self.height, 28), _GEMINI_IMAGE_TOKENS)

    def audit_fields(self) -> dict[str, str | int]:
        """Return what the audit log may keep: type, size, and digest."""
        return {
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }

    def cache_fields(self) -> dict[str, str | None]:
        """Return what identifies the image in a cache key."""
        return {"mime_type": self.mime_type, "sha256": self.sha256, "detail": self.detail}


MessagePart = str | ImageInput
"""A text run or an image, in the order the client sent them."""


def join_text(parts: Sequence[MessagePart]) -> str:
    """Return the text of ``parts``, one line break between runs."""
    return "\n".join(part for part in parts if isinstance(part, str))


def check_totals(count: int, decoded_bytes: int, request_bytes: int = 0) -> None:
    """Refuse a request whose images are too many or too large in total.

    Args:
        count: Number of images.
        decoded_bytes: Size of all images.
        request_bytes: Size of the base64 images, text, and tools together.

    Raises:
        ContentPartError: If a limit is exceeded; its ``path`` is empty.
    """
    if count > MAX_IMAGES_PER_REQUEST:
        reason = f"at most {MAX_IMAGES_PER_REQUEST} images are accepted, got {count}"
    elif decoded_bytes > MAX_REQUEST_IMAGE_BYTES:
        reason = (
            f"the images hold {decoded_bytes} bytes; the limit is {MAX_REQUEST_IMAGE_BYTES} bytes"
        )
    elif request_bytes > MAX_IMAGE_REQUEST_BYTES:
        reason = (
            f"base64 images, text, and tools together need {request_bytes} bytes; a request "
            f"with images is limited to {MAX_IMAGE_REQUEST_BYTES} bytes"
        )
    else:
        return
    raise ContentPartError("", reason)


def check_undecoded_totals(messages: object) -> None:
    """Apply :func:`check_totals` to a decoded JSON ``messages`` array before any image is read.

    Sizes come from the length of the base64 text, so a request over the limit costs
    no decoding. Anything malformed is left for the checks of the single part.

    Args:
        messages: The request's ``messages``.

    Raises:
        ContentPartError: If a limit is exceeded.
    """
    count = decoded_bytes = 0
    for message in messages if isinstance(messages, list) else ():
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            count += 1
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else None
            if isinstance(url, str):
                data = len(url) - url.find(",", 0, 100) - 1
                decoded_bytes += max(0, data // 4 * 3 - 2)
    check_totals(count, decoded_bytes)


def parse_content_parts(content: Sequence[object], role: object) -> tuple[MessagePart, ...]:
    """Parse an OpenAI ``content`` array of ``text`` and ``image_url`` parts.

    Neighbouring text parts are joined with a line break, as ``/v1/responses`` does,
    so an array of only text parts becomes one string.

    Args:
        content: The message's ``content`` array.
        role: The message's ``role``; only ``user`` messages may carry images.

    Returns:
        Text runs and checked images in request order.

    Raises:
        ContentPartError: If a part is unsupported, malformed, or over a limit.
    """
    if not content:
        raise ContentPartError("content", "expected a string or at least one content part")
    image_count = sum(
        isinstance(part, dict) and part.get("type") == "image_url" for part in content
    )
    if image_count > MAX_IMAGES_PER_REQUEST:
        raise ContentPartError(
            "content", f"at most {MAX_IMAGES_PER_REQUEST} images are accepted, got {image_count}"
        )
    parts: list[MessagePart] = []
    texts: list[str] = []
    for index, part in enumerate(content):
        path = f"content[{index}]"
        part_type = part.get("type") if isinstance(part, dict) else None
        if isinstance(part, dict) and part_type == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise ContentPartError(f"{path}.text", "expected a string")
            texts.append(text)
        elif isinstance(part, dict) and part_type == "image_url":
            if role != "user":
                raise ContentPartError(path, "images are accepted only in user messages")
            if texts:
                parts.append("\n".join(texts))
                texts = []
            parts.append(_parse_image(part.get("image_url"), f"{path}.image_url"))
        else:
            shown = (
                f"'{part_type[:_MAX_PART_TYPE_CHARS]}'" if isinstance(part_type, str) else "none"
            )
            raise ContentPartError(
                f"{path}.type",
                f"unsupported content part type ({shown}); send 'text' or 'image_url' parts",
                code="unsupported_value",
            )
    if texts:
        parts.append("\n".join(texts))
    return tuple(parts)


def _parse_image(value: object, path: str) -> ImageInput:
    """Parse and check one ``image_url`` object."""
    url = value.get("url") if isinstance(value, dict) else None
    if not isinstance(value, dict) or not isinstance(url, str):
        raise ContentPartError(path, "expected an object with a string 'url'")
    detail = value.get("detail")
    if detail is not None and detail not in get_args(ImageDetail):
        raise ContentPartError(
            f"{path}.detail", f"expected one of {', '.join(get_args(ImageDetail))}"
        )
    path = f"{path}.url"
    if url[:8].lower().startswith(("http://", "https://")):
        raise ContentPartError(
            path,
            "remote image URLs are not supported (nexus never downloads them); send the image "
            "as a base64 data URL",
            code="unsupported_value",
        )
    prefix = _DATA_URL.match(url)
    if prefix is None:
        raise ContentPartError(path, "expected a base64 data URL (data:image/png;base64,...)")
    mime_type = prefix[1].lower()
    mime_type = _MIME_ALIASES.get(mime_type, mime_type)
    if mime_type not in IMAGE_MIME_TYPES:
        raise ContentPartError(
            path,
            f"unsupported media type '{mime_type}'; send one of {', '.join(IMAGE_MIME_TYPES)}",
            code="unsupported_value",
        )
    data = url[prefix.end() :]
    if len(data) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
        raise ContentPartError(path, f"the image is larger than {MAX_IMAGE_BYTES} bytes")
    try:
        raw = binascii.a2b_base64(data, strict_mode=True)
    except ValueError:
        raise ContentPartError(
            path, "the image is not valid base64 (standard alphabet, padded, no line breaks)"
        ) from None
    if len(raw) > MAX_IMAGE_BYTES:
        raise ContentPartError(path, f"the image is larger than {MAX_IMAGE_BYTES} bytes")
    width, height = _dimensions(raw, mime_type, path)
    return ImageInput(
        mime_type=mime_type,
        data=data,
        detail=detail,
        size_bytes=len(raw),
        width=width,
        height=height,
        sha256=sha256(raw).hexdigest(),
    )


def _dimensions(raw: bytes, mime_type: str, path: str) -> tuple[int, int]:
    """Return the width and height in the image header, checking type, frames, and limits."""
    actual = _sniff(raw)
    if actual != mime_type:
        found = f"is {actual}" if actual else "is not a PNG, JPEG, WebP, or GIF file"
        raise ContentPartError(path, f"declared as {mime_type}, but the data {found}")
    reader = {
        "image/png": _png_size,
        "image/jpeg": _jpeg_size,
        "image/webp": _webp_size,
        "image/gif": _gif_size,
    }[mime_type]
    size = reader(raw)
    if size is None or min(size) < 1:
        raise ContentPartError(path, f"the {mime_type} header is damaged or incomplete")
    width, height = size
    if _is_animated(raw, mime_type):
        raise ContentPartError(path, "animated images are not supported; send a single frame")
    if max(size) > MAX_IMAGE_SIDE_PX or _patches(width, height, 32) > MAX_IMAGE_PATCHES:
        raise ContentPartError(
            path,
            f"the image is {width} x {height} pixels; the limits are {MAX_IMAGE_SIDE_PX} pixels "
            f"per side and {MAX_IMAGE_PATCHES} patches of 32 x 32 pixels",
        )
    return width, height


def _patches(width: int, height: int, side: int) -> int:
    """Return how many ``side`` x ``side`` squares cover the image."""
    return -(-width // side) * -(-height // side)


def _sniff(raw: bytes) -> str | None:
    """Return the MIME type the file signature says, if it is a supported one."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _is_animated(raw: bytes, mime_type: str) -> bool:
    """Return whether a WebP or GIF holds several frames.

    OpenAI refuses animations, Anthropic reads the first frame, and Kimi bills them
    as video, so the outcome would depend on the routed provider.
    """
    if mime_type == "image/webp":
        return raw[12:16] == b"VP8X" and bool(raw[20] & 0x02)
    return mime_type == "image/gif" and len(_gif_frames(raw) or ()) > 1


def _png_size(raw: bytes) -> tuple[int, int] | None:
    if len(raw) < 33 or raw[12:16] != b"IHDR":
        return None
    return int.from_bytes(raw[16:20]), int.from_bytes(raw[20:24])


def _gif_size(raw: bytes) -> tuple[int, int] | None:
    frames = _gif_frames(raw)
    if not frames:
        return None
    # Decoders enlarge a canvas that is smaller than its frame.
    width, height = int.from_bytes(raw[6:8], "little"), int.from_bytes(raw[8:10], "little")
    return max(width, frames[0][0]), max(height, frames[0][1])


def _gif_frames(raw: bytes) -> list[tuple[int, int]] | None:
    """Return the right and bottom edge of the first two frames, or ``None`` if damaged.

    Walks the block structure, because the extensions that time an animation are
    optional. Data blocks hold up to 255 bytes; a file made of far smaller ones is
    treated as damaged, which bounds the work.
    """

    def color_table(flags: int) -> int:
        return 3 << (flags & 0x07) + 1 if flags & 0x80 else 0

    frames: list[tuple[int, int]] = []
    blocks_left = len(raw) // 64 + 1024
    try:
        position = 13 + color_table(raw[10])
        while blocks_left > 0 and len(frames) < 2:
            blocks_left -= 1
            if position == len(raw) or raw[position] == 0x3B:
                return frames
            introducer = raw[position]
            if introducer == 0x2C:
                left, top, width, height = (
                    int.from_bytes(raw[start : start + 2], "little")
                    for start in range(position + 1, position + 9, 2)
                )
                position += 11 + color_table(raw[position + 9])
                frames.append((left + width, top + height))
            elif introducer == 0x21:
                position += 2
            elif introducer == 0x00:  # A stray terminator, which decoders skip.
                position += 1
                continue
            else:
                return None
            while blocks_left > 0 and (size := raw[position]):
                blocks_left -= 1
                position += 1 + size
            position += 1
    except IndexError:
        return None
    return frames if blocks_left > 0 else None


def _webp_size(raw: bytes) -> tuple[int, int] | None:
    chunk = raw[12:16]
    if chunk == b"VP8L" and len(raw) >= 25 and raw[20] == 0x2F:
        bits = int.from_bytes(raw[21:25], "little")
        return 1 + (bits & 0x3FFF), 1 + (bits >> 14 & 0x3FFF)
    if len(raw) < 30:
        return None
    if chunk == b"VP8X":
        return 1 + int.from_bytes(raw[24:27], "little"), 1 + int.from_bytes(raw[27:30], "little")
    if chunk == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
        width, height = (int.from_bytes(raw[start : start + 2], "little") for start in (26, 28))
        return width & 0x3FFF, height & 0x3FFF
    return None


def _jpeg_size(raw: bytes) -> tuple[int, int] | None:
    position = 2
    for _ in range(_MAX_JPEG_SEGMENTS):
        if position + 9 > len(raw) or raw[position] != 0xFF:
            return None
        marker = raw[position + 1]
        if marker == 0xFF:  # A fill byte before the marker.
            position += 1
        elif marker in _JPEG_STANDALONE:
            position += 2
        elif marker in _JPEG_FRAMES:
            height, width = raw[position + 5 : position + 7], raw[position + 7 : position + 9]
            return int.from_bytes(width), int.from_bytes(height)
        else:
            position += 2 + max(2, int.from_bytes(raw[position + 2 : position + 4]))
    return None
