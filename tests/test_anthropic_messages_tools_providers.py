"""Anthropic tool use on ``/v1/messages`` through each provider adapter (fake HTTP, no network).

Every provider family runs the same two turns: a request offering ``get_weather``
gets text plus two parallel ``tool_use`` blocks in the provider's native shape,
then the client sends both ``tool_result`` blocks back (one with ``is_error``)
and gets the final text. The tests check the payload each adapter posts and the
Anthropic ``message`` nexus answers with.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import api.main as main
from adapters.anthropic import AnthropicAdapter
from adapters.base import BaseProviderAdapter
from adapters.google import GoogleGeminiAdapter
from adapters.mock import MockProviderAdapter
from adapters.moonshot import MoonshotAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings
from router.engine import NexusRouter
from router.model_ids import (
    ANTHROPIC_SAFETY_MODEL,
    GEMINI_FRONTIER_MODEL,
    MOONSHOT_BALANCED_MODEL,
    OPENAI_EVERYDAY_MODEL,
)
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.tenant_rate_limiter import TenantRateLimiter

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
TOOL = {"name": "get_weather", "description": "Current weather for a city", "input_schema": SCHEMA}
QUESTION = (
    "Design a multi-region failover strategy for a payments platform: compare "
    "active-active, active-passive, and pilot-light architectures, analyze cost, "
    "latency, and consistency trade-offs, and recommend one with a phased rollout plan."
)
SIGNATURE = base64.b64encode(bytes(range(250, 256)) + b"sig/+").decode()
FINAL = "Paris is 18C; Tokyo is unavailable."


def _openai(turn: int) -> dict[str, Any]:
    if turn == 2:
        return {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": FINAL}]}],
            "usage": {"input_tokens": 80, "output_tokens": 9},
        }
    calls = [
        {"type": "function_call", "call_id": f"call_{c}", "name": "get_weather",
         "arguments": json.dumps({"city": city})}
        for c, city in (("paris", "Paris"), ("tokyo", "Tokyo"))
    ]  # fmt: skip
    text = {"type": "message", "content": [{"type": "output_text", "text": "Checking both."}]}
    return {"output": [text, *calls], "usage": {"input_tokens": 40, "output_tokens": 12}}


def _anthropic(turn: int) -> dict[str, Any]:
    usage = {"input_tokens": 40, "output_tokens": 12}
    if turn == 2:
        return {
            "content": [{"type": "text", "text": FINAL}],
            "stop_reason": "end_turn",
            "usage": usage,
        }
    calls = [
        {"type": "tool_use", "id": f"toolu_{c}", "name": "get_weather", "input": {"city": city}}
        for c, city in (("paris", "Paris"), ("tokyo", "Tokyo"))
    ]
    text = {"type": "text", "text": "Checking both."}
    return {"content": [text, *calls], "stop_reason": "tool_use", "usage": usage}


def _gemini(turn: int) -> dict[str, Any]:
    if turn == 2:
        parts: list[dict[str, Any]] = [{"text": FINAL}]
    else:
        paris = {"name": "get_weather", "args": {"city": "Paris"}}
        tokyo = {"name": "get_weather", "args": {"city": "Tokyo"}}
        parts = [
            {"text": "Checking both."},
            {"functionCall": paris, "thoughtSignature": SIGNATURE},
            {"functionCall": tokyo},
        ]
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 12},
    }


def _kimi(turn: int) -> dict[str, Any]:
    usage = {"prompt_tokens": 40, "completion_tokens": 12}
    if turn == 2:
        message: dict[str, Any] = {"content": FINAL}
        return {"choices": [{"message": message, "finish_reason": "stop"}], "usage": usage}
    calls = [
        {"id": f"get_weather:{i}", "type": "function",
         "function": {"name": "get_weather", "arguments": json.dumps({"city": city})}}
        for i, city in enumerate(("Paris", "Tokyo"))
    ]  # fmt: skip
    message = {"content": "Checking both.", "tool_calls": calls}
    return {"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": usage}


FAMILIES = {
    "openai": (OPENAI_EVERYDAY_MODEL, lambda: OpenAIAdapter("sk-test", 5.0), _openai),
    "anthropic": (ANTHROPIC_SAFETY_MODEL, lambda: AnthropicAdapter("sk-test", 5.0), _anthropic),
    "google": (GEMINI_FRONTIER_MODEL, lambda: GoogleGeminiAdapter("g-test", 5.0), _gemini),
    "moonshot": (
        MOONSHOT_BALANCED_MODEL,
        lambda: MoonshotAdapter("m-test", "https://api.moonshot.ai/v1", 5.0),
        _kimi,
    ),
}
TOOL_CHOICES = {
    "openai": ({"type": "auto"}, "auto"),
    "anthropic": (
        {"type": "any", "disable_parallel_tool_use": True},
        {"type": "any", "disable_parallel_tool_use": True},
    ),
    "google": (
        {"type": "tool", "name": "get_weather"},
        {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["get_weather"]}},
    ),
    "moonshot": ({"type": "any"}, "required"),
}


@contextmanager
def _fake_provider(
    family: str, script: Callable[[int], dict[str, Any]] | None = None
) -> Iterator[list[dict[str, Any]]]:
    """Patch ``adapters.<family>.httpx.AsyncClient``: answer turn 1, then turn 2; yield posts.

    ``script`` replaces the family's two-turn answers (it receives the 1-based turn).
    """
    posts: list[dict[str, Any]] = []
    body = script or FAMILIES[family][2]

    async def fake_post(url: str, **kwargs: object) -> MagicMock:
        posts.append({"url": url, "json": kwargs["json"]})
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = body(len(posts))
        return response

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = fake_post
    with patch(f"adapters.{family}.httpx.AsyncClient", return_value=client):
        yield posts


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> TestClient:
    """A nexus whose ``request.param`` provider is a real adapter; the others are mocks."""
    family: str = request.param
    settings = RouterSettings(
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
    )
    adapters: dict[str, BaseProviderAdapter] = {
        name: MockProviderAdapter(name) for name in FAMILIES if name != family
    }
    adapters[family] = FAMILIES[family][1]()
    registry = AdapterRegistry(adapters)
    router = NexusRouter(settings, registry)
    guards = GatewayGuardService(
        idempotency_store=IdempotencyStore(settings.idempotency_path),
        tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
    )
    cache = ResponseCache(enabled=False)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
    monkeypatch.setattr(main, "get_router", lambda: router)
    monkeypatch.setattr(main, "get_response_cache", lambda: cache)
    monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
    return TestClient(main.app)


def _turns(
    client: TestClient, family: str, *, stream: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | str]:
    """Run both turns; return the provider posts, the first message, and the final answer."""
    model = FAMILIES[family][0]
    choice = TOOL_CHOICES[family][0]
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": 512,
        "tools": [TOOL],
        "tool_choice": choice,
        "messages": [{"role": "user", "content": QUESTION}],
    }
    with _fake_provider(family) as posts:
        first = client.post("/v1/messages", json=body)
        assert first.status_code == 200, first.text
        message = first.json()
        ids = [block["id"] for block in message["content"] if block["type"] == "tool_use"]
        results = [
            {"type": "tool_result", "tool_use_id": ids[0], "content": '{"temp_c": 18}'},
            {"type": "tool_result", "tool_use_id": ids[1], "content": "timeout", "is_error": True},
        ]
        body["messages"] += [
            {"role": "assistant", "content": message["content"]},
            {"role": "user", "content": results},
        ]
        second = client.post("/v1/messages", json=body | {"stream": stream})
        assert second.status_code == 200, second.text
    return posts, message, second.text if stream else second.json()


def _check_first_message(message: dict[str, Any], family: str) -> list[str]:
    assert message["model"] == FAMILIES[family][0]
    assert message["stop_reason"] == "tool_use"
    assert message["content"][0] == {"type": "text", "text": "Checking both."}
    calls = message["content"][1:]
    assert [(c["type"], c["name"], c["input"]) for c in calls] == [
        ("tool_use", "get_weather", {"city": "Paris"}),
        ("tool_use", "get_weather", {"city": "Tokyo"}),
    ]
    return [call["id"] for call in calls]


@pytest.mark.parametrize("client", ["openai"], indirect=True)
def test_openai_round_trip_uses_the_responses_api(client: TestClient) -> None:
    """GPT-6.2 Sol: function tools and ``function_call_output`` items on the Responses API."""
    posts, message, final = _turns(client, "openai")

    assert _check_first_message(message, "openai") == ["call_paris", "call_tokyo"]
    first, second = (post["json"] for post in posts)
    assert posts[0]["url"].endswith("/v1/responses")
    assert first["tools"] == [
        {"type": "function", "name": "get_weather", "description": TOOL["description"],
         "parameters": SCHEMA, "strict": False}
    ]  # fmt: skip
    assert first["tool_choice"] == TOOL_CHOICES["openai"][1]
    items = [(i["type"], i.get("call_id"), i.get("output")) for i in second["input"]]
    assert items[-4:] == [
        ("function_call", "call_paris", None),
        ("function_call", "call_tokyo", None),
        ("function_call_output", "call_paris", '{"temp_c": 18}'),
        ("function_call_output", "call_tokyo", "Error: timeout"),
    ]
    assert isinstance(final, dict)
    assert final["content"] == [{"type": "text", "text": FINAL}]
    assert final["stop_reason"] == "end_turn"


@pytest.mark.parametrize("client", ["anthropic"], indirect=True)
def test_anthropic_round_trip_keeps_tool_use_ids(client: TestClient) -> None:
    """Claude Opus 5.5: ``tool_use`` ids, ``tool_choice``, and grouped ``tool_result`` blocks."""
    posts, message, final = _turns(client, "anthropic")

    assert _check_first_message(message, "anthropic") == ["toolu_paris", "toolu_tokyo"]
    first, second = (post["json"] for post in posts)
    assert first["tools"] == [
        {"name": "get_weather", "description": TOOL["description"], "input_schema": SCHEMA}
    ]
    assert first["tool_choice"] == TOOL_CHOICES["anthropic"][1]
    assert second["messages"][1]["content"][1:] == [
        {
            "type": "tool_use",
            "id": "toolu_paris",
            "name": "get_weather",
            "input": {"city": "Paris"},
        },
        {
            "type": "tool_use",
            "id": "toolu_tokyo",
            "name": "get_weather",
            "input": {"city": "Tokyo"},
        },
    ]
    assert second["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_paris", "content": '{"temp_c": 18}'},
            {"type": "tool_result", "tool_use_id": "toolu_tokyo", "content": "Error: timeout"},
        ],
    }
    assert isinstance(final, dict)
    assert final["content"] == [{"type": "text", "text": FINAL}]


@pytest.mark.parametrize("client", ["google"], indirect=True)
def test_gemini_round_trip_carries_the_thought_signature_in_the_tool_use_id(
    client: TestClient,
) -> None:
    """Gemini 4 Neon: the signature rides in the ``tool_use`` id and returns on the next turn."""
    posts, message, final = _turns(client, "google", stream=True)

    ids = _check_first_message(message, "google")
    assert ids[0].endswith(f"__thought__{SIGNATURE}")
    assert "__thought__" not in ids[1]
    first, second = (post["json"] for post in posts)
    assert first["toolConfig"] == TOOL_CHOICES["google"][1]
    model_turn, results_turn = second["contents"][1], second["contents"][2]
    assert model_turn["parts"][1]["thoughtSignature"] == SIGNATURE
    assert "thoughtSignature" not in model_turn["parts"][2]
    assert results_turn == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "get_weather", "response": {"temp_c": 18}}},
            {"functionResponse": {"name": "get_weather", "response": {"output": "Error: timeout"}}},
        ],
    }
    assert isinstance(final, str)
    assert f'"text": "{FINAL}"' in final
    assert '"stop_reason": "end_turn"' in final


@pytest.mark.parametrize("client", ["moonshot"], indirect=True)
def test_kimi_round_trip_passes_ids_through_unchanged(client: TestClient) -> None:
    """Kimi K3.1 Pro: OpenAI-compatible tools; ids such as ``get_weather:0`` stay verbatim."""
    posts, message, final = _turns(client, "moonshot")

    assert _check_first_message(message, "moonshot") == ["get_weather:0", "get_weather:1"]
    first, second = (post["json"] for post in posts)
    assert first["tool_choice"] == TOOL_CHOICES["moonshot"][1]
    assert first["tools"][0]["function"]["name"] == "get_weather"
    tool_messages = [m for m in second["messages"] if m["role"] == "tool"]
    assert [(m["tool_call_id"], m["content"]) for m in tool_messages] == [
        ("get_weather:0", '{"temp_c": 18}'),
        ("get_weather:1", "Error: timeout"),
    ]
    assert isinstance(final, dict)
    assert final["content"] == [{"type": "text", "text": FINAL}]


@pytest.mark.parametrize("client", ["moonshot"], indirect=True)
def test_kimi_loop_survives_turn_local_ids_repeating(client: TestClient) -> None:
    """Kimi numbers calls per answer, so a later tool turn reuses ``get_weather:0``."""
    body: dict[str, Any] = {
        "model": MOONSHOT_BALANCED_MODEL,
        "max_tokens": 512,
        "tools": [TOOL],
        "messages": [{"role": "user", "content": QUESTION}],
    }
    with _fake_provider("moonshot", lambda turn: _kimi(1 if turn < 3 else 2)) as posts:
        for _ in range(2):
            message = client.post("/v1/messages", json=body).json()
            assert message["stop_reason"] == "tool_use", message
            body["messages"] += [
                {"role": "assistant", "content": message["content"]},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": block["id"], "content": "18C"}
                        for block in message["content"]
                        if block["type"] == "tool_use"
                    ],
                },
            ]
        final = client.post("/v1/messages", json=body)

    assert final.status_code == 200, final.text
    assert len(posts) == 3
    tool_ids = [m["tool_call_id"] for m in posts[2]["json"]["messages"] if m["role"] == "tool"]
    assert tool_ids == ["get_weather:0", "get_weather:1", "get_weather:0", "get_weather:1"]
