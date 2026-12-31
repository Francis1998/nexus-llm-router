"""Anthropic provider adapter."""

import json
from collections.abc import AsyncIterator
from datetime import datetime

import httpx

from adapters.base import BaseProviderAdapter, ProviderError
from adapters.http_utils import JsonObject, json_object, token_count, unreported
from adapters.tool_calls import (
    arguments_object,
    history_tool_names,
    provider_safe_id,
    sent_parts,
    tool_finish_reason,
)
from router.config import list_cached_rate, list_rates
from router.images import IMAGE_MIME_TYPES, MessagePart
from router.model_ids import HAIKU_5_5_LONG_PROMPT_THRESHOLD_TOKENS
from router.prompt_cache import PromptCacheRates, PromptCacheUsage, write_split
from router.response_format import ResponseFormat
from router.schemas import (
    ChatMessage,
    LongPromptPricing,
    NamedToolChoice,
    ProviderResponse,
    ToolCall,
    ToolCallFunction,
    ToolConfig,
)

# Context windows from Anthropic's models overview, checked 2026-12-31.
_DEFAULT_CONTEXT_WINDOW = 1_000_000
_CONTEXT_WINDOWS = {"claude-haiku-4-5": 200_000}


def _extract_anthropic_text(content_blocks: object) -> str:
    """Concatenate text from all text blocks in an Anthropic response.

    The Messages API returns ``content`` as an ordered list of typed blocks. A
    response may contain several ``text`` blocks, and a non-text block (for
    example a ``thinking`` block when extended thinking is enabled, or a
    ``tool_use`` block) can precede the answer. Reading only ``content[0].text``
    therefore returned an empty string whenever the first block was not text and
    truncated multi-block answers to their first segment. All ``text`` blocks
    are joined in order to faithfully reconstruct the completion.

    Args:
        content_blocks: The ``content`` field of an Anthropic response body.

    Returns:
        The concatenated text of every text block, or an empty string.
    """
    if not isinstance(content_blocks, list):
        return ""
    segments: list[str] = []
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") not in (None, "text"):
            continue
        text_value = block.get("text")
        if isinstance(text_value, str):
            segments.append(text_value)
    return "".join(segments)


def _extract_anthropic_tool_calls(content_blocks: object) -> list[ToolCall]:
    """Return the ``tool_use`` blocks of an Anthropic response as OpenAI tool calls."""
    calls: list[ToolCall] = []
    for block in content_blocks if isinstance(content_blocks, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        call_id, name = block.get("id"), block.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str):
            continue
        arguments = json.dumps(block.get("input") or {})
        calls.append(
            ToolCall(id=call_id, function=ToolCallFunction(name=name, arguments=arguments))
        )
    return calls


def _build_anthropic_payload(
    model: str,
    messages: list[ChatMessage],
    max_tokens: int,
    tool_config: ToolConfig | None = None,
    response_format: ResponseFormat | None = None,
) -> dict[str, object]:
    """Build Anthropic Messages API payload with system text extracted.

    The Anthropic Messages API accepts only ``user`` and ``assistant`` turn
    roles; tool results are carried on a ``user`` turn. An incoming ``tool``
    message was previously forwarded verbatim, producing a ``{"role": "tool"}``
    entry that Anthropic rejects with a 400 and fails the whole request. Tool
    turns are therefore mapped to the ``user`` role here: a ``tool`` message
    answering an assistant tool call becomes a ``tool_result`` block (consecutive
    results share one ``user`` turn), and the assistant's ``tool_calls`` become
    ``tool_use`` blocks.
    """
    system_parts = [message.content for message in messages if message.role == "system"]
    conversation_messages: list[JsonObject] = []
    previous_was_tool_result = False
    for message in messages:
        if message.role == "system":
            continue
        if message.role == "tool" and message.tool_call_id is not None:
            block: JsonObject = {
                "type": "tool_result",
                "tool_use_id": provider_safe_id(message.tool_call_id),
            }
            if message.content:
                block["content"] = message.content
            last = conversation_messages[-1] if conversation_messages else None
            if previous_was_tool_result and last is not None and isinstance(last["content"], list):
                last["content"].append(block)
            else:
                conversation_messages.append({"role": "user", "content": [block]})
            previous_was_tool_result = True
            continue
        previous_was_tool_result = False
        if message.role == "assistant" and message.tool_calls:
            blocks: list[JsonObject] = (
                [{"type": "text", "text": message.content}] if message.content else []
            )
            blocks.extend(
                {
                    "type": "tool_use",
                    "id": provider_safe_id(call.id),
                    "name": call.function.name,
                    "input": arguments_object(call.function.arguments),
                }
                for call in message.tool_calls
            )
            conversation_messages.append({"role": "assistant", "content": blocks})
            continue
        conversation_messages.append(
            {
                "role": "user" if message.role == "tool" else message.role,
                "content": (
                    [_anthropic_block(part) for part in sent_parts(message)]
                    if message.parts
                    else message.content
                ),
            }
        )
    payload: dict[str, object] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": conversation_messages,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    payload.update(_anthropic_tool_fields(tool_config, messages))
    if response_format is not None:
        payload["output_config"] = {"format": _anthropic_format(response_format)}
    return payload


