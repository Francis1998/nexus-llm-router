"""``response_format`` on ``POST /v1/chat/completions``: OpenAI-style request errors.

Every error is a 400 (``{"error": {...}}``). Messages name fields, never schema
contents.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from api.errors import GatewayError
from router.response_format import ResponseFormat
from router.schemas import ChatMessage

_PARAM = "response_format"
_MAX_PATH_CHARS = 120


def response_format_validation_error(errors: Sequence[Any]) -> GatewayError | None:
    """Return a 400 for the first request-validation error inside ``response_format``.

    Args:
        errors: ``RequestValidationError.errors()`` entries.

    Returns:
        The error to return, or ``None`` when no error concerns the field.
    """
    for entry in errors:
        if not isinstance(entry, Mapping):
            continue
        location = [str(part) for part in entry.get("loc", ()) if part != "body"]
        if not location or location[0] != _PARAM:
            continue
        path = ".".join(location)[:_MAX_PATH_CHARS]
        if entry.get("type") == "model_type":
            detail = "expected an object"
        else:
            detail = str(entry.get("msg", "invalid value")).removeprefix("Value error, ")
        return GatewayError(
            400, f"Invalid value for '{path}': {detail}.", code="invalid_value", param=_PARAM
        )
    return None


def json_mode_error(
    response_format: ResponseFormat | None, messages: Sequence[ChatMessage]
) -> GatewayError | None:
    """Return a 400 for ``json_object`` when no message mentions JSON.

    OpenAI refuses such a request, and Moonshot asks for the same instruction;
    checking here keeps the outcome independent of the routed provider.

    Args:
        response_format: Requested format, if any.
        messages: Conversation sent to the model (a rendered prompt template included).

    Returns:
        The error to return, or ``None`` when the request is valid.
    """
    if response_format is None or response_format.type != "json_object":
        return None
    if any("json" in message.content.lower() for message in messages):
        return None
    return GatewayError(
        400,
        "Invalid 'messages': with response_format type 'json_object' a message must tell the "
        "model to answer in JSON (the word 'json' has to appear).",
        code="invalid_value",
        param="messages",
    )
