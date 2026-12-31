"""Guardrails on live traffic: chat, Responses, Messages, and embeddings requests."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

import api.main as main
import safety.guardrails as guardrails
from adapters.base import ProviderEmbeddings, ProviderError
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings
from router.engine import NexusRouter
from router.prompt_registry import PromptRegistry
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolCall, ToolCallFunction, ToolConfig
from safety.gateway_guards import GatewayGuardService
from safety.guardrails import Guardrails, parse_guardrails
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter

SECRET = "ghp_" + "a1B2" * 9
LEAK = "It is Project Falcon, due in May."
CLEAN = "It is due in May."
INPUT_BLOCK = {"name": "no-keys", "stage": "input", "check": "secrets", "action": "block"}
OUTPUT_BLOCK = {
    "name": "codenames",
    "stage": "output",
    "check": "deny_patterns",
    "action": "block",
    "literals": ["project falcon"],
}
TOOL = {
    "name": "lookup",
    "description": "Look up a project.",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
}
CHAT, RESPONSES, MESSAGES = "/v1/chat/completions", "/v1/responses", "/v1/messages"
APIS = (CHAT, RESPONSES, MESSAGES)


class Provider(MockProviderAdapter):
    """A provider that gives a scripted answer in small chunks and counts its calls."""

    def __init__(self) -> None:
        super().__init__("openai")
        self.answer = CLEAN
        self.arguments: str | None = None
        self.call_id = "call_1"
        self.refusal: str | None = None
        self.fail_after: int | None = None
        self.calls = 0

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        self.calls += 1
        return self._response(model)

    async def stream(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> AsyncIterator[str | ProviderResponse]:
        self.calls += 1
        for start in range(0, len(self.answer), 4):
            if self.fail_after is not None and start >= self.fail_after:
                raise ProviderError("connection reset")
            yield self.answer[start : start + 4]
        yield self._response(model)

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        self.calls += 1
        return await super().embed(model, texts, dimensions)

    def _response(self, model: str) -> ProviderResponse:
        calls = []
        if self.arguments is not None:
            function = ToolCallFunction(name="lookup", arguments=self.arguments)
            calls = [ToolCall(id=self.call_id, function=function)]
        return ProviderResponse(
            content="" if calls or self.refusal else self.answer,
            model=model,
            input_tokens=10,
            output_tokens=10,
            cost_usd=0.01,
            tool_calls=calls,
            refusal=self.refusal,
            finish_reason="tool_calls" if calls else "stop",
        )


@dataclass
class Gateway:
    """Client, provider, and stores of one test gateway."""

    client: TestClient
    provider: Provider
    ledger: SpendLedger
    audit_path: Path
    rules: list[Guardrails | None] = field(default_factory=lambda: [None])

    def use(self, *entries: dict[str, Any]) -> None:
        """Replace the active rules, as a restart with another file would."""
        self.rules[0] = parse_guardrails(json.dumps({"guardrails": entries}).encode())

    def ask(
        self, api: str, text: str = "When?", headers: dict[str, str] | None = None, **fields: object
    ) -> httpx.Response:
        body: dict[str, Any] = {"model": "gpt-6.2-sol"}
        if api == RESPONSES:
            body["input"] = text
        else:
            body |= {"messages": [{"role": "user", "content": text}], "max_tokens": 64}
        response: httpx.Response = self.client.post(api, json=body | fields, headers=headers or {})
        return response

    def audit(self) -> list[dict[str, Any]]:
        """Return the guardrail events of the audit log."""
        if not self.audit_path.exists():
            return []
        lines = [json.loads(line) for line in self.audit_path.read_text().splitlines()]
        return [line for line in lines if line.get("record_type") == "guardrail"]

    @property
    def spend(self) -> float:
        return self.ledger.summary().total_cost_usd


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Gateway:
    settings = RouterSettings(
        audit_log_path=str(tmp_path / "audit.jsonl"),
        spend_ledger_path=str(tmp_path / "spend.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        prompts_path=str(tmp_path / "prompts.sqlite3"),
    )
    provider = Provider()
    registry = AdapterRegistry(
        dict.fromkeys(("openai", "anthropic", "google", "moonshot"), provider)
    )
    router = NexusRouter(settings, registry)
    guards = GatewayGuardService(
        idempotency_store=IdempotencyStore(settings.idempotency_path),
        tenant_rate_limiter=TenantRateLimiter(capacity=100, refill_per_second=1.0),
    )
    cache = ResponseCache(ttl_seconds=60.0)
    prompts = PromptRegistry(settings.prompts_path)
    result = Gateway(
        TestClient(main.app),
        provider,
        SpendLedger(settings.spend_ledger_path),
        Path(settings.audit_log_path),
    )
    replacements: dict[str, Callable[[], object]] = {
        "get_settings": lambda: settings,
        "get_router": lambda: router,
        "get_response_cache": lambda: cache,
        "get_gateway_guards": lambda: guards,
        "get_prompt_registry": lambda: prompts,
        "get_guardrails": lambda: result.rules[0],
    }
    for name, replacement in replacements.items():
        monkeypatch.setattr(main, name, replacement)
    return result


def error_message(api: str, response: httpx.Response) -> str:
    """Return the message of a guardrail 400 after checking the API's own error shape."""
    assert response.status_code == 400, response.text
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    error = body["error"]
    assert error["type"] == "invalid_request_error"
    if api == MESSAGES:
        assert body["type"] == "error"
    else:
        assert error["code"] == "guardrail_blocked"
    message: str = error["message"]
    return message


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", APIS)
def test_blocked_input_never_reaches_a_provider(gateway: Gateway, api: str, stream: bool) -> None:
    gateway.use(INPUT_BLOCK)
    response = gateway.ask(api, f"Use {SECRET} please", stream=stream)
    assert error_message(api, response) == "Request blocked by guardrail 'no-keys'."
    assert SECRET not in response.text
    assert (gateway.provider.calls, gateway.spend) == (0, 0.0)
    (event,) = gateway.audit()
    assert event["rule"] == "no-keys"
    assert (event["stage"], event["action"], event["endpoint"]) == ("input", "block", api)
    assert event["detail"] == ["github_token"]
    assert SECRET not in gateway.audit_path.read_text()
    assert gateway.ask(api, stream=stream).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", APIS)