def _anthropic_block(part: MessagePart) -> JsonObject:
    """Return the ``text`` or ``image`` block for a message part. Claude has no ``detail``."""
    if isinstance(part, str):
        return {"type": "text", "text": part}
    source = {"type": "base64", "media_type": part.mime_type, "data": part.data}
    return {"type": "image", "source": source}


def _anthropic_format(response_format: ResponseFormat) -> JsonObject:
    """Return Anthropic's ``output_config.format``, which takes only a schema."""
    if response_format.json_schema is None:
        raise ProviderError(
            f"anthropic has no equivalent of response_format type '{response_format.type}'",
            status_code=400,
        )
    return {"type": "json_schema", "schema": response_format.json_schema.described_schema()}


def _anthropic_tool_fields(
    tool_config: ToolConfig | None, messages: list[ChatMessage]
) -> JsonObject:
    """Return Anthropic ``tools`` and ``tool_choice`` for a request.

    Anthropic rejects ``tool_use`` / ``tool_result`` blocks unless ``tools`` are
    defined. A conversation that replays tool calls without offering tools gets
    minimal definitions of the called functions and ``tool_choice: none``, the
    Anthropic equivalent of offering no tools.
    """
    if tool_config is None:
        names = history_tool_names(messages)
        if not names:
            return {}
        return {
            "tools": [
                {"name": name, "input_schema": {"type": "object", "properties": {}}}
                for name in names
            ],
            "tool_choice": {"type": "none"},
        }
    tools: list[JsonObject] = []
    for tool in tool_config.tools:
        definition: JsonObject = {
            "name": tool.function.name,
            "input_schema": tool.function.parameters_schema(),
        }
        if tool.function.description:
            definition["description"] = tool.function.description
        tools.append(definition)
    fields: JsonObject = {"tools": tools}
    choice = tool_config.tool_choice
    tool_choice: JsonObject | None
    if isinstance(choice, NamedToolChoice):
        tool_choice = {"type": "tool", "name": choice.function.name}
    elif choice is None:
        tool_choice = None
    else:
        tool_choice = {"type": {"auto": "auto", "required": "any", "none": "none"}[choice]}
    if tool_config.parallel_tool_calls is False and (tool_choice or {}).get("type") != "none":
        tool_choice = {**(tool_choice or {"type": "auto"}), "disable_parallel_tool_use": True}
    if tool_choice is not None:
        fields["tool_choice"] = tool_choice
    return fields


