"""Moonshot Kimi OpenAI-compatible provider adapter."""

from collections.abc import AsyncIterator
from datetime import datetime

import httpx

from adapters.base import BaseProviderAdapter, ProviderError
from adapters.http_utils import (
    json_object,
    message_text,
    openai_prompt_cache,
    refusal_text,
    reported_usage,
)
from adapters.tool_calls import (
    openai_chat_messages,
    openai_chat_tool_fields,
    parse_openai_tool_calls,
    tool_finish_reason,
)
from router.config import list_cached_rate, list_rates
from router.images import IMAGE_MIME_TYPES
from router.prompt_cache import PromptCacheRates
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolCall, ToolConfig


class MoonshotAdapter(BaseProviderAdapter):
    """Adapter for Moonshot Kimi through an OpenAI-compatible API."""

    provider_name = "moonshot"

    def __init__(self, api_key: str | None, base_url: str, timeout_seconds: float) -> None:
        """Initialize the Moonshot adapter.

        Args:
            api_key: Moonshot API key.
            base_url: OpenAI-compatible base URL.
            timeout_seconds: Provider request timeout.
        """
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        # USD per 1K tokens (input, output); Kimi list prices, re-checked 2026-12-29.
        self._costs: dict[str, tuple[float, float]] = {
            "kimi-k3.2-flash": (0.0003, 0.0012),
            "kimi-k3.1-pro": (0.002, 0.010),
            "kimi-k3.1-pro-highspeed": (0.004, 0.020),
            "kimi-k3": (0.003, 0.015),
            "kimi-k2": (0.0005, 0.002),
        }
        # USD per 1K prompt tokens read from Kimi's cache, from its pricing page on
        # 2026-12-31, which has no kimi-k2. Kimi's default 5-minute writes cost the
        # input rate, and nexus never asks for the dearer 1-hour ones.
        self._cached_costs: dict[str, float] = {
            "kimi-k3.2-flash": 0.000006,
            "kimi-k3.1-pro": 0.0002,
            "kimi-k3.1-pro-highspeed": 0.0002,
            "kimi-k3": 0.0003,
        }

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a normalized Moonshot completion.

        Kimi's API is OpenAI-compatible, so ``tools``, ``tool_choice``, assistant
        ``tool_calls``, and ``tool`` results pass through unchanged.
        """
        if not self._api_key:
            raise ProviderError("MOONSHOT_API_KEY is not configured")
        # Kimi deprecates ``max_tokens`` in favour of ``max_completion_tokens``.
        # K3-series models fix temperature (1.0), top_p, n, and penalties and
        # reject other values, so sampling parameters are never sent.
        payload: dict[str, object] = {
            "model": model,
            "messages": openai_chat_messages(messages, image_detail=False),
            "max_completion_tokens": max_tokens,
            **openai_chat_tool_fields(tool_config),
        }
        if response_format is not None:
            payload["response_format"] = _kimi_response_format(response_format)
        headers = {"Authorization": f"Bearer {self._api_key}"}
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=headers,
            )
        if response.status_code >= 400:
            raise ProviderError(
                f"moonshot request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        body = json_object(response)
        choices = body.get("choices", [])
        content = ""
        refusal: str | None = None
        stop_reason: object = None
        tool_calls: list[ToolCall] = []
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            content = message_text(choices[0].get("message"))
            if response_format is not None:
                refusal = refusal_text(choices[0].get("message"))
            stop_reason = choices[0].get("finish_reason")
            tool_calls = parse_openai_tool_calls(choices[0].get("message"))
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
            finish_reason=tool_finish_reason(stop_reason, {"length"}, tool_calls),
            tool_calls=tool_calls,
            prompt_cache=openai_prompt_cache(body, "prompt_tokens_details"),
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
        """Yield the finished Moonshot response, so it is billed first, then its text."""
        response = await self._complete_once(
            model, messages, max_tokens, tool_config, response_format
        )
        yield response
        yield response.content

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether Kimi offers the format: both JSON modes, on every model."""
        del model
        return format_type in {"json_object", "json_schema"}

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether Kimi reads the image type: all four, on the K3 series."""
        return model.startswith("kimi-k3") and mime_type in IMAGE_MIME_TYPES

    def has_price(self, model: str) -> bool:
        """Return whether the Moonshot price table lists ``model``."""
        return model in self._costs

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate Moonshot completion cost at the list prices in effect at ``at``."""
        input_cost, output_cost = list_rates(model, self._costs.get(model, (0.0, 0.0)), at)
        return (input_tokens / 1000.0) * input_cost + (output_tokens / 1000.0) * output_cost

    def prompt_cache_rates(
        self, model: str, input_tokens: int, *, at: datetime | None = None
    ) -> PromptCacheRates | None:
        """Return Kimi's cached-input rate at the list prices in effect at ``at``."""
        del input_tokens  # Kimi has no long-prompt tier.
        if model not in self._costs:
            return None
        return PromptCacheRates(
            input=list_rates(model, self._costs[model], at)[0],
            cached=list_cached_rate(model, self._cached_costs.get(model), at),
        )

    async def health_check(self) -> bool:
        """Return whether Moonshot credentials are configured."""
        return bool(self._api_key)


def _kimi_response_format(response_format: ResponseFormat) -> dict[str, object]:
    """Return Kimi's ``response_format``: OpenAI's, without the ``description`` it lacks."""
    json_schema = response_format.json_schema
    if json_schema is None:
        return {"type": response_format.type}
    body: dict[str, object] = {"name": json_schema.name, "schema": json_schema.described_schema()}
    if json_schema.strict is not None:
        body["strict"] = json_schema.strict
    return {"type": response_format.type, "json_schema": body}
