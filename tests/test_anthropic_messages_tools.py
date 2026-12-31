"""Anthropic Messages tool use on ``/v1/messages`` (offline, mock providers)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import api.main as main
from adapters.base import BaseProviderAdapter
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from api.anthropic_tools import INPUT_JSON_CHUNK_CHARS, input_json_chunks
from cache.response_cache import ResponseCache
from router.analyzer import estimate_prompt_tokens
from router.capability_catalog import ModelCapabilityCatalog
from router.config import RouterSettings
from router.engine import NexusRouter
from router.model_ids import (
    ANTHROPIC_SAFETY_MODEL,
    GEMINI_FLASH_MODEL,
    MOONSHOT_BALANCED_MODEL,
    OPENAI_EVERYDAY_MODEL,
)
from router.schemas import (
    ChatMessage,
    ProviderResponse,
    RouterRequest,
    RouterResponse,
    ToolCall,
    ToolCallFunction,
    ToolConfig,
)
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter
from safety.virtual_keys import KeyRateLimiter, VirtualKeyStore

PROVIDERS = ("openai", "anthropic", "google", "moonshot")
MASTER_KEY = "sk-master-messages-tools-0123456789"
CANARY_CITY = "Atlantis-7731"
WEATHER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "city": {"type": "string", "examples": ["Paris"]},
        "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
    },
    "required": ["city", "unit"],
}
WEATHER_TOOL: dict[str, Any] = {
    "name": "get_weather",
    "description": "Current weather for a city",
    "input_schema": WEATHER_SCHEMA,
}
TIME_TOOL: dict[str, Any] = {"name": "get_time", "input_schema": {"type": "object"}}
QUESTION = {"role": "user", "content": "What's the weather in Paris?"}
# Long enough that ``rule-based`` honors an explicit catalog model.
COMPLEX_PROMPT = (
    "Design a multi-region failover strategy for a payments platform: compare "
    "active-active, active-passive, and pilot-light architectures, analyze cost, "
    "latency, and consistency trade-offs, and recommend one with a phased rollout plan."
)


def _tool_use(call_id: str, city: str = "Paris", name: str = "get_weather") -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {"city": city}}


def _tool_result(
    call_id: str, content: object = '{"temp_c": 18}', **extra: object
) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}


def _loop(*results: dict[str, Any], calls: tuple[str, ...] = ("toolu_1",)) -> list[dict[str, Any]]:
    """Question, an assistant turn calling ``get_weather`` once per id, then ``results``."""
    return [
        QUESTION,
        {"role": "assistant", "content": [_tool_use(call_id) for call_id in calls]},
        {"role": "user", "content": list(results) or [_tool_result(c) for c in calls]},
    ]


class ToolAdapter(MockProviderAdapter):
    """Mock provider that counts calls and can answer tool requests with text plus N calls."""

    def __init__(
        self, provider_name: str, *, calls: int = 0, fail: bool = False, output_tokens: int = 16
    ) -> None:
        super().__init__(provider_name, fail=fail, output_tokens=output_tokens)
        self.calls = 0
        self.seen: list[tuple[list[ChatMessage], ToolConfig | None]] = []
        self._call_count = calls
        self.text = "Let me check."
        self.arguments: str | None = None
        self.finish: str | None = None

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
    ) -> ProviderResponse:
        self.calls += 1
        self.seen.append((messages, tool_config))
        response = await super().complete(model, messages, max_tokens, tool_config)
        if not self._call_count or not response.tool_calls:
            return response
        cities = ["Paris", "Tokyo", "Lima", "Oslo"][: self._call_count]
        calls = [
            ToolCall(
                id=f"call_{model}_{index}",
                function=ToolCallFunction(
                    name="get_weather",
                    arguments=self.arguments or json.dumps({"city": city, "unit": "celsius"}),
                ),
            )
            for index, city in enumerate(cities)
        ]
        update: dict[str, object] = {"content": self.text, "tool_calls": calls}
        if self.finish is not None:
            update["finish_reason"] = self.finish
        return response.model_copy(update=update)


@dataclass
class Gateway:
    """Test client, router, adapters, and the router requests dispatched."""

    client: TestClient
    router: NexusRouter
    adapters: dict[str, ToolAdapter]
    settings: RouterSettings
    ledger: SpendLedger
    dispatched: list[RouterRequest] = field(default_factory=list)

    def create(self, body: dict[str, Any], **headers: str) -> httpx.Response:
        return self.client.post("/v1/messages", json=body, headers=headers)

    @property
    def provider_calls(self) -> int:
        return sum(adapter.calls for adapter in self.adapters.values())


GatewayFactory = Callable[..., Gateway]


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GatewayFactory:
    """Build an isolated nexus over mock providers with tmp state files."""

    def build(
        *,
        calls: int = 0,
        cache: bool = False,
        keys: bool = False,
        capabilities: ModelCapabilityCatalog | None = None,
        output_tokens: int = 16,
        **overrides: object,
    ) -> Gateway:
        fields: dict[str, Any] = {
            "audit_log_path": str(tmp_path / "audit-log.jsonl"),
            "spend_ledger_path": str(tmp_path / "spend-ledger.sqlite3"),
            "idempotency_path": str(tmp_path / "idempotency.sqlite3"),
            "feedback_path": str(tmp_path / "feedback.sqlite3"),
            "virtual_keys_path": str(tmp_path / "virtual-keys.sqlite3"),
        }
        if keys:
            fields |= {"auth_mode": "virtual_keys", "master_key": MASTER_KEY}
        settings = RouterSettings(**(fields | overrides))
        adapters = {
            name: ToolAdapter(name, calls=calls, output_tokens=output_tokens) for name in PROVIDERS
        }
        registry = AdapterRegistry(dict[str, BaseProviderAdapter](adapters))
        router = NexusRouter(settings, registry, capability_catalog=capabilities)
        ledger = SpendLedger(settings.spend_ledger_path)
        gw = Gateway(TestClient(main.app), router, adapters, settings, ledger)
        original = router.complete

        async def spy(request: RouterRequest) -> RouterResponse:
            gw.dispatched.append(request)
            return await original(request)

        def spy_stream(
            request: RouterRequest, *, on_complete: Callable[[RouterResponse], None] | None = None
        ) -> AsyncGenerator[tuple[str, str], None]:
            gw.dispatched.append(request)
            return original_stream(request, on_complete=on_complete)

        original_stream = router.complete_stream
        monkeypatch.setattr(router, "complete", spy)
        monkeypatch.setattr(router, "complete_stream", spy_stream)
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
        )
        store = VirtualKeyStore(settings.virtual_keys_path)
        limiter = KeyRateLimiter()
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
        monkeypatch.setattr(main, "get_router", lambda: router)
        response_cache = ResponseCache(ttl_seconds=60.0, enabled=cache)
        monkeypatch.setattr(main, "get_response_cache", lambda: response_cache)
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_spend_ledger", lambda: ledger)
        monkeypatch.setattr(main, "get_virtual_key_store", lambda: store)
        monkeypatch.setattr(main, "get_key_rate_limiter", lambda: limiter)
        return gw

    return build


def _body(**overrides: object) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "auto",
        "max_tokens": 256,
        "tools": [WEATHER_TOOL],
        "messages": [QUESTION],
    }
    body.update(overrides)
    return body


def _error(response: httpx.Response, status: int, error_type: str) -> str:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == error_type
    return str(body["error"]["message"])


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


# --- Validation: every error is an Anthropic 400 before any provider call ------------------


@pytest.mark.parametrize(
    ("overrides", "prefix"),
    [
        *[
            (
                {"tools": [{"type": tool_type, "name": "server"}]},
                f"tools.0.type: Input tag '{tool_type}' found using 'type' does not match any of "
                f"the expected tags: 'custom'. '{tool_type}' is an Anthropic server tool ({kind})",
            )
            for tool_type, kind in [
                ("web_search_20250305", "web search"),
                ("code_execution_20250825", "code execution"),
                ("computer_20250124", "computer use"),
                ("bash_20250124", "bash"),
                ("text_editor_20250728", "text editor"),
                ("advisor_20260301", "server tool"),
            ]
        ],
        ({"tools": [{"type": 3, "name": "x"}]}, "tools.0.type: Input should be a valid string"),
        ({"tools": [{"input_schema": {"type": "object"}}]}, "tools.0.name: Field required"),
        (
            {"tools": [{"name": "get weather", "input_schema": {"type": "object"}}]},
            "tools.0.name: String should match pattern '^[a-zA-Z0-9_-]{1,64}$'",
        ),
        (
            {"tools": [{"name": "get_weather\n", "input_schema": {"type": "object"}}]},
            "tools.0.name: String should match pattern '^[a-zA-Z0-9_-]{1,64}$'",
        ),
        ({"tools": [{"name": "get_weather"}]}, "tools.0.input_schema: Field required"),
        (
            {"tools": [{"name": "w", "input_schema": {"type": "array"}}]},
            "tools.0.input_schema.type: Input should be 'object'",
        ),
        (
            {"tools": [{"name": "w", "input_schema": "object"}]},
            "tools.0.input_schema: Input should be a valid dictionary",
        ),
        (
            {"tools": [{"name": "w", "description": 7, "input_schema": {"type": "object"}}]},
            "tools.0.description: Input should be a valid string",
        ),
        (
            {"tools": [WEATHER_TOOL | {"strict": True}]},
            "tools.0.strict: `strict` is not supported by nexus /v1/messages",
        ),
        *[
            (
                {"tools": [WEATHER_TOOL | {field: value}]},
                f"tools.0.{field}: `{field}` is not supported by nexus /v1/messages",
            )
            for field, value in [
                ("defer_loading", True),
                ("input_examples", [{"city": "Paris"}]),
                ("allowed_callers", ["code_execution_20250825"]),
            ]
        ],
        (
            {"tools": [WEATHER_TOOL, TIME_TOOL, WEATHER_TOOL]},
            "tools: Tool names must be unique; duplicated: get_weather.",
        ),
        (
            {"tools": [{"name": f"t{i}", "input_schema": {"type": "object"}} for i in range(129)]},
            "tools: nexus accepts at most 128 tools; got 129.",
        ),
        ({"tool_choice": {"name": "get_weather"}}, "tool_choice.type: Field required"),
        (
            {"tool_choice": {"type": "required"}},
            "tool_choice: Input tag 'required' found using 'type' does not match any of the "
            "expected tags: 'auto', 'any', 'tool', 'none'",
        ),
        ({"tool_choice": {"type": "tool"}}, "tool_choice.name: Field required"),
        (
            {"tool_choice": {"type": "tool", "name": "get_time"}},
            "tool_choice.name: tool 'get_time' is not defined in `tools`.",
        ),
        (
            {"tools": [], "tool_choice": {"type": "any"}},
            "tool_choice.type: 'any' requires at least one tool in `tools`",
        ),
        (
            {"tool_choice": {"type": "none", "disable_parallel_tool_use": True}},
            "tool_choice.disable_parallel_tool_use: Extra inputs are not permitted",
        ),
        (
            {"tool_choice": {"type": "auto", "disable_parallel_tool_use": "yes"}},
            "tool_choice.disable_parallel_tool_use: Input should be a valid boolean",
        ),
        ({"max_tokens": 15}, "max_tokens: requests that use tools need at least 16 output"),
    ],
)
def test_invalid_tools_and_tool_choice_are_anthropic_400s(
    gateway: GatewayFactory, overrides: dict[str, Any], prefix: str
) -> None:
    """Tool definitions and ``tool_choice`` are checked like the Anthropic API, before routing."""
    gw = gateway()

    message = _error(gw.create(_body(**overrides)), 400, "invalid_request_error")

    assert message.startswith(prefix), message
    assert gw.dispatched == []
    assert gw.provider_calls == 0


@pytest.mark.parametrize(
    ("messages", "prefix"),
    [
        (
            [
                QUESTION,
                {"role": "assistant", "content": "Sure."},
                {"role": "user", "content": [_tool_result("toolu_9")]},
            ],
            "messages.2.content.0: unexpected `tool_use_id` found in `tool_result` blocks: "
            "toolu_9. Each `tool_result` block must have a corresponding `tool_use` block in the "
            "previous message.",
        ),
        (
            [QUESTION, {"role": "user", "content": [_tool_result("toolu_9")]}],
            "messages.1.content.0: `tool_result` blocks must come before any other content",
        ),
        (
            [
                *_loop(),
                {"role": "assistant", "content": "Sunny."},
                QUESTION | {"content": [_tool_result("toolu_1")]},
            ],
            "messages.4.content.0: unexpected `tool_use_id` found in `tool_result` blocks: toolu_1",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("toolu_1")]}, QUESTION],
            "messages.1: `tool_use` ids were found without `tool_result` blocks immediately "
            "after: toolu_1. Each `tool_use` block must have a corresponding `tool_result` block "
            "in the next message.",
        ),
        (
            _loop(_tool_result("toolu_1"), calls=("toolu_1", "toolu_2")),
            "messages.1: `tool_use` ids were found without `tool_result` blocks immediately "
            "after: toolu_2.",
        ),
        (
            [
                QUESTION,
                {"role": "assistant", "content": [_tool_use("toolu_1")]},
                {"role": "assistant", "content": "More."},
                QUESTION,
            ],
            "messages.1: `tool_use` ids were found without `tool_result` blocks immediately "
            "after: toolu_1.",
        ),
        (
            _loop(_tool_result("toolu_1"), _tool_result("toolu_1")),
            "messages.2.content.1.tool_use_id: `tool_use` 'toolu_1' already has a `tool_result`",
        ),
        (
            _loop(calls=("toolu_1", "toolu_1")),
            "messages.1.content.1.id: `tool_use` ids must be unique within an assistant turn; "
            "'toolu_1' repeats.",
        ),
        (
            _loop({"type": "text", "text": "Here you go."}, _tool_result("toolu_1")),
            "messages.2.content.1: `tool_result` blocks must come before any other content in a "
            "user message.",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [{"type": "tool_use", "name": "w"}]}],
            "messages.1.content.0.id: Field required",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("")]}],
            "messages.1.content.0.id: String should have at least 1 character",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("t1", name="get weather")]}],
            "messages.1.content.0.name: String should match pattern",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("t1", name="get_weather\n")]}],
            "messages.1.content.0.name: String should match pattern",
        ),
        (
            [
                QUESTION,
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "w"}]},
            ],
            "messages.1.content.0.input: Field required",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("t1") | {"input": "Paris"}]}],
            "messages.1.content.0.input: Input should be a valid dictionary",
        ),
        (
            [QUESTION, {"role": "assistant", "content": [_tool_use("t1") | {"origin": "x"}]}],
            "messages.1.content.0.origin: Extra inputs are not permitted",
        ),
        (
            [
                QUESTION,
                {
                    "role": "assistant",
                    "content": [
                        _tool_use("t1")
                        | {"caller": {"type": "code_execution_20250825", "tool_id": "x"}}
                    ],
                },
                QUESTION,
            ],
            "messages.1.content.0.caller: only direct tool calls are routed",
        ),
        (
            [
                QUESTION,
                {"role": "assistant", "content": [_tool_use("t1") | {"toolset_name": "github"}]},
                QUESTION,
            ],
            "messages.1.content.0.toolset_name: MCP toolsets are not supported",
        ),
        (
            _loop(_tool_result("toolu_1", is_error="yes")),
            "messages.2.content.0.is_error: Input should be a valid boolean",
        ),
        (
            _loop(_tool_result("toolu_1", content=7)),
            "messages.2.content.0.content: Input should be a valid string or a list of content",
        ),
        (
            _loop(_tool_result("toolu_1", content=[{"type": "image", "source": {}}])),
            "messages.2.content.0.content.0.type: 'image' content blocks are not supported by "
            "nexus /v1/messages (this endpoint routes text only)",
        ),
        (
            _loop(_tool_result("toolu_1", cache="x")),
            "messages.2.content.0.cache: Extra inputs are not permitted",
        ),
        (
            [{"role": "user", "content": [_tool_use("toolu_1")]}],
            "messages.0.content.0.type: 'tool_use' blocks are only allowed in assistant messages.",
        ),
        (
            [
                QUESTION,
                {"role": "assistant", "content": [_tool_result("toolu_1")]},
                QUESTION,
            ],
            "messages.1.content.0.type: 'tool_result' blocks are only allowed in user messages.",
        ),
        (
            [
                QUESTION,
                {
                    "role": "assistant",
                    "content": [
                        {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search"}
                    ],
                },
                QUESTION,
            ],
            "messages.1.content.0.type: 'server_tool_use' content blocks are not supported by "
            "nexus /v1/messages (server tools are not supported; nexus routes client tools only)",
        ),
        (
            [{"role": "system", "content": "Be brief."}, QUESTION],
            "messages.0.role: a `system` message cannot be the first entry in `messages`",
        ),
        (
            [
                QUESTION,
                {"role": "assistant", "content": [_tool_use("toolu_1")]},
                {"role": "system", "content": "Hurry."},
                {"role": "user", "content": [_tool_result("toolu_1")]},
            ],
            "messages.2.role: a mid-conversation `system` message must immediately follow a "
            "`user` turn and either end `messages` or be followed by an `assistant` turn.",
        ),
        (
            [QUESTION, {"role": "system", "content": "Hurry."}, QUESTION],
            "messages.1.role: a mid-conversation `system` message must immediately follow",
        ),
        (
            [
                QUESTION,
                {"role": "system", "content": [{"type": "tool_addition", "name": "get_weather"}]},
            ],
            "messages.1.content.0.type: 'tool_addition' content blocks are not supported by nexus "
            "/v1/messages (mid-conversation tool changes are not supported",
        ),
    ],
)
def test_tool_blocks_that_do_not_pair_up_are_anthropic_400s(
    gateway: GatewayFactory, messages: list[dict[str, Any]], prefix: str
) -> None:
    """``tool_use`` / ``tool_result`` pairing and ``system`` placement follow the Anthropic API."""
    gw = gateway()

    message = _error(gw.create(_body(messages=messages)), 400, "invalid_request_error")

    assert message.startswith(prefix), message
    assert gw.dispatched == []
    assert gw.provider_calls == 0


def test_sdk_replayed_fields_and_default_valued_tool_fields_are_accepted(
    gateway: GatewayFactory,
) -> None:
    """Fields the Anthropic SDK replays (``caller``, ``toolset_name``, ``citations``) at their
    direct / null values, and tool fields at their defaults, route normally."""
    gw = gateway()
    tool = WEATHER_TOOL | {
        "type": "custom",
        "strict": False,
        "defer_loading": False,
        "input_examples": None,
        "allowed_callers": ["direct"],
        "eager_input_streaming": True,
        "cache_control": {"type": "ephemeral"},
    }
    replayed = _tool_use("toolu_1") | {"caller": {"type": "direct"}, "toolset_name": None}
    messages = [
        QUESTION,
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Checking.", "citations": None}, replayed],
        },
        {"role": "user", "content": [_tool_result("toolu_1", toolset_name=None, is_error=False)]},
    ]

    response = gw.create(_body(tools=[tool], messages=messages))

    assert response.status_code == 200, response.text
    assert response.json()["stop_reason"] == "end_turn"


@pytest.mark.parametrize("tools", [None, []])
def test_tool_blocks_need_tools(gateway: GatewayFactory, tools: list[Any] | None) -> None:
    """Like the Anthropic API, a conversation with tool blocks must define tools."""
    gw = gateway()

    message = _error(gw.create(_body(tools=tools, messages=_loop())), 400, "invalid_request_error")

    assert message == (
        "messages.1.content.0: requests which include `tool_use` or `tool_result` blocks must "
        "define tools."
    )


def test_validation_errors_never_echo_tool_inputs_or_results(gateway: GatewayFactory) -> None:
    """Error messages name indices, ids, and tool names, never inputs or results."""
    gw = gateway()
    secret_input = {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "w",
        "input": {"city": CANARY_CITY},
    }
    bodies = [
        _body(messages=[QUESTION, {"role": "assistant", "content": [secret_input]}, QUESTION]),
        _body(messages=_loop(_tool_result("toolu_9", content=CANARY_CITY))),
        _body(messages=_loop({"type": "text", "text": CANARY_CITY}, _tool_result("toolu_1"))),
    ]
    for body in bodies:
        response = gw.create(body)
        assert response.status_code == 400
        assert CANARY_CITY not in response.text


# --- Round trips through the mock providers -------------------------------------------------


def test_tool_use_round_trip_with_parallel_calls_and_an_error_result(
    gateway: GatewayFactory,
) -> None:
    """Text plus several ``tool_use`` blocks out; ``tool_result`` blocks (one an error) back in."""
    gw = gateway(calls=2)

    first = gw.create(_body(messages=[QUESTION | {"content": COMPLEX_PROMPT}]))

    assert first.status_code == 200, first.text
    message = first.json()
    model = message["model"]
    assert message["stop_reason"] == "tool_use"
    assert message["content"] == [
        {"type": "text", "text": "Let me check."},
        {
            "type": "tool_use",
            "id": f"call_{model}_0",
            "name": "get_weather",
            "input": {"city": "Paris", "unit": "celsius"},
        },
        {
            "type": "tool_use",
            "id": f"call_{model}_1",
            "name": "get_weather",
            "input": {"city": "Tokyo", "unit": "celsius"},
        },
    ]
    assert message["usage"]["output_tokens"] == 16
    tools = gw.dispatched[0].tool_config
    assert tools is not None
    assert [tool.function.model_dump(exclude_none=True) for tool in tools.tools] == [
        {
            "name": "get_weather",
            "description": "Current weather for a city",
            "parameters": WEATHER_SCHEMA,
        }
    ]
    assert (tools.tool_choice, tools.parallel_tool_calls) == (None, None)

    ids = [block["id"] for block in message["content"][1:]]
    second = gw.create(
        _body(
            messages=[
                QUESTION | {"content": COMPLEX_PROMPT},
                {"role": "assistant", "content": message["content"]},
                {
                    "role": "user",
                    "content": [
                        _tool_result(ids[0], content=[{"type": "text", "text": '{"temp_c": 18}'}]),
                        _tool_result(ids[1], content="lookup timed out", is_error=True),
                    ],
                },
            ]
        )
    )

    assert second.status_code == 200, second.text
    answer = second.json()
    assert answer["stop_reason"] == "end_turn"
    assert answer["content"][0]["text"].endswith(
        'answer from tool results: get_weather returned {"temp_c": 18}; get_weather returned '
        "Error: lookup timed out"
    )
    routed = gw.dispatched[1].messages
    assert [message.role for message in routed] == ["user", "assistant", "tool", "tool"]
    assert routed[1].content == "Let me check."
    assert [call.id for call in routed[1].tool_calls or ()] == ids
    assert json.loads((routed[1].tool_calls or [])[1].function.arguments) == {
        "city": "Tokyo",
        "unit": "celsius",
    }
    assert [(m.tool_call_id, m.content) for m in routed[2:]] == [
        (ids[0], '{"temp_c": 18}'),
        (ids[1], "Error: lookup timed out"),
    ]


@pytest.mark.parametrize(
    ("tool_choice", "router_choice", "parallel"),
    [
        ({"type": "auto"}, "auto", None),
        ({"type": "auto", "disable_parallel_tool_use": True}, "auto", False),
        ({"type": "any"}, "required", None),
        ({"type": "any", "disable_parallel_tool_use": False}, "required", None),
        ({"type": "tool", "name": "get_time"}, {"function": {"name": "get_time"}}, None),
        ({"type": "tool", "name": "get_time", "disable_parallel_tool_use": True}, None, False),
        ({"type": "none"}, "none", None),
    ],
)
def test_tool_choice_translates_to_the_router_tool_choice(
    gateway: GatewayFactory, tool_choice: dict[str, Any], router_choice: object, parallel: object
) -> None:
    """``any`` is ``required``, a named tool a named choice, and ``disable_parallel_tool_use``
    is ``parallel_tool_calls: false``."""
    gw = gateway()

    response = gw.create(_body(tools=[WEATHER_TOOL, TIME_TOOL], tool_choice=tool_choice))

    assert response.status_code == 200, response.text
    tools = gw.dispatched[0].tool_config
    assert tools is not None
    choice = tools.tool_choice
    if isinstance(router_choice, dict):
        assert choice is not None and not isinstance(choice, str)
        assert choice.model_dump() == {"type": "function", **router_choice}
    elif router_choice is not None:
        assert choice == router_choice
    assert tools.parallel_tool_calls is parallel
    content = response.json()["content"]
    if tool_choice["type"] == "none":
        assert [block["type"] for block in content] == ["text"]
        assert response.json()["stop_reason"] == "end_turn"
    else:
        called = "get_time" if tool_choice["type"] == "tool" else "get_weather"
        assert [(block["type"], block["name"]) for block in content] == [("tool_use", called)]


def test_any_keeps_calling_after_results_and_auto_answers_from_them(
    gateway: GatewayFactory,
) -> None:
    """With ``any`` the model must call again; with ``auto`` it may answer from the results."""
    gw = gateway()
    loop = _loop()

    forced = gw.create(_body(messages=loop, tool_choice={"type": "any"})).json()
    free = gw.create(_body(messages=loop)).json()

    assert forced["stop_reason"] == "tool_use"
    assert free["stop_reason"] == "end_turn"
    assert "answer from tool results" in free["content"][0]["text"]


def test_mid_conversation_system_messages_are_routed_in_place(gateway: GatewayFactory) -> None:
    """``role: "system"`` after a ``tool_result`` turn (as Claude Code sends) stays in place."""
    gw = gateway()
    reminder = {
        "role": "system",
        "content": [
            {"type": "text", "text": "Answer in one line.", "cache_control": {"type": "ephemeral"}}
        ],
    }

    response = gw.create(_body(system="Be terse.", messages=[*_loop(), reminder]))

    assert response.status_code == 200, response.text
    routed = gw.dispatched[0].messages
    assert [(m.role, m.content) for m in routed if m.role == "system"] == [
        ("system", "Be terse."),
        ("system", "Answer in one line."),
    ]
    assert routed[-1].role == "system"
    assert [m.role for m in routed] == ["system", "user", "assistant", "tool", "system"]
    assert response.json()["stop_reason"] == "end_turn"
    assert response.json()["content"][0]["text"].endswith('get_weather returned {"temp_c": 18}')


def test_stop_sequences_cut_the_text_and_drop_later_tool_calls(gateway: GatewayFactory) -> None:
    """A stop sequence in the text ends the answer, so calls written after it are dropped."""
    gw = gateway(calls=1)

    message = gw.create(_body(stop_sequences=["check"])).json()

    assert message["content"] == [{"type": "text", "text": "Let me "}]
    assert (message["stop_reason"], message["stop_sequence"]) == ("stop_sequence", "check")


def test_a_call_cut_off_at_max_tokens_reports_max_tokens(gateway: GatewayFactory) -> None:
    """A tool call truncated by ``max_tokens`` keeps its block and reports ``max_tokens``."""
    gw = gateway(output_tokens=64)

    message = gw.create(_body(max_tokens=16)).json()

    assert message["stop_reason"] == "max_tokens"
    assert [block["type"] for block in message["content"]] == ["tool_use"]


def test_text_only_requests_keep_their_exact_shape(gateway: GatewayFactory) -> None:
    """Without tools the answer is still one text block with ``end_turn``."""
    gw = gateway()

    message = gw.create(_body(tools=None)).json()

    assert message["content"] == [{"type": "text", "text": f"[{message['model']}] routed response"}]
    assert message["stop_reason"] == "end_turn"
    assert gw.dispatched[0].tool_config is None


# --- Streaming --------------------------------------------------------------------------------


def test_streamed_tool_use_follows_anthropics_event_sequence(gateway: GatewayFactory) -> None:
    """Text keeps index 0, each ``tool_use`` block starts empty and streams ``partial_json``."""
    gw = gateway(calls=2)

    response = gw.create(_body(stream=True))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(response.text)
    assert [name for name, _ in events] == [
        "message_start",
        "content_block_start",
        "ping",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert all(data["type"] == name for name, data in events)
    start = events[0][1]["message"]
    assert (start["content"], start["stop_reason"], start["usage"]["output_tokens"]) == (
        [],
        None,
        0,
    )
    assert "nexus" not in start
    blocks = [data for name, data in events if name == "content_block_start"]
    assert [block["index"] for block in blocks] == [0, 1, 2]
    assert blocks[0]["content_block"] == {"type": "text", "text": ""}
    model = start["model"]
    assert blocks[1]["content_block"] == {
        "type": "tool_use",
        "id": f"call_{model}_0",
        "name": "get_weather",
        "input": {},
    }
    deltas = [data for name, data in events if name == "content_block_delta"]
    assert deltas[0] == {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "Let me check."},
    }
    assert [d["delta"]["type"] for d in deltas[1:]] == ["input_json_delta", "input_json_delta"]
    assert json.loads(deltas[2]["delta"]["partial_json"]) == {"city": "Tokyo", "unit": "celsius"}
    final = events[-2][1]
    assert final["delta"] == {"stop_reason": "tool_use", "stop_sequence": None}
    assert final["usage"]["output_tokens"] == 16
    assert final["nexus"]["request_id"] == gw.dispatched[0].request_id


def test_streamed_partial_json_reassembles_long_inputs(gateway: GatewayFactory) -> None:
    """Long inputs arrive in several fragments that concatenate to the exact input."""
    gw = gateway()
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "default": "src/" + "nested/" * 30 + "main.py"},
            "content": {"type": "string", "default": 'print("héllo")\n' * 12},
        },
        "required": ["path", "content"],
    }

    response = gw.create(_body(stream=True, tools=[{"name": "write_file", "input_schema": schema}]))

    events = _sse_events(response.text)
    fragments = [
        data["delta"]["partial_json"]
        for name, data in events
        if name == "content_block_delta" and data["delta"]["type"] == "input_json_delta"
    ]
    assert len(fragments) > 3
    assert all(len(fragment) <= INPUT_JSON_CHUNK_CHARS + 5 for fragment in fragments)
    assert json.loads("".join(fragments)) == {
        "path": "src/" + "nested/" * 30 + "main.py",
        "content": 'print("héllo")\n' * 12,
    }


def test_input_json_chunks_never_split_an_escape_sequence() -> None:
    """Every fragment boundary lies outside ``\\"``, ``\\n``, and ``\\uXXXX`` escapes."""
    tool_input = {"text": ('a\\"b\n\t\u0001' * 40)}

    chunks = input_json_chunks(tool_input)

    assert json.loads("".join(chunks)) == tool_input
    position = 0
    for chunk in chunks[:-1]:
        position += len(chunk)
        joined = "".join(chunks)
        backslashes = len(joined[:position]) - len(joined[:position].rstrip("\\"))
        assert backslashes % 2 == 0
        assert not any(
            joined[max(0, position - k) : position].startswith("\\u") for k in range(2, 6)
        )