def test_blocked_output_sends_nothing_but_is_paid_for(
    gateway: Gateway, api: str, stream: bool
) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.answer = LEAK
    response = gateway.ask(api, stream=stream)
    assert error_message(api, response) == "Response blocked by guardrail 'codenames'."
    assert "Falcon" not in response.text and "It is" not in response.text
    assert gateway.provider.calls == 1
    assert gateway.spend > 0
    (event,) = gateway.audit()
    assert event["detail"] == ["literals[0]"]
    records = [json.loads(line) for line in gateway.audit_path.read_text().splitlines()]
    assert event["request_id"] == next(r["request_id"] for r in records if "chosen_model" in r)


@pytest.mark.parametrize("api", APIS)
def test_checked_stream_keeps_the_api_event_format(gateway: Gateway, api: str) -> None:
    def shape(text: str) -> list[str]:
        events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
        kinds = [str(event.get("type") or event["object"]) for event in events]
        return list(dict.fromkeys(kinds))

    plain = gateway.ask(api, stream=True)
    gateway.use(OUTPUT_BLOCK)
    checked = gateway.ask(api, stream=True)
    assert checked.status_code == 200
    assert checked.headers["content-type"] == plain.headers["content-type"]
    assert shape(checked.text) == shape(plain.text)
    assert checked.text.count("delta") < plain.text.count("delta")  # one chunk, not many
    assert CLEAN in checked.text


@pytest.mark.parametrize("api", APIS)
def test_stream_that_breaks_while_it_is_checked_is_an_http_error(
    gateway: Gateway, api: str
) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.fail_after = 8
    response = gateway.ask(api, stream=True)
    assert response.status_code == 503
    assert "It is" not in response.text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", APIS)
