"""Google Gemini provider adapter."""

import json
from bisect import bisect_right
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import httpx

from adapters.base import BaseProviderAdapter, ProviderEmbeddings, ProviderError
from adapters.embeddings import (
    UNREADABLE_ANSWER,
    google_payload,
    google_url,
    parse_google,
    post_embeddings,
)
from adapters.http_utils import JsonObject, json_object, token_count, unreported
from adapters.tool_calls import (
    DUMMY_THOUGHT_SIGNATURE,
    arguments_object,
    decode_json,
    decode_thought_signature,
    encode_thought_signature,
    request_seed,
    sent_parts,
    stable_call_id,
    tool_finish_reason,
)
from router.config import list_cached_rate, list_rates, utc_now
from router.images import MessagePart
from router.prompt_cache import PromptCacheRates, PromptCacheUsage
from router.response_format import ResponseFormat
from router.schemas import (
    ChatMessage,
    LongPromptPricing,
    NamedToolChoice,
    ProviderResponse,
    ToolCall,
    ToolCallFunction,
    ToolConfig,
    UsageSide,
)

# From this date Google stores Gemini 4 prompts at 1.25x the input price. The answer's
# ``usageMetadata`` does not say how many tokens were stored, so only the estimate
# before a request can account for it.
_GEMINI_4_PAID_WRITES_FROM = datetime(2027, 1, 12, tzinfo=UTC)
_GEMINI_4_MODELS = frozenset(
    {
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-helium",
    }
)


def _extract_gemini_text(candidates: object) -> str:
    """Concatenate answer text from a Gemini ``candidates`` list.

    A candidate's ``content.parts`` is an ordered list of typed parts. When a
    thinking model (the Gemini 2.5 and 3 series) is asked for thought summaries,
    the response interleaves *thought* parts \u2014 marked ``{"thought": true}`` and
    carrying the model's internal reasoning \u2014 with the answer parts. Joining
    every part with a ``text`` field therefore leaked that reasoning into the
    user-facing completion. Thought parts are skipped so only the answer text is
    returned, mirroring the Anthropic adapter's handling of ``thinking`` blocks.

    Args:
        candidates: The ``candidates`` field of a Gemini response body.

    Returns:
        The concatenated answer text, or an empty string when absent.
    """
    if not isinstance(candidates, list) or not candidates:
        return ""
    first_candidate = candidates[0]
    if not isinstance(first_candidate, dict):
        return ""
    candidate_content = first_candidate.get("content", {})
    if not isinstance(candidate_content, dict):
        return ""
    parts = candidate_content.get("parts", [])
    if not isinstance(parts, list):
        return ""
    segments: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("thought") is True:
            continue
        text_value = part.get("text")
        if isinstance(text_value, str):
            segments.append(text_value)
    return "".join(segments)


def _output_tokens(body: JsonObject) -> int:
    """Return a response's billed output tokens: the answer plus the model's thinking.

    ``candidatesTokenCount`` counts the answer only. Thinking models report their
    thoughts in ``thoughtsTokenCount``, which Google bills at the output rate and
    counts in ``totalTokenCount``. When ``totalTokenCount`` already equals the
    prompt (with or without ``toolUsePromptTokenCount``) plus candidates counts,
    the candidates count already includes the thoughts, so they are not added
    twice.
    """
    prompt = token_count(body, ["usageMetadata", "promptTokenCount"]) or 0
    tool_prompt = token_count(body, ["usageMetadata", "toolUsePromptTokenCount"]) or 0
    candidates = token_count(body, ["usageMetadata", "candidatesTokenCount"]) or 0
    thoughts = token_count(body, ["usageMetadata", "thoughtsTokenCount"]) or 0
    total = token_count(body, ["usageMetadata", "totalTokenCount"]) or 0
    if thoughts and total and total in (prompt + tool_prompt + candidates, prompt + candidates):
        return candidates
    return candidates + thoughts