def test_streamed_tool_requests_fail_with_http_errors_before_any_event(
    gateway: GatewayFactory,
) -> None:
    """Routing errors of a streamed tool request are real HTTP errors, never in-stream events."""
    gw = gateway(capabilities=ModelCapabilityCatalog(auto_seed=False))

    response = gw.create(_body(stream=True))

    message = _error(response, 400, "invalid_request_error")
    assert message.startswith("no model in the routing decision supports tool calling")
    assert gw.provider_calls == 0


def test_text_only_streams_are_unchanged(gateway: GatewayFactory) -> None:
    """Requests without tools still stream provider chunks as text deltas."""
    gw = gateway()

    events = _sse_events(gw.create(_body(tools=None, stream=True)).text)

    assert [name for name, _ in events][:3] == ["message_start", "content_block_start", "ping"]
    assert sum(name == "content_block_delta" for name, _ in events) == 3


# --- Routing ------------------------------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
def test_tool_requests_skip_models_without_the_tools_capability(
    gateway: GatewayFactory, stream: bool
) -> None:
    """The capability gate of tool calling applies: non tool-capable models are skipped."""
    gw = gateway()
    gw.router.capability_catalog.upsert(GEMINI_FLASH_MODEL, {"json", "streaming"})

    response = gw.create(_body(stream=stream))

    assert response.status_code == 200, response.text
    if stream:
        events = _sse_events(response.text)
        model, rationale = events[0][1]["message"]["model"], events[-2][1]["nexus"]["rationale"]
    else:
        model, rationale = response.json()["model"], response.json()["nexus"]["rationale"]
    assert model != GEMINI_FLASH_MODEL
    assert f"tool calling skipped {GEMINI_FLASH_MODEL} (no tools capability)" in rationale
    assert gw.provider_calls == 1


