"""Helpers for parsing provider HTTP responses."""

from collections.abc import Collection
from typing import cast

import httpx

from router.prompt_cache import MAX_TOKEN_COUNT, PromptCacheUsage, write_split
from router.schemas import FinishReason, UsageSide

JsonObject = dict[str, object]
# More digits than any real count, and far fewer than ``int`` refuses to parse.
_MAX_COUNT_DIGITS = 18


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
    # is a valid count and must not be dropped to the default. ``isdigit`` alone
    # also accepts characters such as "²", which ``int`` refuses.
    if isinstance(value, str):
        digits = value.strip()
        if digits.isascii() and digits.isdigit() and len(digits) <= _MAX_COUNT_DIGITS:
            return int(digits)
    return default


def token_count(payload: JsonObject, path: list[str]) -> int | None:
    """Read a reported token count; ``None`` when it is missing or cannot be a count.

    Unlike :func:`nested_int`, this tells a missing count from a reported zero.

    Args:
        payload: Source JSON object.
        path: Nested object path.

    Returns:
        The count; ``None`` for null, boolean, fractional, negative, and implausibly
        large values. It never raises, whatever the provider sent.
    """
    value = nested_int(payload, path, default=-1)
    return value if 0 <= value <= MAX_TOKEN_COUNT else None


def reported_usage(
    body: JsonObject, input_field: str, output_field: str
) -> tuple[int, int, frozenset[UsageSide]]:
    """Read input and output tokens from an OpenAI-shaped ``usage`` object.

    A missing side is worked out from ``total_tokens`` when the other side is known.
    A total that leaves nothing for that side is not used: it left the side out.

    Args:
        body: Provider response body.
        input_field: Name of the input count.
        output_field: Name of the output count.

    Returns:
        ``(input tokens, output tokens, sides not reported)``; a side that was not
        reported is 0 and the router estimates it.
    """
    input_tokens = token_count(body, ["usage", input_field])
    output_tokens = token_count(body, ["usage", output_field])
    total = token_count(body, ["usage", "total_tokens"])
    if total is not None:
        if input_tokens is None and output_tokens is not None and total > output_tokens:
            input_tokens = total - output_tokens
        elif output_tokens is None and input_tokens is not None and total > input_tokens:
            output_tokens = total - input_tokens
    return input_tokens or 0, output_tokens or 0, unreported(input_tokens, output_tokens)


def unreported(input_tokens: int | None, output_tokens: int | None) -> frozenset[UsageSide]:
    """Return which sides of the usage are ``None``."""
    sides: tuple[tuple[UsageSide, int | None], ...] = (
        ("input", input_tokens),
        ("output", output_tokens),
    )
    return frozenset(side for side, tokens in sides if tokens is None)


def openai_prompt_cache(body: JsonObject, details: str) -> PromptCacheUsage:
    """Read prompt-cache usage from an OpenAI-shaped ``usage`` object (OpenAI, Kimi).

    Args:
        body: Provider response body.
        details: ``prompt_tokens_details`` (Chat Completions) or
            ``input_tokens_details`` (Responses API).
    """
    path = ["usage", details]
    split = [*path, "cache_write_tokens_details"]
    written, long_lived = write_split(
        token_count(body, [*path, "cache_write_tokens"]),
        token_count(body, [*split, "ttl_30m_tokens"]) or 0,
        token_count(body, [*split, "ttl_12h_tokens"]) or 0,
    )
    return PromptCacheUsage(
        cached_tokens=token_count(body, [*path, "cached_tokens"]) or 0,
        write_tokens=written,
        long_write_tokens=long_lived,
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
