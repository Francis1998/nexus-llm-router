"""Small image files for the image-input tests, written by Pillow."""

from __future__ import annotations

import base64
import io
from typing import Any

from PIL import Image

_FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
    "image/gif": "GIF",
}


def image_bytes(
    mime_type: str = "image/png",
    size: tuple[int, int] = (64, 48),
    color: str = "red",
    frames: int = 1,
) -> bytes:
    """Return an encoded image; more than one frame makes an animation."""
    colors = [color, "blue", "green"][:frames]
    pictures = [Image.new("RGB", size, shade) for shade in colors]
    buffer = io.BytesIO()
    options: dict[str, Any] = (
        {"save_all": True, "append_images": pictures[1:], "duration": 100} if frames > 1 else {}
    )
    pictures[0].save(buffer, _FORMATS[mime_type], **options)
    return buffer.getvalue()


def encoded(raw: bytes) -> str:
    """Return ``raw`` as base64 text."""
    return base64.b64encode(raw).decode()


def image_part(
    raw: bytes | None = None, mime_type: str = "image/png", detail: str | None = None
) -> dict[str, Any]:
    """Return an OpenAI ``image_url`` part."""
    data = encoded(image_bytes(mime_type) if raw is None else raw)
    image = {"url": f"data:{mime_type};base64,{data}"}
    return {"type": "image_url", "image_url": image | ({"detail": detail} if detail else {})}


def text_part(text: str) -> dict[str, str]:
    """Return an OpenAI ``text`` part."""
    return {"type": "text", "text": text}
