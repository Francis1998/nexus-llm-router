"""Tests for how routing, adapters, estimates, and caches treat ``response_format``."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import BaseModel, Field

from adapters.anthropic import AnthropicAdapter
from adapters.base import BaseProviderAdapter, ProviderError
from adapters.google import GoogleGeminiAdapter
from adapters.mock import MockProviderAdapter, schema_example
from adapters.moonshot import MoonshotAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from cache.semantic_fuzzy_cache import SemanticFuzzyCache
from router.analyzer import estimate_prompt_tokens
from router.config import RouterSettings
from router.engine import (
    BudgetRefusedError,
    NexusRouter,
    ProviderRejectedRequestError,
    ResponseFormatUnsupportedError,
)
from router.model_ids import ANTHROPIC_SAFETY_MODEL
from router.response_format import ResponseFormat
from router.schemas import (
    ChatMessage,
    KeyLimits,
    ProviderResponse,
    RouterRequest,
    RoutingStrategyName,
    ToolConfig,
)
from safety.request_fingerprint import RequestFingerprintDeduper

PROVIDERS = ("openai", "anthropic", "google", "moonshot")
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"note": {"type": ["string", "null"], "default": None}},
    "required": ["note"],
    "additionalProperties": False,
}
JSON_SCHEMA = ResponseFormat.model_validate(
    {
        "type": "json_schema",
        "json_schema": {
            "name": "note",
            "description": "One note",
            "schema": SCHEMA,
            "strict": True,
        },
    }
)
JSON_OBJECT = ResponseFormat(type="json_object")
TOOLS = ToolConfig.model_validate({"tools": [{"type": "function", "function": {"name": "lookup"}}]})
MESSAGES = [ChatMessage(content="Reply in JSON.")]


class RecordingAdapter(MockProviderAdapter):
    """Mock provider that records formats and can fail after recording."""

    def __init__(self, provider_name: str, *, failing: bool = False) -> None:
        super().__init__(provider_name)
        self.formats: list[ResponseFormat | None] = []
        self._failing = failing

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        self.formats.append(response_format)
        if self._failing:
            raise ProviderError("unavailable", status_code=503)
        return await super().complete(model, messages, max_tokens, tool_config, response_format)


class LegacyAdapter(RecordingAdapter):
    """Adapter written before ``response_format``: it never declared support."""

    supports_response_format = BaseProviderAdapter.supports_response_format


def _router(
    tmp_path: Path, adapters: Mapping[str, MockProviderAdapter], **settings_fields: object
) -> NexusRouter:
    settings = RouterSettings(
        _env_file=None,
        response_cache_enabled=False,
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        **settings_fields,
    )
    return NexusRouter(settings, AdapterRegistry(dict(adapters)))


def _request(**fields: object) -> RouterRequest:
    fields.setdefault("strategy", RoutingStrategyName.FAILOVER_PRIORITY)
    return RouterRequest(request_id=uuid4().hex, messages=MESSAGES, **fields)


@pytest.mark.parametrize("streaming", [False, True])
async def test_every_fallback_attempt_keeps_the_format(tmp_path: Path, streaming: bool) -> None:
    adapters = {name: RecordingAdapter(name, failing=name != "moonshot") for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    request = _request(response_format=JSON_SCHEMA)
    if streaming:
        text = "".join([chunk async for _, chunk in router.complete_stream(request)])
    else:
        text = (await router.complete(request)).content
    assert json.loads(text) == {"note": None}
    attempts = [adapter.formats for adapter in adapters.values()]
    assert attempts == [[JSON_SCHEMA]] * len(PROVIDERS)


class OldOverride(MockProviderAdapter):
    """Subclass that inherits support but overrides ``complete`` without the option."""

    async def complete(  # type: ignore[override]
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
    ) -> ProviderResponse:
        return await super().complete(model, messages, max_tokens, tool_config)


async def test_overrides_that_cannot_take_a_format_are_skipped_not_called(tmp_path: Path) -> None:
    """Calling them would raise ``TypeError`` and count as a provider failure."""
    fallback = RecordingAdapter("moonshot")
    adapters: dict[str, MockProviderAdapter] = {name: OldOverride(name) for name in PROVIDERS}
    adapters["moonshot"] = fallback
    router = _router(tmp_path, adapters)
    for _ in range(4):
        response = await router.complete(_request(response_format=JSON_SCHEMA))
        assert "fallback attempt" not in response.rationale
    assert fallback.formats == [JSON_SCHEMA] * 4
    assert all(router.provider_routable(name) for name in PROVIDERS)


async def test_structured_output_prefer_reads_the_response_format(tmp_path: Path) -> None:
    router = _router(tmp_path, {name: RecordingAdapter(name) for name in PROVIDERS})
    strategy = RoutingStrategyName.STRUCTURED_OUTPUT_PREFER
    asked = await router.complete(_request(response_format=JSON_SCHEMA, strategy=strategy))
    assert asked.rationale.startswith("structured-output-prefer requested")
    plain = await router.complete(_request(strategy=strategy))
    assert not plain.rationale.startswith("structured-output-prefer requested")


@pytest.mark.parametrize(
    ("model", "schema", "json_mode"),
    [
        ("gpt-6.3-astra", True, True),
        ("gpt-6-luna", True, True),
        ("gpt-5.5", True, True),
        ("gpt-4.1-mini", True, True),
        ("gpt-4o", True, True),
        ("gpt-4o-2024-08-06", True, True),
        ("ft:gpt-4.1-mini-2025-04-14:acme::abc123", True, True),
        ("gpt-4o-2024-05-13", False, True),
        ("gpt-4-turbo", False, True),
        ("gpt-3.5-turbo", False, True),
        ("gpt-audio-1.5", False, False),
        ("gpt-4o-audio-preview", False, False),
        ("gpt-4o-mini-tts", False, False),
        ("some-new-model", False, False),
    ],
)
def test_openai_formats_are_declared_only_for_model_families_known_to_have_them(
    model: str, schema: bool, json_mode: bool
) -> None:
    adapter = OpenAIAdapter("key", 5.0)
    assert adapter.supports_response_format(model, "json_schema") is schema
    assert adapter.supports_response_format(model, "json_object") is json_mode


async def test_adapters_that_do_not_declare_support_never_get_a_format(tmp_path: Path) -> None:
    adapters: dict[str, RecordingAdapter] = {name: LegacyAdapter(name) for name in PROVIDERS}
    adapters["google"] = RecordingAdapter("google")
    router = _router(tmp_path, adapters)
    await router.complete(_request(response_format=JSON_SCHEMA))
    assert {name for name, adapter in adapters.items() if adapter.formats} == {"google"}
    await router.complete(_request())
    assert [seen for name in PROVIDERS for seen in adapters[name].formats].count(None) == 1


@pytest.mark.parametrize("tool_config", [None, TOOLS])
async def test_a_key_limited_to_models_without_the_mode_is_refused_before_dispatch(
    tmp_path: Path, tool_config: ToolConfig | None
) -> None:
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    limits = KeyLimits(allowed_models=frozenset({ANTHROPIC_SAFETY_MODEL}))
    with pytest.raises(ResponseFormatUnsupportedError, match="json_object"):
        await router.complete(
            _request(response_format=JSON_OBJECT, key_limits=limits, tool_config=tool_config)
        )
    assert not any(adapter.formats for adapter in adapters.values())


async def test_non_ascii_schemas_are_estimated_at_their_real_length(tmp_path: Path) -> None:
    """Escaping them as ``\\uXXXX`` would count six characters for one."""
    body = JSON_SCHEMA.model_dump(by_alias=True)
    body["json_schema"]["description"] = "\u8bf7" * 6_000
    chinese = ResponseFormat.model_validate(body)
    request = _request(response_format=chinese, max_tokens=16)
    assert estimate_prompt_tokens(request.token_estimate_text) < 1_700

    router = _router(tmp_path, {name: RecordingAdapter(name) for name in PROVIDERS})
    limits = KeyLimits(remaining_budget_usd=0.01)
    affordable = await router.complete(request.model_copy(update={"key_limits": limits}))
    assert json.loads(affordable.content) == {"note": None}


async def test_schema_tokens_count_against_the_budget_before_dispatch(tmp_path: Path) -> None:
    padded = JSON_SCHEMA.model_dump(by_alias=True)
    padded["json_schema"]["description"] = "d" * 40_000
    large = ResponseFormat.model_validate(padded)
    plain, with_schema = _request(), _request(response_format=large)
    added = estimate_prompt_tokens(with_schema.token_estimate_text) - estimate_prompt_tokens(
        plain.token_estimate_text
    )
    assert added == pytest.approx(len(large.canonical_json()) / 4, abs=1)
    assert _request(response_format=JSON_OBJECT).token_estimate_text == plain.token_estimate_text

    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    # One output token leaves the prompt as the only real cost.
    limits = KeyLimits(remaining_budget_usd=0.0005)
    await router.complete(_request(key_limits=limits, max_tokens=1))
    with pytest.raises(BudgetRefusedError):
        await router.complete(_request(key_limits=limits, max_tokens=1, response_format=large))


@contextmanager
def _provider(module: str, body: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    """Patch ``<module>.httpx.AsyncClient``; yield the JSON payloads it was sent."""
    payloads: list[dict[str, Any]] = []

    async def fake_post(url: str, **kwargs: object) -> MagicMock:
        payloads.append(kwargs["json"])
        response = MagicMock(status_code=200)
        response.json.return_value = body
        return response

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = fake_post
    with patch(f"adapters.{module}.httpx.AsyncClient", return_value=client):
        yield payloads


DESCRIBED = {**SCHEMA, "description": "One note"}


@pytest.mark.parametrize(
    ("module", "adapter", "response_format", "tool_config", "path", "expected"),
    [
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            JSON_SCHEMA,
            None,
            "response_format",
            JSON_SCHEMA.to_openai(),
        ),
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            JSON_OBJECT,
            None,
            "response_format",
            {"type": "json_object"},
        ),
        # Tool requests go through the Responses API, which has its own field.
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            JSON_SCHEMA,
            TOOLS,
            "text.format",
            {
                "type": "json_schema",
                "name": "note",
                "description": "One note",
                "schema": SCHEMA,
                "strict": True,
            },
        ),
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            JSON_OBJECT,
            TOOLS,
            "text.format",
            {"type": "json_object"},
        ),
        (
            "anthropic",
            AnthropicAdapter("key", 5.0),
            JSON_SCHEMA,
            TOOLS,
            "output_config.format",
            {"type": "json_schema", "schema": DESCRIBED},
        ),
        (
            "google",
            GoogleGeminiAdapter("key", 5.0),
            JSON_SCHEMA,
            TOOLS,
            "generationConfig",
            {
                "maxOutputTokens": 64,
                "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": DESCRIBED}},
            },
        ),
        (
            "google",
            GoogleGeminiAdapter("key", 5.0),
            JSON_OBJECT,
            None,
            "generationConfig",
            {
                "maxOutputTokens": 64,
                "responseFormat": {"text": {"mimeType": "APPLICATION_JSON"}},
            },
        ),
        (
            "moonshot",
            MoonshotAdapter("key", "https://kimi.test/v1", 5.0),
            JSON_SCHEMA,
            TOOLS,
            "response_format",
            {
                "type": "json_schema",
                "json_schema": {"name": "note", "schema": DESCRIBED, "strict": True},
            },
        ),
        (
            "moonshot",
            MoonshotAdapter("key", "https://kimi.test/v1", 5.0),
            JSON_OBJECT,
            None,
            "response_format",
            {"type": "json_object"},
        ),
    ],
)
async def test_adapters_translate_the_format_to_the_provider_field(
    module: str,
    adapter: BaseProviderAdapter,
    response_format: ResponseFormat,
    tool_config: ToolConfig | None,
    path: str,
    expected: dict[str, Any],
) -> None:
    assert adapter.supports_response_format("gpt-6-luna", response_format.type)
    with _provider(module, {}) as payloads:
        chunks = adapter.stream("gpt-6-luna", MESSAGES, 64, tool_config, response_format)
        async for _ in chunks:
            pass
    [payload] = payloads
    value: Any = payload
    for key in path.split("."):
        value = value[key]
    assert value == expected
    assert ("tools" in payload) == (tool_config is not None)


async def test_anthropic_refuses_json_object_instead_of_answering_with_text() -> None:
    adapter = AnthropicAdapter("key", 5.0)
    assert not adapter.supports_response_format(ANTHROPIC_SAFETY_MODEL, "json_object")
    with _provider("anthropic", {}) as payloads, pytest.raises(ProviderError) as refused:
        await adapter.complete("any-model", MESSAGES, 64, response_format=JSON_OBJECT)
    assert refused.value.status_code == 400
    assert payloads == []


REFUSAL = "I can't help with that."
_CHAT_REFUSAL = {
    "choices": [{"message": {"content": None, "refusal": REFUSAL}, "finish_reason": "stop"}]
}
_RESPONSES_REFUSAL = {
    "output": [{"type": "message", "content": [{"type": "refusal", "refusal": REFUSAL}]}]
}
_ANTHROPIC_REFUSAL = {"content": [{"type": "text", "text": REFUSAL}], "stop_reason": "refusal"}


@pytest.mark.parametrize(
    ("module", "adapter", "body", "tool_config"),
    [
        ("openai", OpenAIAdapter("key", 5.0), _CHAT_REFUSAL, None),
        ("openai", OpenAIAdapter("key", 5.0), _RESPONSES_REFUSAL, TOOLS),
        ("anthropic", AnthropicAdapter("key", 5.0), _ANTHROPIC_REFUSAL, None),
        ("moonshot", MoonshotAdapter("key", "https://kimi.test/v1", 5.0), _CHAT_REFUSAL, None),
    ],
)
async def test_a_refusal_of_a_structured_request_is_not_reported_as_content(
    module: str, adapter: BaseProviderAdapter, body: dict[str, Any], tool_config: ToolConfig | None
) -> None:
    with _provider(module, body) as payloads:
        structured = await adapter.complete("m", MESSAGES, 64, tool_config, JSON_SCHEMA)
        text = await adapter.complete("m", MESSAGES, 64, tool_config)
    assert (structured.content, structured.refusal) == ("", REFUSAL)
    assert (text.content, text.refusal) == (REFUSAL, None), "text requests keep their shape"
    assert structured.finish_reason == text.finish_reason == "stop"
    assert len(payloads) == 2


def test_request_fingerprints_and_the_fuzzy_cache_separate_formats() -> None:
    messages = [{"role": "user", "content": "Reply in JSON."}]
    formats = [None, JSON_OBJECT.canonical_json(), JSON_SCHEMA.canonical_json()]
    fingerprints = {
        RequestFingerprintDeduper.fingerprint(model="m", messages=messages, response_format=value)
        for value in formats
    }
    assert len(fingerprints) == len(formats)
    assert RequestFingerprintDeduper.fingerprint(model="m", messages=messages) in fingerprints

    cache = SemanticFuzzyCache()
    for value in formats:
        assert cache.get(messages, response_format=value) is None
        cache.set(messages, value, response_format=value)
    for value in formats:
        hit = cache.get(messages, response_format=value)
        assert hit is not None and hit.value == value

    # No model or tenant name can spell another request's namespace.
    schema = JSON_SCHEMA.canonical_json()
    cache.set(messages, "text", model=f"m\n{schema}")
    assert cache.get(messages, model="m", response_format=schema) is None
    cache.set(messages, "text", tenant="a", model="b|c")
    assert cache.get(messages, tenant="a|b", model="c") is None


class _Line(BaseModel):
    sku: str
    quantity: int = Field(ge=2)
    discount: float = Field(gt=0, le=1)


class _Order(BaseModel):
    id: int = Field(le=0)
    placed: dt.date
    status: Literal["open", "paid"]
    first: _Line
    lines: list[_Line] = Field(min_length=2)
    parent: _Order | None
    children: list[_Order]


def test_the_mock_answers_pydantic_schemas_with_values_that_validate() -> None:
    """Nested models, unions, bounds, and recursion, as an OpenAI SDK client sends them."""
    example = schema_example(_Order.model_json_schema())
    order = _Order.model_validate(example)
    assert (len(order.lines), order.first.quantity) == (2, 2)


@pytest.mark.parametrize(
    ("node", "low", "high"),
    [
        ({"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1}, 0, 1),
        ({"type": "number", "exclusiveMinimum": 0, "maximum": 0.5}, 0, 0.5),
        ({"type": "integer", "minimum": 1.5}, 1.5, 3),
        ({"type": "integer", "exclusiveMinimum": 1.5, "maximum": 2}, 1.5, 2),
        ({"type": "integer", "exclusiveMaximum": -2}, -9, -2.5),
        ({"type": "number", "maximum": -3}, -9, -3),
    ],
)
def test_the_mock_picks_numbers_inside_both_bounds(
    node: dict[str, Any], low: float, high: float
) -> None:
    value = schema_example(node)
    assert isinstance(value, int if node["type"] == "integer" else int | float)
    assert low <= value <= high
    assert value not in (node.get("exclusiveMinimum"), node.get("exclusiveMaximum"))


@pytest.mark.parametrize(("max_tokens", "finish_reason"), [(16, "length"), (512, "stop")])
async def test_the_mock_cuts_long_json_at_max_tokens(max_tokens: int, finish_reason: str) -> None:
    fields = [f"field_{index}" for index in range(20)]
    schema = {"type": "object", "properties": {name: {"type": "string"} for name in fields}}
    long_format = ResponseFormat.model_validate(
        {"type": "json_schema", "json_schema": {"name": "long", "schema": schema}}
    )
    response = await MockProviderAdapter("openai").complete(
        "any-model", MESSAGES, max_tokens, response_format=long_format
    )
    assert response.finish_reason == finish_reason
    assert len(response.content) <= max_tokens * 4
    assert response.output_tokens == pytest.approx(len(response.content) / 4, abs=1)


def _object_format(schema: dict[str, Any]) -> ResponseFormat:
    return ResponseFormat.model_validate(
        {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object", **schema}},
        }
    )


def _ref_chain(length: int, *, nested: bool) -> dict[str, Any]:
    """Return a schema whose definitions refer to each other in a chain."""
    definitions: dict[str, Any] = {f"d{length}": {"type": "string"}}
    for index in range(length):
        link = {"$ref": f"#/$defs/d{index + 1}"}
        definitions[f"d{index}"] = {"type": "object", "properties": {"x": link}} if nested else link
    return {"properties": {"x": {"$ref": "#/$defs/d0"}}, "$defs": definitions}


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": {"x": {"type": "array", "minItems": 1000, "items": {"const": "c" * 1024}}}},
        {"properties": {"x": {"type": "array", "minItems": 10**12, "items": {"type": "object"}}}},
        _ref_chain(900, nested=True),
    ],
)
@pytest.mark.parametrize("max_tokens", [512, 10**9])
async def test_the_mock_bounds_large_answers_and_reports_them_as_cut(
    schema: dict[str, Any], max_tokens: int
) -> None:
    response = await MockProviderAdapter("openai").complete(
        "m", MESSAGES, max_tokens, response_format=_object_format(schema)
    )
    assert response.finish_reason == "length"
    assert len(response.content) <= min(max_tokens * 4, 64 * 1024)
    assert response.output_tokens == pytest.approx(len(response.content) / 4, abs=1)
    with pytest.raises(json.JSONDecodeError):
        json.loads(response.content)


@pytest.mark.parametrize(
    ("schema", "refused"),
    [
        (_ref_chain(1_050, nested=False), False),
        (_ref_chain(900, nested=True), False),
        ({"properties": {"x": {"$ref": "#/properties/x"}}}, False),
        ({"properties": {"x": {"type": {"not": "a type"}}}}, True),
        ({"properties": {"x": {"type": "string", "format": ["date"]}}}, True),
    ],
)
async def test_a_client_schema_never_counts_as_a_provider_failure(
    tmp_path: Path, schema: dict[str, Any], refused: bool
) -> None:
    router = _router(tmp_path, {name: MockProviderAdapter(name) for name in PROVIDERS})
    for _ in range(4):
        request = _request(response_format=_object_format(schema))
        if refused:
            with pytest.raises(ProviderRejectedRequestError):
                await router.complete(request)
        else:
            assert "fallback attempt" not in (await router.complete(request)).rationale
    assert all(router.provider_routable(name) for name in PROVIDERS)
    assert (await router.complete(_request())).content.endswith("routed response")