def _input_tokens(body: JsonObject, output_tokens: int) -> int:
    """Return a response's billed input tokens: the prompt plus tool-use prompts.

    ``promptTokenCount`` covers the caller's prompt. When Gemini executes tools
    or grounding it feeds results back as internal tool-use prompts and reports
    them in ``toolUsePromptTokenCount``, which Google bills at the input rate
    and counts in ``totalTokenCount``. When ``totalTokenCount`` already equals
    ``promptTokenCount + output_tokens`` (without adding ``toolUsePromptTokenCount``),
    the prompt count already includes them, so they are not added twice.
    """
    prompt = token_count(body, ["usageMetadata", "promptTokenCount"]) or 0
    tool_prompt = token_count(body, ["usageMetadata", "toolUsePromptTokenCount"]) or 0
    total = token_count(body, ["usageMetadata", "totalTokenCount"]) or 0
    if tool_prompt and total and total == prompt + output_tokens:
        return prompt
    return prompt + tool_prompt


def _usage(body: JsonObject, *, answered: bool) -> tuple[int, int, frozenset[UsageSide]]:
    """Return billed input and output tokens, and which of them Gemini did not fully report.

    A missing side is worked out from ``totalTokenCount`` when the other is known.
    Gemini leaves out counts that are zero, so an empty answer without
    ``candidatesTokenCount`` has no answer tokens. Thinking tokens stay in the
    output when only the answer count is missing; the router adds its estimate.

    Args:
        body: Provider response body.
        answered: Whether the answer has text or tool calls.
    """
    output_tokens = _output_tokens(body)
    input_tokens = _input_tokens(body, output_tokens)
    has_prompt = token_count(body, ["usageMetadata", "promptTokenCount"]) is not None
    has_answer = token_count(body, ["usageMetadata", "candidatesTokenCount"]) is not None
    total = token_count(body, ["usageMetadata", "totalTokenCount"]) or 0
    if has_prompt and not has_answer and total > input_tokens + output_tokens:
        return input_tokens, total - input_tokens, frozenset()
    output_known = has_answer or not answered
    if not has_prompt and output_known and total > output_tokens:
        return total - output_tokens, output_tokens, frozenset()
    return (
        input_tokens,
        output_tokens,
        unreported(input_tokens if has_prompt else None, output_tokens if output_known else None),
    )