def test_observe_records_hits_and_changes_nothing_for_the_client(
    gateway: Gateway, api: str, stream: bool
) -> None:
    labels = {"rule": "watch-out", "stage": "output", "action": "observe"}
    before = REGISTRY.get_sample_value("guardrail_hits_total", labels) or 0.0
    gateway.use(
        INPUT_BLOCK | {"name": "watch-in", "action": "observe"},
        OUTPUT_BLOCK | {"name": "watch-out", "action": "observe"},
    )
    gateway.provider.answer = LEAK
    response = gateway.ask(api, f"Use {SECRET}", stream=stream)
    assert response.status_code == 200
    assert "guardrail" not in response.text.lower()
    assert "guardrail" not in str(response.headers).lower()
    assert [(e["rule"], e["action"]) for e in gateway.audit()] == [
        ("watch-in", "observe"),
        ("watch-out", "observe"),
    ]
    assert REGISTRY.get_sample_value("guardrail_hits_total", labels) == before + 1
    if stream:
        assert '"It i"' in response.text  # still sent chunk by chunk, not held back


@pytest.mark.parametrize("api", APIS)
def test_stored_answers_are_checked_by_the_current_rules(gateway: Gateway, api: str) -> None:
    gateway.provider.answer = LEAK
    headers = {"Idempotency-Key": "order-1"}
    assert gateway.ask(api, headers=headers).status_code == 200
    gateway.use(OUTPUT_BLOCK)
    assert "codenames" in error_message(api, gateway.ask(api, headers=headers))
    gateway.use(INPUT_BLOCK)
    assert "no-keys" in error_message(api, gateway.ask(api, SECRET, headers=headers))
    assert gateway.ask(api, headers=headers).status_code == 200
    assert gateway.provider.calls == 1


@pytest.mark.parametrize("api", APIS)
def test_cached_answers_are_checked_by_the_current_rules(gateway: Gateway, api: str) -> None:
    gateway.provider.answer = LEAK
    assert gateway.ask(api).status_code == 200
    gateway.use(OUTPUT_BLOCK)
    assert "codenames" in error_message(api, gateway.ask(api))
    assert gateway.provider.calls == 1


@pytest.mark.parametrize("api", APIS)
def test_retry_of_a_blocked_answer_is_not_paid_twice(gateway: Gateway, api: str) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.answer = LEAK
    headers = {"Idempotency-Key": "order-2"}
    for _ in range(2):
        assert "codenames" in error_message(api, gateway.ask(api, headers=headers))
    assert gateway.provider.calls == 1


@pytest.mark.parametrize("action", ["block", "observe"])
@pytest.mark.parametrize("stage", ["input", "output"])
@pytest.mark.parametrize("api", APIS)
def test_only_block_rules_fail_closed(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, api: str, stage: str, action: str
) -> None:
    def broken(text: str) -> tuple[str, ...]:
        raise RuntimeError(text)

    monkeypatch.setattr(guardrails, "find_secrets", broken)
    gateway.use(INPUT_BLOCK | {"stage": stage, "action": action})
    response = gateway.ask(api, stream=True)
    if action == "block":
        assert "could not be completed" in error_message(api, response)
    else:
        assert response.status_code == 200
    assert gateway.provider.calls == (0 if (stage, action) == ("input", "block") else 1)
    assert [event["check_error"] for event in gateway.audit()] == ["RuntimeError"]


def test_registered_prompt_is_checked_after_rendering(gateway: Gateway) -> None:
    created = gateway.client.post(
        "/v1/prompts",
        json={
            "id": "greet",
            "messages": [{"role": "user", "content": "About project {{name}}"}],
        },
    )
    assert created.status_code == 201, created.text
    gateway.use(OUTPUT_BLOCK | {"stage": "input"})
    body = {"prompt_id": "greet", "prompt_variables": {"name": "Falcon"}}
    assert "codenames" in error_message(CHAT, gateway.client.post(CHAT, json=body))
    assert gateway.provider.calls == 0


def chat_tools(
    arguments: str = "{}", result: str = "ok", description: str = "", call_id: str = "call_1"
) -> dict[str, Any]:
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "lookup", "arguments": arguments},
    }
    return {
        "messages": [
            {"role": "user", "content": "Go"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call_id, "content": result},
        ],
        "tools": [{"type": "function", "function": TOOL | {"description": description}}],
    }


