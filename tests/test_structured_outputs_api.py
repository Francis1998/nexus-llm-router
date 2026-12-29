"""API tests for ``response_format`` on POST /v1/chat/completions (offline, mock providers)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response

import api.main as main
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings
from router.engine import NexusRouter
from router.model_ids import ANTHROPIC_FAST_MODEL, ANTHROPIC_SAFETY_MODEL, OPENAI_BALANCED_MODEL
from router.prompt_registry import PromptRegistry
from router.response_format import (
    MAX_RESPONSE_FORMAT_BYTES,
    MAX_SCHEMA_DEPTH,
    ResponseFormat,
)
from router.schemas import ChatMessage, ProviderResponse, ToolConfig
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.tenant_rate_limiter import TenantRateLimiter

PROVIDERS = ("openai", "anthropic", "google", "moonshot")
QUESTION = {"role": "user", "content": "Extract the contact as JSON: Ada, a VIP."}
JSON_OBJECT = {"type": "json_object"}
CONTACT = {"name": "mock-name", "vip": True}


def _schema_format(*names: str, **overrides: object) -> dict[str, Any]:
    kinds = {"name": {"type": "string"}, "vip": {"type": "boolean"}}
    names = names or ("name", "vip")
    schema = {
        "type": "object",
        "properties": {name: kinds[name] for name in names},
        "required": list(names),
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "json_schema": {"name": "contact", "strict": True, "schema": schema, **overrides},
    }


class RecordingAdapter(MockProviderAdapter):
    """Mock provider that records the ``response_format`` of every call."""

    def __init__(self, provider_name: str) -> None:
        super().__init__(provider_name)
        self.formats: list[ResponseFormat | None] = []

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        self.formats.append(response_format)
        return await super().complete(model, messages, max_tokens, tool_config, response_format)


class Gateway:
    """Test client over recording mock providers."""

    def __init__(self, client: TestClient, adapters: dict[str, RecordingAdapter]) -> None:
        self.client = client
        self._adapters = adapters

    @property
    def formats(self) -> list[ResponseFormat | None]:
        """Formats of every provider call so far."""
        return [seen for adapter in self._adapters.values() for seen in adapter.formats]

    def chat(self, headers: dict[str, str] | None = None, **body: object) -> Response:
        payload = {"messages": [QUESTION], **body}
        return self.client.post("/v1/chat/completions", json=payload, headers=headers)


GatewayFactory = Callable[..., Gateway]


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GatewayFactory:
    """Build the app over recording mock providers with private state files."""

    def _build(*, cache: bool = False, **settings_fields: object) -> Gateway:
        settings = RouterSettings(
            _env_file=None,
            response_cache_enabled=cache,
            audit_log_path=str(tmp_path / "audit-log.jsonl"),
            spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
            idempotency_path=str(tmp_path / "idempotency.sqlite3"),
            feedback_path=str(tmp_path / "feedback.sqlite3"),
            **settings_fields,
        )
        adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
        router = NexusRouter(settings, AdapterRegistry(dict(adapters)))
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=1000, refill_per_second=1.0),
        )
        response_cache = ResponseCache(enabled=cache)
        prompts = PromptRegistry(str(tmp_path / "prompts.sqlite3"))
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_router", lambda: router)
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_response_cache", lambda: response_cache)
        monkeypatch.setattr(main, "get_prompt_registry", lambda: prompts)
        return Gateway(TestClient(main.app, raise_server_exceptions=False), adapters)

    return _build


def _content(response: Response) -> str:
    assert response.status_code == 200, response.text
    content = response.json()["choices"][0]["message"]["content"]
    assert isinstance(content, str)
    return content


def test_a_schema_request_is_answered_with_json_that_fits_the_schema(
    gateway: GatewayFactory,
) -> None:
    gw = gateway()
    response = gw.chat(response_format=_schema_format())
    assert json.loads(_content(response)) == CONTACT
    assert response.json()["choices"][0]["finish_reason"] == "stop"
    [seen] = gw.formats
    assert seen is not None and seen.to_openai() == _schema_format()


def test_json_object_is_answered_with_a_json_object(gateway: GatewayFactory) -> None:
    assert isinstance(json.loads(_content(gateway().chat(response_format=JSON_OBJECT))), dict)


@pytest.mark.parametrize("fields", [{}, {"response_format": None}, {"response_format": "text"}])
def test_text_requests_reach_the_provider_without_a_format(
    gateway: GatewayFactory, fields: dict[str, Any]
) -> None:
    if fields.get("response_format") == "text":
        fields = {"response_format": {"type": "text"}}
    gw = gateway()
    assert _content(gw.chat(**fields)).endswith("routed response")
    assert gw.formats == [None]


def _nested_schema(depth: int) -> dict[str, Any]:
    """Return an object schema with exactly ``depth`` nested objects."""
    node: dict[str, Any] = {}
    for _ in range(depth - 1):
        node = {"not": node}
    return {"type": "object", **node}


def _sized_format(size: int) -> dict[str, Any]:
    """Return a format that takes exactly ``size`` bytes as compact JSON."""
    body = _schema_format(description="")
    padding = size - len(json.dumps(body, separators=(",", ":")))
    body["json_schema"]["description"] = "d" * padding
    return body


@pytest.mark.parametrize(
    ("response_format", "path"),
    [
        ({"type": "yaml"}, "response_format.type"),
        ({}, "response_format.type"),
        ("json_object", "response_format"),
        ({"type": "json_schema"}, "response_format"),
        ({**_schema_format(), "type": "json_object"}, "response_format"),
        # LiteLLM's docs show ``strict`` here; accepting it would silently drop it.
        ({**_schema_format(), "strict": True}, "response_format.strict"),
        (_schema_format(name=""), "response_format.json_schema.name"),
        (_schema_format(name="n" * 65), "response_format.json_schema.name"),
        (_schema_format(name="contact card"), "response_format.json_schema.name"),
        (_schema_format(name="contact\n"), "response_format.json_schema.name"),
        (_schema_format(strict="yes"), "response_format.json_schema.strict"),
        (_schema_format(extra=1), "response_format.json_schema.extra"),
        (_schema_format(schema=None), "response_format.json_schema.schema"),
        (_schema_format(schema=[]), "response_format.json_schema.schema"),
        (_schema_format(schema={}), "response_format.json_schema"),
        (_schema_format(schema={"type": "array"}), "response_format.json_schema"),
        (
            _schema_format(schema=_nested_schema(MAX_SCHEMA_DEPTH + 1)),
            "response_format.json_schema",
        ),
        (_sized_format(MAX_RESPONSE_FORMAT_BYTES + 1), "response_format"),
    ],
)
def test_invalid_formats_are_openai_style_400s_before_any_provider_call(
    gateway: GatewayFactory, response_format: object, path: str
) -> None:
    gw = gateway()
    response = gw.chat(response_format=response_format)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert (error["type"], error["code"], error["param"]) == (
        "invalid_request_error",
        "invalid_value",
        "response_format",
    )
    assert error["message"].startswith(f"Invalid value for '{path}': ")
    assert len(error["message"]) < 400
    assert gw.formats == []


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-1e999"])
def test_numbers_json_cannot_represent_are_refused(gateway: GatewayFactory, number: str) -> None:
    """Python's parser accepts them, but the provider request could not be encoded."""
    gw = gateway()
    body = {"messages": [QUESTION], "response_format": _schema_format()}
    text = json.dumps(body).replace('"boolean"', f'"number", "minimum": {number}')
    response = gw.client.post(
        "/v1/chat/completions", content=text, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["param"] == "response_format"
    assert gw.formats == []


@pytest.mark.parametrize(
    "response_format",
    [
        _sized_format(MAX_RESPONSE_FORMAT_BYTES),
        _schema_format(schema=_nested_schema(MAX_SCHEMA_DEPTH)),
    ],
)
def test_formats_at_the_limits_are_accepted(
    gateway: GatewayFactory, response_format: dict[str, Any]
) -> None:
    assert gateway().chat(response_format=response_format).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_json_object_needs_a_message_that_mentions_json(
    gateway: GatewayFactory, stream: bool
) -> None:
    """OpenAI refuses such a request, so it must not depend on the routed provider."""
    gw = gateway()
    messages = [{"role": "user", "content": "Extract the contact."}]
    refused = gw.chat(messages=messages, response_format=JSON_OBJECT, stream=stream)
    assert refused.status_code == 400
    assert refused.json()["error"]["param"] == "messages"
    assert gw.formats == []
    assert gw.chat(messages=messages, response_format=_schema_format()).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_a_group_without_json_object_support_gets_a_400_and_frees_its_idempotency_key(
    gateway: GatewayFactory, stream: bool
) -> None:
    gw = gateway(model_groups={"claude": [ANTHROPIC_SAFETY_MODEL, ANTHROPIC_FAST_MODEL]})
    request = {"model": "group:claude", "stream": stream}
    headers = {"Idempotency-Key": "retry-1"}
    for _ in range(2):
        refused = gw.chat(headers, response_format=JSON_OBJECT, **request)
        assert refused.status_code == 400, refused.text
        error = refused.json()["error"]
        assert (error["code"], error["param"]) == ("response_format_unsupported", "response_format")
    assert gw.formats == []
    assert gw.chat(response_format=_schema_format(), **request).status_code == 200


def test_a_mixed_group_serves_json_object_from_the_member_that_supports_it(
    gateway: GatewayFactory,
) -> None:
    gw = gateway(model_groups={"mixed": [ANTHROPIC_SAFETY_MODEL, OPENAI_BALANCED_MODEL]})
    router = gw.chat(model="group:mixed", response_format=JSON_OBJECT).json()["router"]
    assert router["model_used"] == OPENAI_BALANCED_MODEL
    assert f"response_format json_object skipped {ANTHROPIC_SAFETY_MODEL}" in router["rationale"]


def test_a_streamed_schema_request_sends_the_whole_document_in_one_delta(
    gateway: GatewayFactory,
) -> None:
    response = gateway().chat(response_format=_schema_format(), stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [line.removeprefix("data: ") for line in response.text.splitlines() if line]
    assert frames.pop() == "[DONE]"
    choices = [json.loads(frame)["choices"][0] for frame in frames]
    texts = [choice["delta"]["content"] for choice in choices if "content" in choice["delta"]]
    assert [json.loads(text) for text in texts] == [CONTACT]
    assert choices[-1]["finish_reason"] == "stop"


def test_with_tools_the_model_may_call_first_and_then_answers_in_the_format(
    gateway: GatewayFactory,
) -> None:
    gw = gateway()
    tool = {"type": "function", "function": {"name": "lookup"}}
    request = {"tools": [tool], "response_format": _schema_format()}
    first = gw.chat(**request).json()["choices"][0]
    assert (first["finish_reason"], first["message"]["content"]) == ("tool_calls", None)
    [call] = first["message"]["tool_calls"]
    result = {"role": "tool", "tool_call_id": call["id"], "content": "{}"}
    second = gw.chat(messages=[QUESTION, first["message"], result], **request)
    assert json.loads(_content(second)) == CONTACT
    assert [seen is not None for seen in gw.formats] == [True, True]


def test_a_registered_prompt_is_answered_in_the_requested_format(gateway: GatewayFactory) -> None:
    """The rendered template counts for the JSON-instruction check, too."""
    gw = gateway()
    created = gw.client.post(
        "/v1/prompts",
        json={
            "id": "extract",
            "messages": [{"role": "user", "content": "Answer in JSON. Contact: {{contact}}"}],
        },
    )
    assert created.status_code == 201, created.text
    request = {"messages": [], "prompt_id": "extract", "prompt_variables": {"contact": "Ada"}}
    answer = gw.chat(response_format=_schema_format(), **request)
    assert json.loads(_content(answer)) == CONTACT
    assert answer.headers["X-Nexus-Prompt-Id"] == "extract"
    assert isinstance(json.loads(_content(gw.chat(response_format=JSON_OBJECT, **request))), dict)


def test_the_response_cache_never_mixes_formats(gateway: GatewayFactory) -> None:
    gw = gateway(cache=True)
    formats = [
        {"type": "text"},
        JSON_OBJECT,
        _schema_format(),
        _schema_format("name"),
        _schema_format("vip", "name"),
        _schema_format(strict=False),
    ]
    first = [_content(gw.chat(response_format=value)) for value in formats]
    assert len(gw.formats) == len(formats)
    assert [_content(gw.chat(response_format=value)) for value in formats] == first
    assert len(gw.formats) == len(formats), "repeats must be served from the cache"
    assert json.loads(first[3]) == {"name": "mock-name"}


def test_an_idempotency_key_never_replays_another_format(gateway: GatewayFactory) -> None:
    gw = gateway()
    headers = {"Idempotency-Key": "order-1"}
    text = _content(gw.chat(headers))
    document = _content(gw.chat(headers, response_format=_schema_format()))
    assert json.loads(document) == CONTACT
    assert _content(gw.chat(headers, response_format={"type": "text"})) == text
    assert _content(gw.chat(headers, response_format=_schema_format())) == document
    assert len(gw.formats) == 2


def test_a_length_finish_passes_the_cut_json_through(gateway: GatewayFactory) -> None:
    gw = gateway()
    response = gw.chat(response_format=_schema_format(), max_tokens=2)
    assert response.json()["choices"][0]["finish_reason"] == "length"
    with pytest.raises(json.JSONDecodeError):
        json.loads(_content(response))
    assert len(gw.formats) == 1, "the gateway must not retry"


@pytest.mark.parametrize("stream", [False, True])
def test_a_refusal_reaches_the_client_as_refusal_with_null_content(
    gateway: GatewayFactory, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """The OpenAI SDK's ``parse()`` would otherwise read the refusal as JSON."""
    refusal = "I can't help with that."

    async def refuse(*args: object, **kwargs: object) -> ProviderResponse:
        return ProviderResponse(
            content="", refusal=refusal, model="m", input_tokens=1, output_tokens=1, cost_usd=0.0
        )

    monkeypatch.setattr(RecordingAdapter, "complete", refuse)
    response = gateway(cache=True).chat(response_format=_schema_format(), stream=stream)
    assert response.status_code == 200, response.text
    if stream:
        first = json.loads(response.text.split("\n\n")[0].removeprefix("data: "))
        message = first["choices"][0]["delta"]
    else:
        message = response.json()["choices"][0]["message"]
    assert message == {"role": "assistant", "content": None, "refusal": refusal}


def test_answers_without_a_refusal_keep_their_message_shape(gateway: GatewayFactory) -> None:
    for fields in ({}, {"response_format": _schema_format()}):
        message = gateway().chat(**fields).json()["choices"][0]["message"]
        assert set(message) == {"role", "content"}