class GoogleGeminiAdapter(BaseProviderAdapter):
    """Adapter for Google Gemini generateContent."""

    provider_name = "google"

    def __init__(self, api_key: str | None, timeout_seconds: float) -> None:
        """Initialize the Gemini adapter.

        Args:
            api_key: Google API key.
            timeout_seconds: Provider request timeout.
        """
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        # USD per 1K tokens (input, output): static list prices, verified 2026-11-27
        # and re-checked 2026-12-24. Announced changes are router.config.PRICE_SCHEDULE
        # entries, applied from their effective instant: Gemini 4 Carbon and Argon
        # rose to (0.004, 0.020) on 2026-12-01, Gemini 3.8 Flash rises to
        # (0.0015, 0.0075) on 2027-01-01. Gemini 4 Argon is deprecated (Google serves
        # it with Carbon from 2026-12-15) and stays priced for catalogs that still
        # list it. Gemini 4 Carbon and Neon are paid tier only. Gemini Helium succeeds
        # Gemini 4 Hydrogen at the same price; Google still serves both. Gemini 3.1 Pro
        # corrected 2026-12-31.
        self._costs: dict[str, tuple[float, float]] = {
            "gemini-4-carbon": (0.002, 0.010),
            "gemini-4-argon": (0.002, 0.010),
            "gemini-4-neon": (0.003, 0.015),
            "gemini-helium": (0.0015, 0.0075),
            "gemini-4-hydrogen": (0.0015, 0.0075),
            "gemini-3.8-flash": (0.00075, 0.00375),
            "gemini-3.5-flash-lite": (0.0003, 0.0025),
            "gemini-3.1-pro-preview": (0.002, 0.012),
            "gemini-3.5-flash": (0.0015, 0.009),
        }
        # Gemini 3.1 Pro bills the whole request at higher rates above 200K prompt tokens.
        self._long_prompt_pricing: dict[str, LongPromptPricing] = {
            "gemini-3.1-pro-preview": LongPromptPricing(
                threshold_tokens=200_000,
                input_cost_per_1k=0.004,
                output_cost_per_1k=0.018,
                cached_input_cost_per_1k=0.0004,
            ),
        }
        # USD per 1K prompt tokens read from Gemini's cache, from Google's pricing
        # page on 2026-12-31. The page has no Gemini 3.5 Flash, and Carbon's rate
        # belongs to its PRICE_SCHEDULE entry.
        self._cached_costs: dict[str, float] = {
            "gemini-4-neon": 0.00015,
            "gemini-helium": 0.000075,
            "gemini-4-hydrogen": 0.000075,
            "gemini-3.8-flash": 0.000075,
            "gemini-3.5-flash-lite": 0.00003,
            "gemini-3.1-pro-preview": 0.0002,
        }

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a normalized Gemini completion."""
        if not self._api_key:
            raise ProviderError("GOOGLE_API_KEY is not configured")
        payload = _build_gemini_payload(messages, max_tokens, tool_config, response_format)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        # Send the key as a header, never as ``?key=``: httpx logs every request
        # URL at INFO, which would write the key to the gateway logs.
        headers = {"x-goog-api-key": self._api_key}
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(url, json=payload, headers=headers)
        if response.status_code >= 400:
            raise ProviderError(
                f"google request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        body = json_object(response)
        candidates = body.get("candidates", [])
        content = _extract_gemini_text(candidates)
        tool_calls = _extract_gemini_tool_calls(candidates, request_seed(payload))
        if tool_config is not None and tool_config.parallel_tool_calls is False:
            # Gemini has no switch for parallel calls; honor the client's request.
            tool_calls = tool_calls[:1]
        stop_reason: object = None
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
            stop_reason = candidates[0].get("finishReason")
        input_tokens, output_tokens, missing = _usage(
            body, answered=bool(content or tool_calls)
        )
        completion = ProviderResponse(
            content=content,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=0.0,
            finish_reason=tool_finish_reason(stop_reason, {"MAX_TOKENS"}, tool_calls),
            tool_calls=tool_calls,
            prompt_cache=PromptCacheUsage(
                cached_tokens=token_count(body, ["usageMetadata", "cachedContentTokenCount"]) or 0
            ),
            unreported_usage=missing,
        )
        return self.bill(model, completion)

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        """Return one Gemini embedding vector per text."""
        if not self._api_key:
            raise ProviderError("GOOGLE_API_KEY is not configured")
        # A header, never ``?key=``: httpx logs every request URL at INFO.
        body = await post_embeddings(
            self.provider_name,
            google_url(model),
            google_payload(model, texts, dimensions),
            {"x-goog-api-key": self._api_key},
            self._timeout_seconds,
        )
        return UNREADABLE_ANSWER if body is None else parse_google(model, body)

    async def stream(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> AsyncIterator[str | ProviderResponse]:
        """Yield the finished Gemini response, so it is billed first, then its text."""
        response = await self._complete_once(
            model, messages, max_tokens, tool_config, response_format
        )
        yield response
        yield response.content

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether Gemini offers the format: both JSON modes, on every model."""
        del model
        return format_type in {"json_object", "json_schema"}

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether Gemini reads the image type: every model, but no GIF."""
        del model
        return mime_type in {"image/png", "image/jpeg", "image/webp"}

    def has_price(self, model: str) -> bool:
        """Return whether the Gemini price table lists ``model``."""
        return model in self._costs

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate Gemini completion cost at the list prices in effect at ``at``."""
        input_cost, output_cost = self._rates(model, input_tokens, at)
        return (input_tokens / 1000.0) * input_cost + (output_tokens / 1000.0) * output_cost

    def prompt_cache_rates(
        self, model: str, input_tokens: int, *, at: datetime | None = None
    ) -> PromptCacheRates | None:
        """Return Gemini's cached-input rate at the list prices in effect at ``at``."""
        if model not in self._costs:
            return None
        cached = list_cached_rate(model, self._cached_costs.get(model), at)
        tier = self._long_prompt_pricing.get(model)
        if tier is not None and input_tokens > tier.threshold_tokens:
            cached = tier.cached_input_cost_per_1k
        input_cost = self._rates(model, input_tokens, at)[0]
        paid_writes = model in _GEMINI_4_MODELS and (at or utc_now()) >= _GEMINI_4_PAID_WRITES_FROM
        return PromptCacheRates(
            input=input_cost,
            cached=cached,
            write=input_cost * 1.25 if paid_writes else None,
            writes_by_default=paid_writes,
        )

    def _rates(self, model: str, input_tokens: int, at: datetime | None) -> tuple[float, float]:
        """Return the per-1K (input, output) rates for a prompt of ``input_tokens``."""
        rates = list_rates(model, self._costs.get(model, (0.0, 0.0)), at)
        tier = self._long_prompt_pricing.get(model)
        return rates if tier is None else tier.rates_for(input_tokens, rates)

    async def health_check(self) -> bool:
        """Return whether Google credentials are configured."""
        return bool(self._api_key)


