"""OpenAI provider adapter.

Requests without tools use Chat Completions. Requests that offer tools or replay
tool calls use the Responses API, which every GPT-6.x model supports and
GPT-6.2 / GPT-6.3 require for tool calling. Images go to either one, as
``image_url`` or ``input_image`` parts.
"""

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime

import httpx

from adapters.base import BaseProviderAdapter, ProviderEmbeddings, ProviderError
from adapters.embeddings import (
    OPENAI_EMBEDDINGS_URL,
    UNREADABLE_ANSWER,
    openai_payload,
    parse_openai,
    post_embeddings,
)
from adapters.http_utils import (
    JsonObject,
    finish_reason,
    json_object,
    message_text,
    openai_prompt_cache,
    refusal_text,
    reported_usage,
)
from adapters.tool_calls import (
    openai_chat_messages,
    provider_safe_id,
    sent_parts,
    tool_finish_reason,
)
from router.config import list_cached_rate, list_rates
from router.images import IMAGE_MIME_TYPES, MessagePart
from router.model_ids import GPT6_LONG_PROMPT_THRESHOLD_TOKENS
from router.prompt_cache import PromptCacheRates
from router.response_format import ResponseFormat
from router.schemas import (
    MIN_TOOL_OUTPUT_TOKENS,
    ChatMessage,
    LongPromptPricing,
    NamedToolChoice,
    ProviderResponse,
    ToolCall,
    ToolCallFunction,
    ToolConfig,
)

_LEGACY_MAX_TOKENS_PREFIXES = ("gpt-4", "gpt-3.5")
# Text models whose OpenAI model page lists structured outputs (checked 2026-12-29),
# with an optional snapshot date or a fine-tune's ``ft:`` prefix and suffix.
_JSON_SCHEMA_MODELS = re.compile(
    r"(ft:)?(?!gpt-4o-2024-05-13)"
    r"(gpt-4o(-mini)?|gpt-4\.1(-mini|-nano)?|gpt-5(\.\d+)?(-mini|-nano)?"
    r"|gpt-(5|6)(\.\d+)?-(astra|sol|terra|luna))"
    r"(-\d{4}-\d{2}-\d{2})?(:.*)?"
)
_JSON_MODE_ONLY_MODELS = re.compile(r"gpt-4o-2024-05-13|gpt-4-turbo(-.+)?|gpt-3\.5-turbo(-.+)?")
# Families that bill images by 32-pixel patches at 1.2 tokens each, which is what
# ``ImageInput.token_bound`` covers (checked 2026-12-31). Tile-billed ones are left out.
_IMAGE_MODELS = re.compile(
    r"(gpt-5\.5|gpt-5\.6-(sol|terra|luna)|gpt-6(\.\d+)?-(astra|sol|terra|luna))"
    r"(-\d{4}-\d{2}-\d{2})?"
)
_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
_RESPONSES_URL = "https://api.openai.com/v1/responses"


