"""Helpers for parsing provider HTTP responses."""

from collections.abc import Collection
from typing import cast

import httpx

from router.prompt_cache import MAX_TOKEN_COUNT, PromptCacheUsage
from router.schemas import FinishReason

JsonObject = dict[str, object]


class UnreadableResponseError(ValueError):
    """A provider answered with a success status, but the body is not a JSON object.

    The message never quotes the body, unlike the decoding errors it replaces.
    """


def json_object(response: httpx.Response) -> JsonObject:
    """Parse a JSON response body as an object.

    Args:
        response: HTTP response.

    Returns:
        Parsed JSON object.

    Raises:
        UnreadableResponseError: If the body is not a JSON object.
    """
    try:
        payload = cast(object, response.json())
    except (ValueError, RecursionError) as error:
        raise UnreadableResponseError("provider returned a body that is not valid JSON") from error
    if not isinstance(payload, dict):
        raise UnreadableResponseError("provider returned non-object JSON payload")
    return cast(JsonObject, payload)


def nested_str(payload: JsonObject, path: list[str], default: str = "") -> str:
    """Read a nested string field.

    Args:
        payload: Source JSON object.
        path: Nested object path.
        default: Value returned when the path is missing.

    Returns:
        String field value.
    """
    value: object = payload
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key, default)
    return value if isinstance(value, str) else default


def message_text(message: object) -> str:
    """Extract assistant text from an OpenAI-compatible message object.

    The base Chat Completions contract returns ``content`` as a string, but
    several OpenAI-compatible gateways (LiteLLM, vLLM, OpenRouter) return it as a
    list of ``{"type": "text", "text": ...}`` parts. Both shapes are supported.

    When the model declines a request, OpenAI sets ``content`` to ``null`` and
    carries the explanation in a sibling ``refusal`` string instead. Ignoring it
    would surface an empty completion and silently drop the model's stated reason
    for refusing, so the ``refusal`` text is returned when no content is present.

    Args:
        message: The ``choices[i].message`` object.

    Returns:
        Concatenated assistant text (or the refusal text when content is
        absent), or an empty string when neither is present.
    """
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str) and content:
        return content
    if isinstance(content, list):
        segments: list[str] = []
        for part in content:
            if isinstance(part, str) and part:
                segments.append(part)
            elif isinstance(part, dict):
                text_value = part.get("text")
                if isinstance(text_value, str) and text_value:
                    segments.append(text_value)
        if segments:
            return "".join(segments)
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal:
        return refusal
    return content if isinstance(content, str) else ""


def refusal_text(message: object) -> str | None:
    """Return the ``refusal`` of an OpenAI-compatible message, or ``None`` when it answered.

    Args:
        message: The ``choices[i].message`` object.

    Returns:
        The model's reason for declining, kept apart from ``content`` so a client
        that asked for JSON does not try to parse it.
    """
    refusal = message.get("refusal") if isinstance(message, dict) else None
    return refusal if isinstance(refusal, str) and refusal else None


def nested_int(payload: JsonObject, path: list[str], default: int = 0) -> int:
    """Read a nested integer field.

    Args:
        payload: Source JSON object.
        path: Nested object path.
        default: Value returned when the path is missing.

    Returns:
        Integer field value.
    """
    value: object = payload
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key, default)
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    # Some OpenAI-compatible gateways serialize usage counts as strings
    # (for example ``"12"``); a whitespace-trimmed non-negative integer string
    # is a valid count and must not be dropped to the default.
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


def cache_token_count(payload: JsonObject, path: list[str]) -> int:
    """Read a prompt-cache token count, or 0 when it is missing or cannot be a count.

    Args:
        payload: Source JSON object.
        path: Nested object path.

    Returns:
        The count; 0 for null, boolean, fractional, negative, and absurdly large values.
    """
    value = nested_int(payload, path)
    return value if 0 < value <= MAX_TOKEN_COUNT else 0


def openai_prompt_cache(body: JsonObject, details: str) -> PromptCacheUsage:
    """Read prompt-cache usage from an OpenAI-shaped ``usage`` object (OpenAI, Kimi).

    Args:
        body: Provider response body.
        details: ``prompt_tokens_details`` (Chat Completions) or
            ``input_tokens_details`` (Responses API).
    """
    path = ["usage", details]
    return PromptCacheUsage(
        cached_tokens=cache_token_count(body, [*path, "cached_tokens"]),
        write_tokens=cache_token_count(body, [*path, "cache_write_tokens"]),
        long_write_tokens=cache_token_count(
            body, [*path, "cache_write_tokens_details", "ttl_12h_tokens"]
        ),
    )


def finish_reason(stop_reason: object, length_values: Collection[str]) -> FinishReason:
    """Normalize a provider stop reason to ``length`` or ``stop``.

    Args:
        stop_reason: Raw provider value (OpenAI/Kimi ``finish_reason``, Anthropic
            ``stop_reason``, Gemini ``finishReason``).
        length_values: Provider values meaning the output-token cap was hit.

    Returns:
        ``length`` when generation stopped at the token cap, otherwise ``stop``.
    """
    if isinstance(stop_reason, str) and stop_reason in length_values:
        return "length"
    return "stop"