def _build_gemini_payload(
    messages: list[ChatMessage],
    max_tokens: int,
    tool_config: ToolConfig | None = None,
    response_format: ResponseFormat | None = None,
) -> dict[str, object]:
    """Build a Gemini generateContent payload from normalized chat messages.

    A response format becomes ``generationConfig.responseFormat.text``, which
    replaces the ``responseSchema`` fields Google deprecated. Gemini has no schema
    name or ``strict`` switch.
    """
    generation_config: JsonObject = {"maxOutputTokens": max_tokens}
    if response_format is not None:
        text_format: JsonObject = {"mimeType": "APPLICATION_JSON"}
        if response_format.json_schema is not None:
            text_format["schema"] = response_format.json_schema.described_schema()
        generation_config["responseFormat"] = {"text": text_format}
    system_text = "\n\n".join(message.content for message in messages if message.role == "system")
    payload: dict[str, object] = {
        "contents": _gemini_contents(messages),
        "generationConfig": generation_config,
    }
    if system_text:
        payload["systemInstruction"] = {"parts": [{"text": system_text}]}
    if tool_config is not None:
        payload.update(_gemini_tool_fields(tool_config))
    return payload


def _gemini_contents(messages: list[ChatMessage]) -> list[JsonObject]:
    """Translate chat turns, assistant tool calls, and tool results into Gemini ``contents``.

    Assistant ``tool_calls`` become ``functionCall`` parts carrying the thought
    signature embedded in their ids (Gemini 3 and later reject replayed calls
    without one; a call from another provider gets Gemini's documented
    placeholder). ``tool`` results become ``functionResponse`` parts named
    after the call they answer, and consecutive results share one turn, as
    Gemini expects for parallel calls. Gemini pairs these name-only responses
    with the calls by position, so they follow the order of the preceding
    assistant turn's calls, whatever order the client sent them in.
    """
    contents: list[JsonObject] = []
    names_by_id: dict[str, str] = {}
    call_positions: dict[str, int] = {}
    turn_positions: list[int] = []
    previous_was_tool_result = False
    for message in messages:
        if message.role == "system":
            continue
        name = names_by_id.get(message.tool_call_id or "")
        if message.role == "tool" and name is not None:
            part: JsonObject = {
                "functionResponse": {"name": name, "response": _function_response(message.content)}
            }
            position = call_positions.get(message.tool_call_id or "", len(call_positions))
            last = contents[-1] if contents else None
            if previous_was_tool_result and last is not None and isinstance(last["parts"], list):
                slot = bisect_right(turn_positions, position)
                turn_positions.insert(slot, position)
                last["parts"].insert(slot, part)
            else:
                turn_positions = [position]
                contents.append({"role": "user", "parts": [part]})
            previous_was_tool_result = True
            continue
        previous_was_tool_result = False
        if message.role == "assistant" and message.tool_calls:
            parts: list[JsonObject] = [{"text": message.content}] if message.content else []
            signatures = [decode_thought_signature(call.id) for call in message.tool_calls]
            if not any(signatures):
                signatures[0] = DUMMY_THOUGHT_SIGNATURE
            call_positions = {call.id: index for index, call in enumerate(message.tool_calls)}
            for call, signature in zip(message.tool_calls, signatures, strict=True):
                names_by_id[call.id] = call.function.name
                function_part: JsonObject = {
                    "functionCall": {
                        "name": call.function.name,
                        "args": arguments_object(call.function.arguments),
                    }
                }
                if signature is not None:
                    function_part["thoughtSignature"] = signature
                parts.append(function_part)
            contents.append({"role": "model", "parts": parts})
            continue
        contents.append(
            {
                "role": "model" if message.role == "assistant" else "user",
                "parts": (
                    [_gemini_part(part) for part in sent_parts(message)]
                    if message.parts
                    else [{"text": message.content}]
                ),
            }
        )
    return contents