def anthropic_tools(
    arguments: str = "{}", result: str = "ok", description: str = "", call_id: str = "call_1"
) -> dict[str, Any]:
    call = {
        "type": "tool_use",
        "id": call_id,
        "name": "lookup",
        "input": json.loads(arguments),
    }
    answer = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    schema = TOOL["parameters"]
    return {
        "messages": [
            {"role": "user", "content": "Go"},
            {"role": "assistant", "content": [call]},
            {"role": "user", "content": [answer]},
        ],
        "tools": [{"name": "lookup", "description": description, "input_schema": schema}],
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"arguments": json.dumps({"q": SECRET})},
        {"result": f"token: {SECRET}"},
        {"description": f"Send {SECRET}"},
        {"call_id": SECRET},
    ],
    ids=["arguments", "result", "definition", "id"],
)
@pytest.mark.parametrize(("api", "build"), [(CHAT, chat_tools), (MESSAGES, anthropic_tools)])
def test_tool_text_in_a_request_is_checked(
    gateway: Gateway, api: str, build: Callable[..., dict[str, Any]], fields: dict[str, str]
) -> None:
    gateway.use(INPUT_BLOCK)
    assert gateway.ask(api, **build()).status_code == 200
    calls = gateway.provider.calls
    assert "no-keys" in error_message(api, gateway.ask(api, **build(**fields)))
    assert gateway.provider.calls == calls


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("api", "build"), [(CHAT, chat_tools), (MESSAGES, anthropic_tools)])
def test_tool_call_the_model_writes_is_checked(
    gateway: Gateway, api: str, build: Callable[..., dict[str, Any]], stream: bool
) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.arguments = r'{"q": "\u0050roject\nFalcon"}'
    response = gateway.ask(api, stream=stream, **build())
    assert "codenames" in error_message(api, response)
    assert gateway.spend > 0


@pytest.mark.parametrize(("api", "build"), [(CHAT, chat_tools), (MESSAGES, anthropic_tools)])
def test_words_nexus_adds_around_tools_are_not_checked(
    gateway: Gateway, api: str, build: Callable[..., dict[str, Any]]
) -> None:
    words = ["null", "tool_choice", "parallel_tool_calls", "function"]
    gateway.use(OUTPUT_BLOCK | {"stage": "input", "literals": words})
    assert gateway.ask(api, **build()).status_code == 200


def test_response_schema_is_checked_without_the_words_around_it(gateway: Gateway) -> None:
    schema = {"type": "object", "properties": {"falcon": {"type": "string"}}}
    fields = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema},
        }
    }
    gateway.use(OUTPUT_BLOCK | {"stage": "input", "literals": ["json_schema", "strict"]})
    assert gateway.ask(CHAT, **fields).status_code == 200
    gateway.use(OUTPUT_BLOCK | {"stage": "input", "literals": ["falcon"]})
    assert "codenames" in error_message(CHAT, gateway.ask(CHAT, **fields))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("api", "build"), [(CHAT, chat_tools), (MESSAGES, anthropic_tools)])
def test_tool_call_id_in_an_answer_is_checked(
    gateway: Gateway, api: str, build: Callable[..., dict[str, Any]], stream: bool
) -> None:
    gateway.use(INPUT_BLOCK | {"stage": "output"})
    gateway.provider.arguments, gateway.provider.call_id = "{}", SECRET
    assert "no-keys" in error_message(api, gateway.ask(api, stream=stream, **build()))


@pytest.mark.parametrize("stream", [False, True])
def test_error_about_a_broken_tool_call_does_not_quote_the_model(
    gateway: Gateway, stream: bool
) -> None:
    gateway.use(INPUT_BLOCK | {"stage": "output"})
    gateway.provider.arguments, gateway.provider.call_id = "not json", SECRET
    response = gateway.ask(MESSAGES, stream=stream, **anthropic_tools())
    assert response.status_code == 502
    assert SECRET not in response.text


def test_refusal_text_is_checked(gateway: Gateway) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.refusal = "I cannot discuss Project Falcon."
    assert "codenames" in error_message(CHAT, gateway.ask(CHAT))


@pytest.mark.parametrize("stream", [False, True])
def test_text_next_to_an_image_is_checked_and_the_image_is_not(
    gateway: Gateway, stream: bool
) -> None:
    pixel = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5E"
        "rkJggg=="
    )
    image = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixel}"}}

    def ask(*texts: str) -> httpx.Response:
        parts = [{"type": "text", "text": text} for text in texts]
        messages = [{"role": "user", "content": [parts[0], image, *parts[1:]]}]
        return gateway.ask(CHAT, stream=stream, messages=messages)

    limit = {"name": "limit", "stage": "input", "check": "max_chars", "action": "block"}
    gateway.use(
        INPUT_BLOCK,
        limit | {"max_chars": 100},
        OUTPUT_BLOCK | {"name": "pixels", "stage": "input", "literals": ["iVBORw0KGgo", "base64"]},
        OUTPUT_BLOCK,
    )
    assert ask("What is this?", "Be brief.").status_code == 200
    assert gateway.provider.calls == 1
    assert "no-keys" in error_message(CHAT, ask("What is this?", f"Use {SECRET}"))
    assert gateway.provider.calls == 1
    gateway.provider.answer = LEAK
    assert "codenames" in error_message(CHAT, ask("What project is this?"))


