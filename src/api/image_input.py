"""Image parts on ``POST /v1/chat/completions``: OpenAI-style request errors.

Every error is a 400 (``{"error": {...}}``) that names the field and the limit,
never image data.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from api.errors import GatewayError
from router.images import (
    MAX_IMAGE_REQUEST_BYTES,
    MAX_IMAGES_PER_REQUEST,
    MAX_REQUEST_IMAGE_BYTES,
)
from router.response_format import ResponseFormat
from router.schemas import CONTENT_PART_ERROR, ChatMessage, RouterRequest, ToolConfig

_MEDIA_PART_TYPES = frozenset({"image_url", "image", "input_image", "input_audio", "file"})
_REDACTED = "[media omitted]"
_MESSAGE_OVERHEAD_BYTES = 64


def content_part_error(errors: Sequence[Any]) -> GatewayError | None:
    """Return a 400 for the first invalid content part among request-validation errors.

    Args:
        errors: ``RequestValidationError.errors()`` entries.

    Returns:
        The error to return, or ``None`` when every content part is valid.
    """
    for entry in errors:
        if entry.get("type") != CONTENT_PART_ERROR:
            continue
        index = next((part for part in entry.get("loc", ()) if isinstance(part, int)), 0)
        context = entry["ctx"]
        param = f"messages[{index}].{context['path']}"
        return GatewayError(
            400,
            f"Invalid value for '{param}': {context['reason']}.",
            code=context["code"],
            param=param,
        )
    return None


def image_limit_error(
    messages: Sequence[ChatMessage],
    tool_config: ToolConfig | None,
    response_format: ResponseFormat | None,
) -> GatewayError | None:
    """Return a 400 when a request with images is larger than some provider accepts.

    Args:
        messages: Conversation sent to the model (a rendered prompt template included).
        tool_config: Tools of the request.
        response_format: JSON output the request asks for.

    Returns:
        The error to return, or ``None`` when the request has no images or fits.
    """
    images = [image for message in messages for image in message.images]
    if not images:
        return None
    total_bytes = sum(image.size_bytes for image in images)
    text = RouterRequest(
        request_id="",
        messages=list(messages),
        tool_config=tool_config,
        response_format=response_format,
    ).token_estimate_text
    request_bytes = (
        sum(len(image.data) for image in images)
        + len(json.dumps(text, ensure_ascii=False).encode())
        + _MESSAGE_OVERHEAD_BYTES * len(messages)
    )
    if len(images) > MAX_IMAGES_PER_REQUEST:
        reason = f"at most {MAX_IMAGES_PER_REQUEST} images are accepted, got {len(images)}"
    elif total_bytes > MAX_REQUEST_IMAGE_BYTES:
        reason = f"the images hold {total_bytes} bytes; the limit is {MAX_REQUEST_IMAGE_BYTES}"
    elif request_bytes > MAX_IMAGE_REQUEST_BYTES:
        reason = (
            f"base64 images, text, and tools together need {request_bytes} bytes; a request "
            f"with images is limited to {MAX_IMAGE_REQUEST_BYTES} bytes"
        )
    else:
        return None
    return GatewayError(
        400, f"Invalid 'messages': {reason}.", code="invalid_value", param="messages"
    )


def without_media(errors: Sequence[Any]) -> list[Any]:
    """Return validation errors whose echoed ``input`` no longer holds media data.

    FastAPI's 422 repeats the invalid value, which is the whole body for some errors.

    Args:
        errors: ``RequestValidationError.errors()`` entries.

    Returns:
        The entries, unchanged when the input has no media part or data URL.
    """
    return [
        {**entry, "input": _redact(entry["input"])} if "input" in entry else entry
        for entry in errors
    ]


def _redact(value: object) -> object:
    """Replace media parts and ``data:`` URLs in a decoded JSON value."""
    if isinstance(value, str):
        return _REDACTED if value[:5].lower() == "data:" else value
    if isinstance(value, Mapping):
        part_type = value.get("type")
        if isinstance(part_type, str) and part_type in _MEDIA_PART_TYPES:
            return {"type": part_type, "omitted": _REDACTED}
        return {key: _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value