def _gemini_part(part: MessagePart) -> JsonObject:
    """Return the ``text`` or ``inlineData`` part for a message part."""
    if isinstance(part, str):
        return {"text": part}
    return {"inlineData": {"mimeType": part.mime_type, "data": part.data}}


def _function_response(content: str) -> JsonObject:
    """Return a ``functionResponse.response`` object for a tool result.

    A JSON-object result is passed as-is; any other text is wrapped as
    ``{"output": ...}``, the key Gemini documents for function output.
    """
    try:
        decoded = decode_json(content)
    except ValueError:
        decoded = None
    return decoded if isinstance(decoded, dict) else {"output": content}


def _gemini_tool_fields(tool_config: ToolConfig) -> JsonObject:
    """Return Gemini ``tools`` (function declarations) and ``toolConfig``."""
    declarations: list[JsonObject] = []
    for tool in tool_config.tools:
        declaration: JsonObject = {
            "name": tool.function.name,
            "parametersJsonSchema": tool.function.parameters_schema(),
        }
        if tool.function.description:
            declaration["description"] = tool.function.description
        declarations.append(declaration)
    fields: JsonObject = {"tools": [{"functionDeclarations": declarations}]}
    choice = tool_config.tool_choice
    if isinstance(choice, NamedToolChoice):
        calling: JsonObject = {"mode": "ANY", "allowedFunctionNames": [choice.function.name]}
    elif choice is None:
        return fields
    else:
        calling = {"mode": {"auto": "AUTO", "required": "ANY", "none": "NONE"}[choice]}
    fields["toolConfig"] = {"functionCallingConfig": calling}
    return fields


def _extract_gemini_tool_calls(candidates: object, seed: str) -> list[ToolCall]:
    """Return the ``functionCall`` parts of the first candidate as OpenAI tool calls.

    Gemini ids are used when present; otherwise ids are derived from the request
    digest, so they are stable for one request and unique across turns. A part's
    ``thoughtSignature`` is embedded in the id for the next turn.
    """
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return []
    content = candidates[0].get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    calls: list[ToolCall] = []
    for index, part in enumerate(parts if isinstance(parts, list) else []):
        function_call = part.get("functionCall") if isinstance(part, dict) else None
        if not isinstance(function_call, dict) or not isinstance(function_call.get("name"), str):
            continue
        name = function_call["name"]
        arguments = json.dumps(function_call.get("args") or {})
        provider_id = function_call.get("id")
        base_id = (
            provider_id
            if isinstance(provider_id, str) and provider_id
            else stable_call_id(seed, index, name, arguments)
        )
        call_id = encode_thought_signature(base_id, part.get("thoughtSignature"))
        calls.append(
            ToolCall(id=call_id, function=ToolCallFunction(name=name, arguments=arguments))
        )
    return calls