def _input_usage(model: str, body: JsonObject) -> tuple[int, PromptCacheUsage, bool]:
    """Read Claude's prompt tokens, which it reports as three separate counts.

    ``input_tokens`` leaves out the tokens read from and written to the prompt
    cache; every other provider's count includes them. ``cache_creation`` splits
    the writes by lifetime. Null cache counts mean that no cache was used.

    Returns:
        ``(all input tokens, cache usage, whether the input is fully reported)``.
        It is not when a count is unusable or they exceed the context window.
    """
    window = _CONTEXT_WINDOWS.get(model, _DEFAULT_CONTEXT_WINDOW)
    uncached = token_count(body, ["usage", "input_tokens"])
    if uncached is not None and uncached > window:
        uncached = None
    cached, cached_ok = _cache_count(body, "cache_read_input_tokens", window)
    created, created_ok = _cache_count(body, "cache_creation_input_tokens", window)
    split = ["usage", "cache_creation"]
    written, long_lived = write_split(
        created,
        token_count(body, [*split, "ephemeral_5m_input_tokens"]) or 0,
        token_count(body, [*split, "ephemeral_1h_input_tokens"]) or 0,
    )
    input_tokens = (uncached or 0) + (cached or 0) + written
    if input_tokens > window:
        return (uncached or 0), PromptCacheUsage(), False
    usage = PromptCacheUsage(
        cached_tokens=cached or 0, write_tokens=written, long_write_tokens=long_lived
    )
    return input_tokens, usage, uncached is not None and cached_ok and created_ok


def _cache_count(body: JsonObject, field: str, window: int) -> tuple[int | None, bool]:
    """Return a cache count and whether it is usable; null and missing are, as ``None``."""
    usage = body.get("usage")
    if not isinstance(usage, dict) or usage.get(field) is None:
        return None, True
    count = token_count(body, ["usage", field])
    return (count, True) if count is not None and count <= window else (0, False)