class OpenAIAdapter(BaseProviderAdapter):
    """Adapter for OpenAI chat completions."""

    provider_name = "openai"

    def __init__(self, api_key: str | None, timeout_seconds: float) -> None:
        """Initialize the OpenAI adapter.

        Args:
            api_key: OpenAI API key.
            timeout_seconds: Provider request timeout.
        """
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        # USD per 1K tokens (input, output); GPT-6.x list prices verified 2026-12-13.
        # GPT-6.3 Astra supersedes GPT-6.2 Astra (and GPT-6 Astra), and GPT-6.2 Sol
        # supersedes GPT-6.1 Sol; older SKUs stay priced for existing callers
        # (``gpt-5.5`` and ``gpt-4.1-mini`` corrected 2026-12-31).
        self._costs: dict[str, tuple[float, float]] = {
            "gpt-6.3-astra": (0.008, 0.040),
            "gpt-6.2-astra": (0.008, 0.040),
            "gpt-6.2-sol": (0.002, 0.010),
            "gpt-6-astra": (0.010, 0.050),
            "gpt-6.1-sol": (0.002, 0.010),
            "gpt-6.1-terra": (0.001, 0.005),
            "gpt-6-luna": (0.0001, 0.0005),
            "gpt-5.5": (0.005, 0.030),
            "gpt-4.1-mini": (0.0004, 0.0016),
        }
        # GPT-6.x and ``gpt-5.5`` bill the whole request at 2x input / 1.5x output above
        # 272K input tokens.
        self._long_prompt_pricing: dict[str, LongPromptPricing] = {
            model: LongPromptPricing(
                threshold_tokens=GPT6_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=input_cost * 2,
                output_cost_per_1k=output_cost * 1.5,
            )
            for model, (input_cost, output_cost) in self._costs.items()
            if model.startswith(("gpt-6", "gpt-5.5"))
        }
        # USD per 1K tokens for prompt-cache (reads, 30-minute writes, 12-hour
        # writes), read from OpenAI's pricing page on 2026-12-31. Models before
        # GPT-5.6 have no write price.
        self._cache_costs: dict[str, tuple[float, float | None, float | None]] = {
            "gpt-6.3-astra": (0.0004, 0.010, 0.020),
            "gpt-6.2-astra": (0.0004, 0.010, 0.020),
            "gpt-6.2-sol": (0.0001, 0.0025, 0.005),
            "gpt-6-astra": (0.001, 0.0125, 0.025),
            "gpt-6.1-sol": (0.0001, 0.0025, 0.005),
            "gpt-6.1-terra": (0.00005, 0.00125, 0.0025),
            "gpt-6-luna": (0.00001, 0.000125, 0.00025),
            "gpt-5.5": (0.0005, None, None),
            "gpt-4.1-mini": (0.0001, None, None),
        }

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a normalized OpenAI completion."""
        if not self._api_key:
            raise ProviderError("OPENAI_API_KEY is not configured")
        if tool_config is not None or _replays_tools(messages):
            if max_tokens < MIN_TOOL_OUTPUT_TOKENS:
                # Raising the cap would exceed the client's limit and the budget estimate.
                raise ProviderError(
                    "openai tool calls go through the Responses API, which needs "
                    f"max_output_tokens >= {MIN_TOOL_OUTPUT_TOKENS}; got max_tokens={max_tokens}",
                    status_code=400,
                )
            payload = _responses_payload(model, messages, max_tokens, tool_config, response_format)
            body = await self._post(_RESPONSES_URL, payload)
            return self._normalize_responses_body(model, body, response_format)
        chat_payload: dict[str, object] = {
            "model": model,
            "messages": openai_chat_messages(messages),
        }
        # Reasoning-era models (GPT-5.x, GPT-6, o-series) reject ``max_tokens``
        # and require ``max_completion_tokens``. Only legacy GPT-4.x / GPT-3.5
        # SKUs still expect ``max_tokens``.
        if model.startswith(_LEGACY_MAX_TOKENS_PREFIXES):
            chat_payload["max_tokens"] = max_tokens
        else:
            chat_payload["max_completion_tokens"] = max_tokens
        if response_format is not None:
            chat_payload["response_format"] = response_format.to_openai()
        body = await self._post(_CHAT_COMPLETIONS_URL, chat_payload)
        choices = body.get("choices", [])
        content = ""
        refusal: str | None = None
        stop_reason: object = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            content = message_text(choices[0].get("message"))
            if response_format is not None:
                refusal = refusal_text(choices[0].get("message"))
            stop_reason = choices[0].get("finish_reason")
        input_tokens, output_tokens, unreported = reported_usage(
            body, "prompt_tokens", "completion_tokens"
        )
        completion = ProviderResponse(
            content="" if refusal else content,
            refusal=refusal,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=0.0,
            finish_reason=finish_reason(stop_reason, {"length"}),
            prompt_cache=openai_prompt_cache(body, "prompt_tokens_details"),
            unreported_usage=unreported,
        )
        return self.bill(model, completion)

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        """Return one OpenAI embedding vector per text."""
        if not self._api_key:
            raise ProviderError("OPENAI_API_KEY is not configured")
        body = await post_embeddings(
            self.provider_name,
            OPENAI_EMBEDDINGS_URL,
            openai_payload(model, texts, dimensions),
            {"Authorization": f"Bearer {self._api_key}"},
            self._timeout_seconds,
        )
        return UNREADABLE_ANSWER if body is None else parse_openai(body)

    async def _post(self, url: str, payload: dict[str, object]) -> JsonObject:
        """POST ``payload`` to an OpenAI endpoint and return the JSON body."""
        headers = {"Authorization": f"Bearer {self._api_key}"}
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(url, json=payload, headers=headers)
        if response.status_code >= 400:
            raise ProviderError(
                f"openai request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        return json_object(response)

    def _normalize_responses_body(
        self, model: str, body: JsonObject, response_format: ResponseFormat | None = None
    ) -> ProviderResponse:
        """Normalize a Responses API ``response`` (text, function calls, usage)."""
        text_parts: list[str] = []
        refusals: list[str] = []
        tool_calls: list[ToolCall] = []
        output = body.get("output")
        for item in output if isinstance(output, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                text_parts.extend(_output_text(item.get("content")))
                if response_format is not None:
                    refusals.extend(_output_text(item.get("content"), {"refusal": "refusal"}))
            elif item.get("type") == "function_call":
                call = _function_call(item)
                if call is not None:
                    tool_calls.append(call)
        incomplete = body.get("incomplete_details")
        reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
        input_tokens, output_tokens, unreported = reported_usage(
            body, "input_tokens", "output_tokens"
        )
        completion = ProviderResponse(
            content="" if refusals else "".join(text_parts),
            refusal="".join(refusals) or None,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=0.0,
            finish_reason=tool_finish_reason(reason, {"max_output_tokens"}, tool_calls),
            tool_calls=tool_calls,
            prompt_cache=openai_prompt_cache(body, "input_tokens_details"),
            unreported_usage=unreported,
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
        """Yield the finished OpenAI response, so it is billed first, then its text."""
        response = await self._complete_once(
            model, messages, max_tokens, tool_config, response_format
        )
        yield response
        yield response.content

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether OpenAI documents the format for the model's family.

        Audio, speech, and unknown models are left out: a wrong yes costs the
        client a provider 400 instead of a fallback that works.
        """
        if format_type == "json_schema":
            return _JSON_SCHEMA_MODELS.fullmatch(model) is not None
        if format_type == "json_object":
            return any(
                family.fullmatch(model) for family in (_JSON_SCHEMA_MODELS, _JSON_MODE_ONLY_MODELS)
            )
        return False

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether nexus knows how OpenAI bills images on this model."""
        return mime_type in IMAGE_MIME_TYPES and _IMAGE_MODELS.fullmatch(model) is not None

    def has_price(self, model: str) -> bool:
        """Return whether the OpenAI price table lists ``model``."""
        return model in self._costs

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate OpenAI completion cost, including GPT-6 long-prompt pricing."""
        input_cost, output_cost = self._rates(model, input_tokens, at)
        return (input_tokens / 1000.0) * input_cost + (output_tokens / 1000.0) * output_cost

    def prompt_cache_rates(
        self, model: str, input_tokens: int, *, at: datetime | None = None
    ) -> PromptCacheRates | None:
        """Return OpenAI's prompt-cache rates, doubled in the long-prompt tier."""
        if model not in self._cache_costs:
            return None
        cached, write, long_write = self._cache_costs[model]
        tier = self._long_prompt_pricing.get(model)
        factor = 2 if tier is not None and input_tokens > tier.threshold_tokens else 1
        cached_rate = list_cached_rate(model, cached, at)
        return PromptCacheRates(
            input=self._rates(model, input_tokens, at)[0],
            cached=None if cached_rate is None else cached_rate * factor,
            write=None if write is None else write * factor,
            long_write=None if long_write is None else long_write * factor,
            writes_by_default=write is not None,
        )

    def _rates(self, model: str, input_tokens: int, at: datetime | None) -> tuple[float, float]:
        """Return the per-1K (input, output) rates for a prompt of ``input_tokens``."""
        input_cost, output_cost = list_rates(model, self._costs.get(model, (0.0, 0.0)), at)
        long_prompt_pricing = self._long_prompt_pricing.get(model)
        if long_prompt_pricing is not None:
            return long_prompt_pricing.rates_for(input_tokens, (input_cost, output_cost))
        return input_cost, output_cost

    async def health_check(self) -> bool:
        """Return whether OpenAI credentials are configured."""
        return bool(self._api_key)