def test_tool_requests_without_a_capable_model_are_refused(gateway: GatewayFactory) -> None:
    """No tool-capable model in the decision: Anthropic 400 and no provider traffic."""
    gw = gateway(capabilities=ModelCapabilityCatalog(auto_seed=False))

    message = _error(gw.create(_body()), 400, "invalid_request_error")
    replay = gw.create(_body(messages=_loop()))

    assert "supports tool calling" in message
    assert replay.status_code == 400
    assert gw.provider_calls == 0


@pytest.mark.parametrize(
    "model", [ANTHROPIC_SAFETY_MODEL, OPENAI_EVERYDAY_MODEL, MOONSHOT_BALANCED_MODEL]
)
def test_explicit_model_ids_are_honored_for_tool_requests(
    gateway: GatewayFactory, model: str
) -> None:
    """``model`` keeps its routing-hint semantics: ``rule-based`` honors catalog ids."""
    gw = gateway()

    message = gw.create(
        _body(model=model, messages=[QUESTION | {"content": COMPLEX_PROMPT}])
    ).json()

    assert message["model"] == model
    assert message["nexus"]["rationale"] == "explicit compatible model request honored"
    assert message["stop_reason"] == "tool_use"


# --- Virtual keys, budgets, rate limits, idempotency, cache -------------------------------