class AnthropicAdapter(BaseProviderAdapter):
    """Adapter for Anthropic Claude messages."""

    provider_name = "anthropic"

    def __init__(self, api_key: str | None, timeout_seconds: float) -> None:
        """Initialize the Anthropic adapter.

        Args:
            api_key: Anthropic API key.
            timeout_seconds: Provider request timeout.
        """
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        # USD per 1K tokens (input, output); Opus and Sonnet 5.6 checked 2026-12-22.
        # Fable 5.2 supersedes Fable 5.1, which stays priced for existing callers.
        # Haiku 4.5 corrected 2026-12-31.
        self._costs: dict[str, tuple[float, float]] = {
            "claude-fable-5-2": (0.008, 0.040),
            "claude-fable-5-1": (0.010, 0.050),
            "claude-opus-5-6": (0.004, 0.020),
            "claude-sonnet-5-6": (0.002, 0.010),
            "claude-opus-5-5": (0.004, 0.020),
            "claude-sonnet-5-5": (0.002, 0.010),
            "claude-haiku-5-5": (0.0001, 0.0005),
            "claude-sonnet-4-6": (0.003, 0.015),
            "claude-haiku-4-5": (0.001, 0.005),
        }
        # Haiku 5.5 bills the whole request at $0.50 / $2.50 per 1M above 100K prompt tokens.
        self._long_prompt_pricing: dict[str, LongPromptPricing] = {
            "claude-haiku-5-5": LongPromptPricing(
                threshold_tokens=HAIKU_5_5_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=0.0005,
                output_cost_per_1k=0.0025,
            ),
        }
        # USD per 1K tokens for prompt-cache (reads, 5-minute writes, 1-hour writes),
        # read from Anthropic's prompt caching page on 2026-12-31.
        self._cache_costs: dict[str, tuple[float, float, float]] = {
            "claude-fable-5-2": (0.0002, 0.010, 0.016),
            "claude-fable-5-1": (0.00025, 0.0125, 0.020),
            "claude-opus-5-6": (0.0002, 0.005, 0.008),
            "claude-sonnet-5-6": (0.0001, 0.0025, 0.004),
            "claude-opus-5-5": (0.0002, 0.005, 0.008),
            "claude-sonnet-5-5": (0.0001, 0.0025, 0.004),
            "claude-haiku-5-5": (0.00001, 0.000125, 0.0002),
            "claude-sonnet-4-6": (0.0003, 0.00375, 0.006),
            "claude-haiku-4-5": (0.0001, 0.00125, 0.002),
        }
        # Cached tokens count toward the 100K threshold like any other prompt token.
        self._long_prompt_cache_costs: dict[str, tuple[float, float, float]] = {
            "claude-haiku-5-5": (0.00005, 0.000625, 0.001),
        }

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a normalized Anthropic completion."""
        if not self._api_key:
            raise ProviderError("ANTHROPIC_API_KEY is not configured")
        payload = _build_anthropic_payload(
            model, messages, max_tokens, tool_config, response_format
        )
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
        }
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                json=payload,
                headers=headers,
            )
        if response.status_code >= 400:
            raise ProviderError(
                f"anthropic request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        body = json_object(response)
        content = _extract_anthropic_text(body.get("content", []))
        refusal: str | None = None
        if response_format is not None and body.get("stop_reason") == "refusal":
            # The text explains the refusal instead of following the schema.
            refusal = content or "Claude refused the request without giving a reason."
            content = ""
        tool_calls = _extract_anthropic_tool_calls(body.get("content", []))
        input_tokens, prompt_cache, input_reported = _input_usage(model, body)
        output_tokens = token_count(body, ["usage", "output_tokens"])
        completion = ProviderResponse(
            content=content,
            refusal=refusal,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens or 0,
            cost_usd=0.0,
            finish_reason=tool_finish_reason(body.get("stop_reason"), {"max_tokens"}, tool_calls),
            tool_calls=tool_calls,
            prompt_cache=prompt_cache,
            unreported_usage=unreported(input_tokens if input_reported else None, output_tokens),
        )
        return self.bill(model, completion)

    async def stream(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> AsyncIterator[str | ProviderResponse]:
        """Yield the finished Anthropic response, so it is billed first, then its text."""
        response = await self._complete_once(
            model, messages, max_tokens, tool_config, response_format
        )
        yield response
        yield response.content

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether Claude offers the format: JSON schemas, but no free-form JSON mode."""
        del model
        return format_type == "json_schema"

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether Claude reads the image type: all four, on every current model."""
        del model
        return mime_type in IMAGE_MIME_TYPES

    def has_price(self, model: str) -> bool:
        """Return whether the Anthropic price table lists ``model``."""
        return model in self._costs

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate Anthropic completion cost, including Haiku 5.5 long-prompt pricing."""
        input_cost, output_cost = self._rates(model, input_tokens, at)
        return (input_tokens / 1000.0) * input_cost + (output_tokens / 1000.0) * output_cost

    def prompt_cache_rates(
        self, model: str, input_tokens: int, *, at: datetime | None = None
    ) -> PromptCacheRates | None:
        """Return Anthropic's prompt-cache rates, including Haiku 5.5's long-prompt tier."""
        costs = self._cache_costs.get(model)
        tier = self._long_prompt_pricing.get(model)
        if tier is not None and input_tokens > tier.threshold_tokens:
            costs = self._long_prompt_cache_costs.get(model)
        if costs is None:
            return None
        cached, write, long_write = costs
        return PromptCacheRates(
            input=self._rates(model, input_tokens, at)[0],
            cached=list_cached_rate(model, cached, at),
            write=write,
            long_write=long_write,
        )

    def _rates(self, model: str, input_tokens: int, at: datetime | None) -> tuple[float, float]:
        """Return the per-1K (input, output) rates for a prompt of ``input_tokens``."""
        input_cost, output_cost = list_rates(model, self._costs.get(model, (0.0, 0.0)), at)
        long_prompt_pricing = self._long_prompt_pricing.get(model)
        if long_prompt_pricing is not None:
            return long_prompt_pricing.rates_for(input_tokens, (input_cost, output_cost))
        return input_cost, output_cost

    async def health_check(self) -> bool:
        """Return whether Anthropic credentials are configured."""
        return bool(self._api_key)
