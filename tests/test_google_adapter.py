"""Tests for Google Gemini adapter system-message handling."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import api.main as main
from adapters.google import GoogleGeminiAdapter, _extract_gemini_text
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings
from router.engine import NexusRouter
from router.model_ids import GEMINI_FLASH_MODEL, GEMINI_FRONTIER_MODEL
from router.schemas import ChatMessage
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.tenant_rate_limiter import TenantRateLimiter

GEMINI_KEY_CANARY = "nexus-gemini-key-leak-canary-0123456789"


def test_extract_gemini_text_skips_thought_summary_parts() -> None:
    """Thought-summary parts (``thought: true``) must not leak into the answer.

    Gemini 2.5/3-series thinking models interleave thought parts \u2014 marked
    ``{"thought": true}`` and carrying internal reasoning \u2014 with the answer
    parts. Concatenating every ``text`` part surfaced that reasoning in the
    user-facing completion; only non-thought answer text must be returned.
    """
    candidates = [
        {
            "content": {
                "parts": [
                    {"thought": True, "text": "The user wants a greeting; I will be brief."},
                    {"text": "Hello, "},
                    {"text": "world."},
                ]
            }
        }
    ]

    assert _extract_gemini_text(candidates) == "Hello, world."


@pytest.mark.asyncio()
async def test_complete_posts_system_instruction_to_gemini() -> None:
    """complete() must map system messages to Gemini's systemInstruction field."""
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)
    captured: dict[str, Any] = {}

    async def fake_post(*args: object, **kwargs: object) -> MagicMock:
        del args
        captured.update(kwargs)
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
        }
        return response

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = fake_post

    with patch("adapters.google.httpx.AsyncClient", return_value=mock_client):
        await adapter.complete(
            GEMINI_FLASH_MODEL,
            [
                ChatMessage(role="system", content="Safety policy."),
                ChatMessage(role="user", content="Hello."),
            ],
            max_tokens=32,
        )

    payload = captured["json"]
    assert payload["systemInstruction"] == {"parts": [{"text": "Safety policy."}]}
    assert payload["contents"] == [{"role": "user", "parts": [{"text": "Hello."}]}]


@pytest.mark.asyncio()
async def test_complete_concatenates_all_gemini_text_parts() -> None:
    """complete() must join every text part, not only the first.

    Gemini's ``candidates[0].content.parts`` is a list that can hold multiple
    text segments (and non-text parts). Reading only ``parts[0]`` silently
    truncated multi-part completions. Non-text parts must be skipped and all
    text parts concatenated in order.
    """
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)

    async def fake_post(*args: object, **kwargs: object) -> MagicMock:
        del args, kwargs
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "Hello, "},
                            {"functionCall": {"name": "noop"}},
                            {"text": "world."},
                        ]
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
        }
        return response

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = fake_post

    with patch("adapters.google.httpx.AsyncClient", return_value=mock_client):
        result = await adapter.complete(
            GEMINI_FLASH_MODEL,
            [ChatMessage(role="user", content="Hi.")],
            max_tokens=32,
        )

    assert result.content == "Hello, world."


def _gemini_client_factory(
    requests: list[httpx.Request], usage_metadata: dict[str, int] | None = None
) -> Callable[..., httpx.AsyncClient]:
    """Return a factory for real ``httpx.AsyncClient``s that answer Gemini calls in-process.

    The clients are real, so httpx's INFO request log runs exactly as in production.
    """
    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": usage_metadata
                or {"promptTokenCount": 1, "candidatesTokenCount": 1},
            },
        )

    def factory(*, timeout: float) -> httpx.AsyncClient:
        return real_async_client(transport=httpx.MockTransport(handler), timeout=timeout)

    return factory


@pytest.mark.asyncio()
async def test_complete_sends_api_key_in_header_not_in_url() -> None:
    """The API key must travel in the ``x-goog-api-key`` header, never in the URL.

    A ``?key=`` query parameter copies the secret into everything that records
    request URLs (httpx's INFO request log, proxies, tracing). Google's guidance
    is to send API keys in the ``x-goog-api-key`` header.
    """
    adapter = GoogleGeminiAdapter(api_key=GEMINI_KEY_CANARY, timeout_seconds=5.0)
    requests: list[httpx.Request] = []

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory(requests)):
        result = await adapter.complete(
            GEMINI_FLASH_MODEL, [ChatMessage(role="user", content="Hi.")], max_tokens=32
        )

    assert result.content == "ok"
    (request,) = requests
    assert request.headers.get("x-goog-api-key") == GEMINI_KEY_CANARY
    assert "key" not in request.url.params
    assert GEMINI_KEY_CANARY not in str(request.url)