def _create_key(gw: Gateway, **fields: object) -> dict[str, Any]:
    response = gw.client.post(
        "/v1/keys", json=fields, headers={"Authorization": f"Bearer {MASTER_KEY}"}
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize("stream", [False, True])
def test_virtual_key_allowlists_apply_to_tool_requests(
    gateway: GatewayFactory, stream: bool
) -> None:
    """A key's model allowlist governs tool requests like any other request."""
    gw = gateway(keys=True)
    secret = _create_key(gw, models=[OPENAI_EVERYDAY_MODEL])["key"]

    denied = gw.create(_body(model=ANTHROPIC_SAFETY_MODEL, stream=stream), **{"x-api-key": secret})
    allowed = gw.create(_body(stream=stream), **{"x-api-key": secret})

    assert "may not use model" in _error(denied, 403, "permission_error")
    assert allowed.status_code == 200, allowed.text
    assert f'"model": "{OPENAI_EVERYDAY_MODEL}"' in allowed.text.replace('":"', '": "')
    assert "tool_use" in allowed.text
    assert [adapter.calls for adapter in gw.adapters.values()] == [1, 0, 0, 0]


@pytest.mark.parametrize("stream", [False, True])
def test_budgets_refuse_tool_requests_with_402(gateway: GatewayFactory, stream: bool) -> None:
    """An exhausted virtual-key budget and the per-user budget cap are 402 ``billing_error``."""
    gw = gateway(keys=True)
    key = _create_key(gw, max_budget_usd=0.01, budget_duration="1h")
    gw.ledger.record(
        request_id="earlier",
        tenant="t",
        provider="openai",
        model=OPENAI_EVERYDAY_MODEL,
        cost_usd=0.01,
        api_key_id=key["id"],
    )

    exhausted = gw.create(_body(stream=stream), **{"x-api-key": key["key"]})
    capped = gateway(budget_cap_usd=0.0)
    over_cap = capped.create(_body(stream=stream, metadata={"user_id": "user-1"}))

    assert "API key budget" in _error(exhausted, 402, "billing_error")
    assert "budget" in _error(over_cap, 402, "billing_error").lower()
    assert gw.provider_calls == 0
    assert capped.provider_calls == 0


def test_rate_limits_apply_to_tool_requests(gateway: GatewayFactory) -> None:
    """The per-key router rate limit answers 429 ``rate_limit_error``."""
    gw = gateway(rate_limit_capacity=1, rate_limit_refill_per_second=0.0001)

    assert gw.create(_body(), **{"x-api-key": "sk-loop"}).status_code == 200
    _error(gw.create(_body(), **{"x-api-key": "sk-loop"}), 429, "rate_limit_error")


def test_idempotent_tool_answers_replay_verbatim(gateway: GatewayFactory) -> None:
    """``Idempotency-Key`` replays the stored ``tool_use`` answer without a provider call."""
    gw = gateway()
    headers = {"Idempotency-Key": "turn-1", "x-api-key": "sk-loop"}

    first = gw.create(_body(), **headers)
    second = gw.create(_body(), **headers)

    assert first.json() == second.json()
    assert first.json()["stop_reason"] == "tool_use"
    assert gw.provider_calls == 1


def test_response_cache_keys_cover_tool_results(gateway: GatewayFactory) -> None:
    """Identical tool turns hit the cache; another tool result is a miss."""
    gw = gateway(cache=True)

    gw.create(_body(messages=_loop()))
    cached = gw.create(_body(messages=_loop()))
    other = gw.create(_body(messages=_loop(_tool_result("toolu_1", content="Cloudy."))))

    assert cached.json()["content"][0]["text"].endswith('get_weather returned {"temp_c": 18}')
    assert other.json()["content"][0]["text"].endswith("get_weather returned Cloudy.")
    assert gw.provider_calls == 2


# --- An agent loop over raw HTTP: spend, audit, logs, and feedback ------------------------------


def test_agent_loop_records_spend_audit_and_feedback_without_tool_payloads(
    gateway: GatewayFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """A full ``tool_use`` -> ``tool_result`` loop with plain httpx calls.

    Spend, audit, and feedback work per turn; audit lines and logs keep tool counts
    and names, never tool inputs or results.
    """
    gw = gateway()
    canary_result = "humidity-canary-5521"
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string", "examples": [CANARY_CITY]}},
        "required": ["city"],
    }
    tools = [{"name": "get_weather", "description": "Weather", "input_schema": schema}]
    conversation: list[dict[str, Any]] = [QUESTION]
    headers = {"x-api-key": "sk-agent-loop", "anthropic-version": "2023-06-01"}
    request_ids: list[str] = []

    for _ in range(4):
        response = gw.client.post(
            "/v1/messages?beta=true",
            json={"model": "auto", "max_tokens": 512, "tools": tools, "messages": conversation},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        message = response.json()
        request_ids.append(message["nexus"]["request_id"])
        conversation.append({"role": "assistant", "content": message["content"]})
        if message["stop_reason"] != "tool_use":
            break
        results = [
            _tool_result(
                block["id"],
                content=json.dumps({"city": block["input"]["city"], "rh": canary_result}),
            )
            for block in message["content"]
            if block["type"] == "tool_use"
        ]
        conversation.append({"role": "user", "content": results})

    assert len(request_ids) == 2
    assert conversation[-1]["content"][0]["text"].endswith(canary_result + '"}')
    audit_text = Path(gw.settings.audit_log_path).read_text()
    records = [json.loads(line) for line in audit_text.splitlines()]
    assert [(r["request_id"], r["tool_count"], r["tool_call_names"]) for r in records] == [
        (request_ids[0], 1, ["get_weather"]),
        (request_ids[1], 1, []),
    ]
    spend, rows = gw.ledger.key_spend(records[0]["api_key_id"])
    assert rows == 2 and spend > 0
    feedback = gw.client.post(
        "/v1/feedback", json={"request_id": request_ids[0], "value": True}, headers=headers
    )
    assert feedback.status_code == 200, feedback.text
    captured = capsys.readouterr()
    for text in (audit_text, captured.out, captured.err):
        assert CANARY_CITY not in text
        assert canary_result not in text
    assert "get_weather" in captured.out + captured.err


# --- count_tokens -------------------------------------------------------------------------------


def test_count_tokens_counts_tools_and_matches_the_routing_estimate(
    gateway: GatewayFactory,
) -> None:
    """``count_tokens`` includes tool definitions and replayed calls, like the router estimate."""
    gw = gateway()

    def count(**overrides: object) -> int:
        body = {"model": "auto", "messages": [QUESTION]} | overrides
        response = gw.client.post("/v1/messages/count_tokens", json=body)
        assert response.status_code == 200, response.text
        return int(response.json()["input_tokens"])

    plain = count()
    with_tools = count(tools=[WEATHER_TOOL])
    loop = count(tools=[WEATHER_TOOL], messages=_loop())
    gw.create(_body(messages=_loop()))

    assert plain < with_tools < loop
    assert loop == estimate_prompt_tokens(gw.dispatched[0].token_estimate_text)
    rejected = gw.client.post(
        "/v1/messages/count_tokens",
        json={
            "model": "auto",
            "messages": [QUESTION],
            "tools": [{"type": "bash_20250124", "name": "bash"}],
        },
    )
    assert "Input tag 'bash_20250124'" in _error(rejected, 400, "invalid_request_error")
    assert gw.provider_calls == 1


# --- NEXUS_MESSAGES_MODEL_MAP ----------------------------------------------------------------


def test_model_map_routes_mapped_ids_like_the_target_model(gateway: GatewayFactory) -> None:
    """A mapped id is treated exactly as if the client had named the target model."""
    gw = gateway(messages_model_map={ANTHROPIC_SAFETY_MODEL: OPENAI_EVERYDAY_MODEL})
    question = QUESTION | {"content": COMPLEX_PROMPT}

    mapped = gw.create(_body(model=ANTHROPIC_SAFETY_MODEL, messages=[question])).json()
    unmapped = gw.create(_body(model=MOONSHOT_BALANCED_MODEL, messages=[question])).json()

    assert mapped["model"] == OPENAI_EVERYDAY_MODEL
    assert mapped["nexus"]["rationale"] == "explicit compatible model request honored"
    assert unmapped["model"] == MOONSHOT_BALANCED_MODEL
    assert [r.requested_model for r in gw.dispatched] == [
        OPENAI_EVERYDAY_MODEL,
        MOONSHOT_BALANCED_MODEL,
    ]


def test_model_map_targets_are_what_key_allowlists_check(gateway: GatewayFactory) -> None:
    """Allowlists see the mapped model, so a key for GPT-6.2 Sol serves Claude Code's ids."""
    gw = gateway(keys=True, messages_model_map={ANTHROPIC_SAFETY_MODEL: OPENAI_EVERYDAY_MODEL})
    sol_key = _create_key(gw, models=[OPENAI_EVERYDAY_MODEL])["key"]
    claude_key = _create_key(gw, models=[ANTHROPIC_SAFETY_MODEL])["key"]
    body = _body(model=ANTHROPIC_SAFETY_MODEL)

    served = gw.create(body, **{"x-api-key": sol_key})
    denied = gw.create(body, **{"x-api-key": claude_key})
    counted = gw.client.post(
        "/v1/messages/count_tokens",
        json={"model": ANTHROPIC_SAFETY_MODEL, "messages": [QUESTION]},
        headers={"x-api-key": claude_key},
    )

    assert served.json()["model"] == OPENAI_EVERYDAY_MODEL
    assert f"may not use model '{OPENAI_EVERYDAY_MODEL}'" in _error(denied, 403, "permission_error")
    _error(counted, 403, "permission_error")


def test_model_map_targets_outside_the_catalog_are_a_500(gateway: GatewayFactory) -> None:
    """A map pointing at an unknown model fails loudly instead of routing somewhere else."""
    gw = gateway(messages_model_map={ANTHROPIC_SAFETY_MODEL: "gpt-unknown"})

    message = _error(gw.create(_body(model=ANTHROPIC_SAFETY_MODEL)), 500, "api_error")

    assert message.startswith(
        f"NEXUS_MESSAGES_MODEL_MAP maps '{ANTHROPIC_SAFETY_MODEL}' to 'gpt-unknown', which is not "
        "in the model catalog"
    )
    assert gw.provider_calls == 0


def test_model_map_setting_is_parsed_from_json_and_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``NEXUS_MESSAGES_MODEL_MAP`` is a JSON object of non-empty ids without chains."""
    monkeypatch.setenv("NEXUS_MESSAGES_MODEL_MAP", '{"claude-haiku-5-5": "gemini-3.8-flash"}')
    assert RouterSettings().messages_model_map == {"claude-haiku-5-5": "gemini-3.8-flash"}
    monkeypatch.delenv("NEXUS_MESSAGES_MODEL_MAP")
    assert RouterSettings().messages_model_map == {}
    for invalid in (
        {"": "gpt-6.2-sol"},
        {"claude-opus-5-5": " "},
        {"claude-opus-5-5": "claude-haiku-5-5", "claude-haiku-5-5": "gpt-6.2-sol"},
        {f"m{i}": "gpt-6.2-sol" for i in range(65)},
    ):
        with pytest.raises(ValueError, match="NEXUS_MESSAGES_MODEL_MAP"):
            RouterSettings(messages_model_map=invalid)


# --- Review round: consecutive turns, turn-local ids, whitespace text, bad arguments ----------


def test_consecutive_same_role_turns_are_combined_like_the_anthropic_api(
    gateway: GatewayFactory,
) -> None:
    """Calls split over consecutive assistant entries and results over consecutive user
    entries pair up, because the Anthropic API combines consecutive turns of one role."""
    gw = gateway()
    split = [
        QUESTION,
        {"role": "assistant", "content": [_tool_use("toolu_1")]},
        {"role": "assistant", "content": [_tool_use("toolu_2", city="Tokyo")]},
        {"role": "user", "content": [_tool_result("toolu_1")]},
        {"role": "user", "content": [_tool_result("toolu_2", content="Rain.")]},
    ]

    response = gw.create(_body(messages=split))

    assert response.status_code == 200, response.text
    routed = gw.dispatched[0].messages
    assert [m.role for m in routed] == ["user", "assistant", "tool", "tool"]
    assert [call.id for call in routed[1].tool_calls or ()] == ["toolu_1", "toolu_2"]
    assert [m.tool_call_id for m in routed[2:]] == ["toolu_1", "toolu_2"]
    late = _loop(_tool_result("toolu_1"), calls=("toolu_1", "toolu_2"))
    late.append({"role": "user", "content": [{"type": "text", "text": "Done?"}]})
    message = _error(gw.create(_body(messages=late)), 400, "invalid_request_error")
    assert message.startswith("messages.1: `tool_use` ids were found without `tool_result` blocks")


def test_tool_use_ids_may_repeat_in_later_turns(gateway: GatewayFactory) -> None:
    """Ids are unique per turn, not per conversation: Kimi numbers calls per answer."""
    gw = gateway()
    again = [
        *_loop(calls=("get_weather:0",)),
        {"role": "assistant", "content": [_tool_use("get_weather:0", city="Tokyo")]},
        {"role": "user", "content": [_tool_result("get_weather:0", content="Rain.")]},
    ]

    response = gw.create(_body(messages=again))

    assert response.status_code == 200, response.text
    routed = gw.dispatched[0].messages
    assert [(m.role, m.tool_call_id) for m in routed[1:]] == [
        ("assistant", None),
        ("tool", "get_weather:0"),
        ("assistant", None),
        ("tool", "get_weather:0"),
    ]


@pytest.mark.parametrize("stream", [False, True])
def test_whitespace_text_beside_calls_is_omitted_so_replays_validate(
    gateway: GatewayFactory, stream: bool
) -> None:
    """A whitespace-only text next to tool calls is dropped; the answer replays unchanged."""
    gw = gateway(calls=1)
    for adapter in gw.adapters.values():
        adapter.text = "\n\n"

    response = gw.create(_body(stream=stream))

    if stream:
        starts = [
            d["content_block"] for n, d in _sse_events(response.text) if n == "content_block_start"
        ]
        content = [{**block, "input": {"city": "Paris", "unit": "celsius"}} for block in starts]
    else:
        content = response.json()["content"]
    assert [block["type"] for block in content] == ["tool_use"]
    replay = gw.create(
        _body(
            messages=[
                QUESTION,
                {"role": "assistant", "content": content},
                {"role": "user", "content": [_tool_result(content[0]["id"])]},
            ]
        )
    )
    assert replay.status_code == 200, replay.text


@pytest.mark.parametrize("stream", [False, True])
def test_completed_calls_with_undecodable_arguments_are_a_502(
    gateway: GatewayFactory, stream: bool
) -> None:
    """A finished call whose arguments are not a JSON object never becomes ``input: {}``."""
    gw = gateway(calls=1, cache=True)
    for adapter in gw.adapters.values():
        adapter.arguments = '{"city": "Pa' + CANARY_CITY

    first = gw.create(_body(stream=stream))
    second = gw.create(_body(stream=stream))

    message = _error(first, 502, "api_error")
    assert "arguments are not a JSON object" in message
    assert CANARY_CITY not in first.text
    assert second.status_code == 502
    assert gw.provider_calls == 2


def test_calls_cut_off_at_max_tokens_keep_an_empty_input(gateway: GatewayFactory) -> None:
    """Only a call truncated by ``max_tokens`` falls back to ``input: {}``."""
    gw = gateway(calls=1)
    for adapter in gw.adapters.values():
        adapter.arguments = '{"city": "Pa'
        adapter.finish = "length"

    message = gw.create(_body()).json()

    assert message["stop_reason"] == "max_tokens"
    assert [(b["type"], b["input"]) for b in message["content"][1:]] == [("tool_use", {})]


def test_tools_with_a_null_type_are_client_tools(gateway: GatewayFactory) -> None:
    """The Anthropic SDK's ``ToolParam.type`` is nullable: ``null`` means a client tool."""
    gw = gateway()

    response = gw.create(_body(tools=[WEATHER_TOOL | {"type": None}]))

    assert response.status_code == 200, response.text
    assert response.json()["stop_reason"] == "tool_use"


def test_long_runs_of_system_messages_are_checked_in_linear_time(gateway: GatewayFactory) -> None:
    """Placement checks run before authentication, so a long run of ``system`` messages must
    not cost quadratic time (40,000 took about 8 s with per-message rescans)."""
    gw = gateway()
    run = [{"role": "system", "content": "Be brief."}] * 40_000
    body = _body(tools=None, messages=[QUESTION, *run, {"role": "assistant", "content": "Sure"}])

    started = time.perf_counter()
    response = gw.create(body)
    elapsed = time.perf_counter() - started

    assert "the final message must have role 'user'" in _error(
        response, 400, "invalid_request_error"
    )
    assert elapsed < 2.0, f"validation took {elapsed:.2f}s"


# --- Post-merge review of #371: content lists, PII, arguments, cache, cost, mock -----------------


@pytest.mark.parametrize("member", ["", "Paris?"])
def test_strings_inside_content_block_lists_are_a_400(gateway: GatewayFactory, member: str) -> None:
    """A content list holds block objects; a bare string member is refused, as before."""
    gw = gateway()

    message = _error(
        gw.create(_body(messages=[{"role": "user", "content": [member]}])),
        400,
        "invalid_request_error",
    )

    assert message == "messages.0.content.0: Input should be a valid content block object"
    assert gw.provider_calls == 0


def test_error_results_with_json_are_pii_scrubbed_leaf_by_leaf(gateway: GatewayFactory) -> None:
    """``is_error`` must not hide a JSON result from the scrubber: JSON-escaped PII is redacted."""
    gw = gateway(enable_pii_scrubbing=True)
    escaped = '{"email": "alice\\u0040example.com"}'

    response = gw.create(
        _body(messages=_loop(_tool_result("toolu_1", content=escaped, is_error=True)))
    )

    assert response.status_code == 200, response.text
    [(sent, _)] = [seen for adapter in gw.adapters.values() for seen in adapter.seen]
    assert sent[-1].role == "tool"
    assert sent[-1].content == 'Error: {"email": "[REDACTED_EMAIL]"}'


@pytest.mark.parametrize("arguments", ['{"city": NaN}', '{"city": 1e999}', '{"city": -Infinity}'])
@pytest.mark.parametrize("stream", [False, True])
def test_non_finite_tool_arguments_are_a_502(
    gateway: GatewayFactory, arguments: str, stream: bool
) -> None:
    """``NaN`` / ``Infinity`` / overflowing numbers are not JSON: never a ``tool_use`` input."""
    gw = gateway(calls=1)
    for adapter in gw.adapters.values():
        adapter.arguments = arguments

    response = gw.create(_body(stream=stream))

    assert "arguments are not a JSON object" in _error(response, 502, "api_error")


def test_non_finite_arguments_of_a_truncated_call_become_an_empty_input(
    gateway: GatewayFactory,
) -> None:
    """A call cut off at ``max_tokens`` still renders, with ``{}`` for non-finite arguments."""
    gw = gateway(calls=1)
    for adapter in gw.adapters.values():
        adapter.arguments = '{"city": NaN}'
        adapter.finish = "length"

    response = gw.create(_body())

    assert response.status_code == 200, response.text
    assert [(b["type"], b["input"]) for b in response.json()["content"][1:]] == [("tool_use", {})]
    assert response.json()["stop_reason"] == "max_tokens"


def test_replayed_tool_use_inputs_with_non_finite_numbers_are_a_400(
    gateway: GatewayFactory,
) -> None:
    """``NaN`` in a replayed ``input`` is not JSON, so it is refused before any provider sees it."""
    gw = gateway()
    nan_use = _tool_use("toolu_1") | {"input": {"city": float("nan")}}
    messages = [QUESTION, {"role": "assistant", "content": [nan_use]}, *_loop()[2:]]

    raw = json.dumps(_body(messages=messages))  # httpx's encoder refuses NaN; Python's emits it
    assert "NaN" in raw

    response = gw.client.post(
        "/v1/messages", content=raw, headers={"content-type": "application/json"}
    )

    message = _error(response, 400, "invalid_request_error")
    assert message.startswith("messages.1.content.0.input: ")
    assert gw.provider_calls == 0


def test_messages_ignore_cached_answers_they_cannot_render(gateway: GatewayFactory) -> None:
    """A chat completion may cache a call with broken arguments under the same key; the
    equivalent Messages request treats that entry as a miss and routes again."""
    gw = gateway(calls=1, cache=True)
    headers = {"Authorization": "Bearer sk-shared-cache"}
    chat_tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": WEATHER_TOOL["description"],
            "parameters": WEATHER_SCHEMA,
        },
    }
    for adapter in gw.adapters.values():
        adapter.arguments = '{"city": "Pa'
    chat = gw.client.post(
        "/v1/chat/completions",
        json={"model": "auto", "max_tokens": 256, "messages": [QUESTION], "tools": [chat_tool]},
        headers=headers,
    )
    assert chat.status_code == 200, chat.text
    for adapter in gw.adapters.values():
        adapter.arguments = None

    message = gw.create(_body(), **headers)

    assert message.status_code == 200, message.text
    assert message.json()["stop_reason"] == "tool_use"
    assert gw.provider_calls == 2