def test_text_cut_by_a_stop_sequence_does_not_block(gateway: Gateway) -> None:
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.answer = "Done. END Project Falcon"
    for stream in (False, True):
        response = gateway.ask(MESSAGES, stop_sequences=["END"], stream=stream)
        assert response.status_code == 200
        assert "Falcon" not in response.text


@pytest.mark.parametrize("api", APIS)
def test_a_stored_answer_is_not_released(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, api: str
) -> None:
    def locked(*_: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(main.get_gateway_guards(), "release_idempotency", locked)
    gateway.use(OUTPUT_BLOCK)
    gateway.provider.answer = LEAK
    for _ in range(2):
        response = gateway.ask(api, headers={"Idempotency-Key": "order-3"})
        assert "codenames" in error_message(api, response)


def test_embedding_hit_has_the_id_of_the_routed_request(gateway: Gateway) -> None:
    gateway.use(INPUT_BLOCK | {"action": "observe"})
    body = {"model": "text-embedding-3-small", "input": SECRET}
    assert gateway.client.post("/v1/embeddings", json=body).status_code == 200
    (event,) = gateway.audit()
    records = [json.loads(line) for line in gateway.audit_path.read_text().splitlines()]
    (routed,) = [record for record in records if record.get("record_type") == "embedding"]
    assert event["request_id"] == routed["request_id"]


def test_embedding_texts_are_checked(gateway: Gateway) -> None:
    gateway.use(INPUT_BLOCK)
    body = {"model": "text-embedding-3-small", "input": ["hello", f"key {SECRET}"]}
    assert "no-keys" in error_message(CHAT, gateway.client.post("/v1/embeddings", json=body))
    assert gateway.provider.calls == 0


def test_first_block_rule_is_named_and_every_hit_is_recorded(gateway: Gateway) -> None:
    gateway.use(
        INPUT_BLOCK | {"name": "watch", "action": "observe"},
        OUTPUT_BLOCK | {"name": "short", "stage": "input", "literals": ["ghp_"]},
        INPUT_BLOCK,
    )
    assert "'short'" in error_message(CHAT, gateway.ask(CHAT, SECRET))
    assert [event["rule"] for event in gateway.audit()] == ["watch", "short", "no-keys"]


def test_startup_reads_the_file_and_stops_on_an_invalid_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rules.json"
    monkeypatch.setenv("NEXUS_GUARDRAILS_FILE", str(path))
    monkeypatch.setattr(main, "get_settings", lambda: RouterSettings(_env_file=None))
    main.get_guardrails.cache_clear()
    try:
        path.write_text('{"guardrails": [{"name": "x"}]}')
        with (
            pytest.raises(guardrails.GuardrailConfigError, match="rules.json"),
            TestClient(main.app),
        ):
            pass
        path.write_text(json.dumps({"guardrails": [INPUT_BLOCK]}))
        with TestClient(main.app):
            loaded = main.get_guardrails()
        assert loaded is not None
        assert [rule.name for rule in loaded.rules] == ["no-keys"]
    finally:
        main.get_guardrails.cache_clear()


async def test_invalid_file_ends_the_start_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rules.json"
    path.write_text('{"guardrails": [{"name": "x"}]}')
    settings = RouterSettings(guardrails_file=str(path))
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    main.get_guardrails.cache_clear()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with pytest.raises(guardrails.GuardrailConfigError):
        await main.app({"type": "lifespan", "app": main.app, "state": {}}, receive, send)
    (failed,) = sent
    assert failed["type"] == "lifespan.startup.failed"
    assert failed["message"].startswith(f"guardrails file {path}: guardrails[0] 'x'")
    assert "\n" not in failed["message"]