def _replays_tools(messages: list[ChatMessage]) -> bool:
    """Return whether the conversation carries tool calls or tool results."""
    return any(message.tool_calls or message.role == "tool" for message in messages)


def _responses_payload(
    model: str,
    messages: list[ChatMessage],
    max_tokens: int,
    tool_config: ToolConfig | None,
    response_format: ResponseFormat | None = None,
) -> dict[str, object]:
    """Translate a chat conversation with tools into a Responses API request.

    System messages become ``developer`` input messages in place, assistant
    ``tool_calls`` become ``function_call`` items, and ``tool`` results become
    ``function_call_output`` items paired by ``call_id``. ``store`` is false:
    nexus is stateless and resends the conversation every turn. The Responses API
    takes the response format as ``text.format``, with the schema fields inline.
    """
    payload: dict[str, object] = {
        "model": model,
        "input": _responses_input(messages),
        "max_output_tokens": max_tokens,
        "store": False,
    }
    if response_format is not None:
        chat_format = response_format.to_openai()
        schema_fields = chat_format.pop("json_schema", {})
        payload["text"] = {"format": {**chat_format, **schema_fields}}
    if tool_config is None:
        return payload
    payload["tools"] = [
        {
            "type": "function",
            "name": tool.function.name,
            "description": tool.function.description or "",
            "parameters": tool.function.parameters_schema(),
            # The Responses API defaults ``strict`` to true; Chat Completions to false.
            "strict": bool(tool.function.strict),
        }
        for tool in tool_config.tools
    ]
    choice = tool_config.tool_choice
    if isinstance(choice, NamedToolChoice):
        payload["tool_choice"] = {"type": "function", "name": choice.function.name}
    elif choice is not None:
        payload["tool_choice"] = choice
    if tool_config.parallel_tool_calls is not None:
        payload["parallel_tool_calls"] = tool_config.parallel_tool_calls
    return payload