def test_many_tool_use_ids_in_one_turn_are_checked_in_linear_time(
    gateway: GatewayFactory,
) -> None:
    """Duplicate-id checks run before authentication; 25,000 calls in one turn took about
    6 s with a scan of the earlier calls per call."""
    gw = gateway()
    calls = [_tool_use(f"toolu_{index}") for index in range(25_000)]
    body = _body(messages=[QUESTION, {"role": "assistant", "content": calls}])

    started = time.perf_counter()
    response = gw.create(body)
    elapsed = time.perf_counter() - started

    assert "the final message must have role 'user'" in _error(
        response, 400, "invalid_request_error"
    )
    assert elapsed < 2.0, f"validation took {elapsed:.2f}s"


def test_mock_answers_tool_results_followed_by_text_in_the_same_user_turn(
    gateway: GatewayFactory,
) -> None:
    """A user turn with ``tool_result`` blocks and then text (and a reminder after it) still
    lets the mock answer from the results instead of calling the tool again."""
    gw = gateway()
    turn = [_tool_result("toolu_1"), {"type": "text", "text": "Thanks, summarize it."}]
    reminder = {"role": "system", "content": "Answer briefly."}

    plain = gw.create(_body(messages=_loop(*turn))).json()
    reminded = gw.create(_body(messages=[*_loop(*turn), reminder])).json()

    for message in (plain, reminded):
        assert message["stop_reason"] == "end_turn", message
        assert message["content"][0]["text"].endswith('get_weather returned {"temp_c": 18}')