def test_gateway_logs_never_contain_the_gemini_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A chat completion routed to Gemini must not write the provider key to the logs.

    httpx logs every request URL at INFO and the gateway's ``configure_logging``
    sends INFO records to stdout, so a key in the URL leaked on every Gemini call.
    """
    settings = RouterSettings(
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        failover_priority=[GEMINI_FLASH_MODEL],
    )
    registry = AdapterRegistry(
        {"google": GoogleGeminiAdapter(api_key=GEMINI_KEY_CANARY, timeout_seconds=5.0)}
    )
    router = NexusRouter(settings, registry)
    guards = GatewayGuardService(
        idempotency_store=IdempotencyStore(settings.idempotency_path),
        tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
    monkeypatch.setattr(main, "get_router", lambda: router)
    monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
    monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
    caplog.set_level(logging.INFO, logger="httpx")
    requests: list[httpx.Request] = []

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory(requests)):
        response = TestClient(main.app).post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "Hi."}]},
            headers={"X-Router-Strategy": "failover-priority"},
        )

    assert response.status_code == 200
    assert response.json()["model"] == GEMINI_FLASH_MODEL
    assert len(requests) == 1
    provider_log_lines = [
        record.getMessage()
        for record in caplog.records
        if "generativelanguage.googleapis.com" in record.getMessage()
    ]
    assert provider_log_lines, "httpx should log the Gemini request"
    assert GEMINI_KEY_CANARY not in caplog.text


# A thinking model's usage: a 100-token answer after 3,000 thinking tokens.
THINKING_USAGE = {
    "promptTokenCount": 1000,
    "candidatesTokenCount": 100,
    "thoughtsTokenCount": 3000,
    "totalTokenCount": 4100,
}


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "usage_metadata",
    [
        pytest.param(THINKING_USAGE, id="thoughts-reported-apart"),
        pytest.param(
            {name: count for name, count in THINKING_USAGE.items() if name != "totalTokenCount"},
            id="no-total-count",
        ),
        # Some responses already count the thoughts in ``candidatesTokenCount``
        # (``totalTokenCount`` is then prompt + tool-use prompt + candidates):
        # never count them twice.
        pytest.param(
            THINKING_USAGE | {"candidatesTokenCount": 3100}, id="thoughts-inside-candidates"
        ),
        pytest.param(
            THINKING_USAGE
            | {
                "candidatesTokenCount": 3100,
                "toolUsePromptTokenCount": 200,
                "totalTokenCount": 4300,
            },
            id="thoughts-inside-candidates-with-tool-prompt",
        ),
    ],
)
async def test_complete_counts_thinking_tokens_as_output(usage_metadata: dict[str, int]) -> None:
    """Gemini thinking tokens are output tokens, and Google bills them at the output rate.

    ``candidatesTokenCount`` covers only the answer; thinking models (Gemini 4 Neon
    thinks at ``high`` unless told otherwise) report their thoughts in
    ``thoughtsTokenCount``. Reading only the answer count under-billed every
    thinking response and under-reported its output tokens.
    """
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory([], usage_metadata)):
        result = await adapter.complete(
            GEMINI_FRONTIER_MODEL, [ChatMessage(role="user", content="Hi.")], max_tokens=8000
        )

    assert result.output_tokens == 3100
    assert result.cost_usd == pytest.approx(
        adapter.estimate_cost(GEMINI_FRONTIER_MODEL, result.input_tokens, 3100)
    )


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_chat_completion_usage_and_spend_include_gemini_thinking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """A chat completion answered by a thinking Gemini model reports and bills its thoughts.

    The spend ledger feeds virtual-key budgets, ``GET /v1/spend``, and cost
    reports, so it must hold what Google bills: the 3,000 thinking tokens as
    well as the 100-token answer, for JSON and streamed completions alike.
    """
    settings = RouterSettings(
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        failover_priority=[GEMINI_FRONTIER_MODEL],
    )
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)
    registry = AdapterRegistry({"google": adapter})
    router = NexusRouter(settings, registry)
    guards = GatewayGuardService(
        idempotency_store=IdempotencyStore(settings.idempotency_path),
        tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
    monkeypatch.setattr(main, "get_router", lambda: router)
    monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
    monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory([], THINKING_USAGE)):
        response = TestClient(main.app).post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "What is 6 x 7?"}],
                "max_tokens": 8000,
                "stream": stream,
            },
            headers={"X-Router-Strategy": "failover-priority"},
        )

    assert response.status_code == 200
    billed = adapter.estimate_cost(GEMINI_FRONTIER_MODEL, 1000, 3100)
    if not stream:
        body = response.json()
        assert body["model"] == GEMINI_FRONTIER_MODEL
        assert body["usage"] == {
            "prompt_tokens": 1000,
            "completion_tokens": 3100,
            "total_tokens": 4100,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        }
        assert body["router"]["cost_usd"] == pytest.approx(billed)
    spend = router.spend_ledger.summary()
    assert spend.request_count == 1
    assert spend.total_cost_usd == pytest.approx(billed)


TOOL_PROMPT_USAGE = {
    "promptTokenCount": 1000,
    "toolUsePromptTokenCount": 400,
    "candidatesTokenCount": 100,
    "thoughtsTokenCount": 500,
    "totalTokenCount": 2000,
}


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("usage_metadata", "expected_input", "expected_output"),
    [
        pytest.param(TOOL_PROMPT_USAGE, 1400, 600, id="tool-prompt-reported-apart"),
        pytest.param(
            {name: count for name, count in TOOL_PROMPT_USAGE.items() if name != "totalTokenCount"},
            1400,
            600,
            id="tool-prompt-no-total-count",
        ),
        pytest.param(
            TOOL_PROMPT_USAGE | {"candidatesTokenCount": 600},
            1400,
            600,
            id="tool-prompt-with-thoughts-inside-candidates",
        ),
        pytest.param(
            {
                "promptTokenCount": 1400,
                "toolUsePromptTokenCount": 400,
                "candidatesTokenCount": 100,
                "thoughtsTokenCount": 500,
                "totalTokenCount": 2000,
            },
            1400,
            600,
            id="tool-prompt-already-inside-prompt",
        ),
        pytest.param(
            {
                "promptTokenCount": 1400,
                "toolUsePromptTokenCount": 400,
                "candidatesTokenCount": 600,
                "thoughtsTokenCount": 500,
                "totalTokenCount": 2000,
            },
            1400,
            600,
            id="both-tool-and-thoughts-already-included",
        ),
    ],
)
async def test_complete_counts_tool_use_prompt_tokens_as_input(
    usage_metadata: dict[str, int], expected_input: int, expected_output: int
) -> None:
    """Gemini tool-use prompt tokens are input tokens billed at the input rate.

    ``promptTokenCount`` covers only the caller's prompt; when Gemini executes
    tools or grounding it reports internal tool-result prompts in
    ``toolUsePromptTokenCount`` and includes them in ``totalTokenCount``.
    Reading only ``promptTokenCount`` under-reported ``input_tokens`` and
    under-billed every tool-use response.
    """
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory([], usage_metadata)):
        result = await adapter.complete(
            GEMINI_FRONTIER_MODEL, [ChatMessage(role="user", content="Hi.")], max_tokens=8000
        )

    assert result.input_tokens == expected_input
    assert result.output_tokens == expected_output
    assert result.cost_usd == pytest.approx(
        adapter.estimate_cost(GEMINI_FRONTIER_MODEL, expected_input, expected_output)
    )


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_chat_completion_usage_and_spend_include_gemini_tool_use_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """A chat completion billed by Gemini reports and records toolUsePromptTokenCount."""
    settings = RouterSettings(
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        idempotency_path=str(tmp_path / "idempotency.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        failover_priority=[GEMINI_FRONTIER_MODEL],
    )
    adapter = GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0)
    registry = AdapterRegistry({"google": adapter})
    router = NexusRouter(settings, registry)
    guards = GatewayGuardService(
        idempotency_store=IdempotencyStore(settings.idempotency_path),
        tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
    monkeypatch.setattr(main, "get_router", lambda: router)
    monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
    monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)

    with patch("adapters.google.httpx.AsyncClient", _gemini_client_factory([], TOOL_PROMPT_USAGE)):
        response = TestClient(main.app).post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "Check the weather."}],
                "max_tokens": 8000,
                "stream": stream,
            },
            headers={"X-Router-Strategy": "failover-priority"},
        )

    assert response.status_code == 200
    billed = adapter.estimate_cost(GEMINI_FRONTIER_MODEL, 1400, 600)
    if not stream:
        body = response.json()
        assert body["usage"] == {
            "prompt_tokens": 1400,
            "completion_tokens": 600,
            "total_tokens": 2000,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        }
        assert body["router"]["cost_usd"] == pytest.approx(billed)
    spend = router.spend_ledger.summary()
    assert spend.request_count == 1
    assert spend.total_cost_usd == pytest.approx(billed)