def _responses_input(messages: list[ChatMessage]) -> list[JsonObject]:
    """Return Responses API ``input`` items for router chat messages."""
    items: list[JsonObject] = []
    for message in messages:
        if message.role == "tool" and message.tool_call_id is not None:
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": provider_safe_id(message.tool_call_id),
                    "output": message.content,
                }
            )
            continue
        role = {"system": "developer", "tool": "user"}.get(message.role, message.role)
        if message.parts:
            content = [_responses_part(part) for part in sent_parts(message)]
            items.append({"type": "message", "role": role, "content": content})
        elif message.content or not message.tool_calls:
            items.append({"type": "message", "role": role, "content": message.content})
        for call in message.tool_calls or ():
            items.append(
                {
                    "type": "function_call",
                    "call_id": provider_safe_id(call.id),
                    "name": call.function.name,
                    "arguments": call.function.arguments,
                }
            )
    return items


def _responses_part(part: MessagePart) -> JsonObject:
    """Return the Responses API content part for a text run or an image."""
    if isinstance(part, str):
        return {"type": "input_text", "text": part}
    image: JsonObject = {"type": "input_image", "image_url": part.data_url}
    if part.detail is not None:
        image["detail"] = part.detail
    return image


_TEXT_PARTS = {"output_text": "text", "refusal": "refusal"}


def _output_text(content: object, part_fields: Mapping[str, str] = _TEXT_PARTS) -> list[str]:
    """Return the text of a Responses ``message`` item's ``output_text`` / ``refusal`` parts.

    ``part_fields`` maps the part types to read to the field holding their text.
    """
    texts: list[str] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        field = part_fields.get(str(part.get("type")))
        value = part.get(field) if field else None
        if isinstance(value, str) and value:
            texts.append(value)
    return texts


def _function_call(item: JsonObject) -> ToolCall | None:
    """Return the tool call of a Responses ``function_call`` item (``None`` if malformed)."""
    call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
    if not isinstance(call_id, str) or not isinstance(name, str):
        return None
    return ToolCall(
        id=call_id,
        function=ToolCallFunction(
            name=name, arguments=arguments if isinstance(arguments, str) else "{}"
        ),
    )