def test_multi_block_error_results_are_pii_scrubbed(gateway: GatewayFactory) -> None:
    """Several text blocks are joined, so an escaped email inside one of them is caught as text."""
    gw = gateway(enable_pii_scrubbing=True)
    blocks = [
        {"type": "text", "text": '{"email": "alice\\u0040example.com"}'},
        {"type": "text", "text": "see logs"},
    ]

    response = gw.create(
        _body(messages=_loop(_tool_result("toolu_1", content=blocks, is_error=True)))
    )

    assert response.status_code == 200, response.text
    [(sent, _)] = [seen for adapter in gw.adapters.values() for seen in adapter.seen]
    assert sent[-1].content == 'Error: {"email": "[REDACTED_EMAIL]"}\nsee logs'


def test_cached_answers_cut_by_a_stop_sequence_are_served(gateway: GatewayFactory) -> None:
    """A cached call with broken arguments is still servable when a stop sequence cuts the text
    before it, because that answer renders without the call."""
    gw = gateway(calls=1, cache=True)
    headers = {"Authorization": "Bearer sk-shared-cache"}
    chat_tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": WEATHER_TOOL["description"],
            "parameters": WEATHER_SCHEMA,
        },
    }
    for adapter in gw.adapters.values():
        adapter.arguments = '{"city": "Pa'
    chat = gw.client.post(
        "/v1/chat/completions",
        json={"model": "auto", "max_tokens": 256, "messages": [QUESTION], "tools": [chat_tool]},
        headers=headers,
    )
    assert chat.status_code == 200, chat.text

    message = gw.create(_body(stop_sequences=["check"]), **headers)

    assert message.status_code == 200, message.text
    assert message.json()["content"] == [{"type": "text", "text": "Let me "}]
    assert message.json()["stop_reason"] == "stop_sequence"
    assert gw.provider_calls == 1
