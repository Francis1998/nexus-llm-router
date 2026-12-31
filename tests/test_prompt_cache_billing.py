"""Provider prompt-cache reads and writes bill at their own rates and reach the client.

Payloads have the shape each vendor documents. Every dollar amount is worked out by
hand from the list price per 1M tokens in the comment beside it.
"""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import ValidationError

import api.main as main
from adapters.anthropic import AnthropicAdapter
from adapters.base import BaseProviderAdapter
from adapters.google import GoogleGeminiAdapter
from adapters.moonshot import MoonshotAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings, default_model_catalog
from router.engine import NexusRouter
from router.schemas import (
    ChatMessage,
    DomainTag,
    LongPromptPricing,
    ModelCandidate,
    ProviderResponse,
    RouterRequest,
    RoutingStrategyName,
    ToolConfig,
)
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter

OPUS = "claude-opus-5-5"
CUSTOM = "ft:gpt-6.2-sol:acme"
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_TOOLS = ToolConfig.model_validate(
    {
        "tools": [
            {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}
        ]
    }
)


def _chat(prompt: object, output: object, **details: object) -> dict[str, Any]:
    """Return a Chat Completions answer (OpenAI, Kimi)."""
    return {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "prompt_tokens_details": details,
        },
    }


def _responses(prompt: int, output: int, **details: object) -> dict[str, Any]:
    """Return an OpenAI Responses API answer."""
    text = {"type": "output_text", "text": "ok"}
    return {
        "output": [{"type": "message", "content": [text]}],
        "usage": {
            "input_tokens": prompt,
            "input_tokens_details": details,
            "output_tokens": output,
        },
    }


def _claude(uncached: int, output: int, **cache: object) -> dict[str, Any]:
    """Return an Anthropic Messages answer; ``input_tokens`` leaves out cached tokens."""
    return {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": uncached, "output_tokens": output, **cache},
    }


def _gemini(prompt: object, output: object, **usage: object) -> dict[str, Any]:
    """Return a Gemini ``generateContent`` answer."""
    return {
        "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": prompt, "candidatesTokenCount": output, **usage},
    }


def _answer_with(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    """Make every provider endpoint answer with ``body``, in process."""
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *, timeout: _REAL_ASYNC_CLIENT(transport=transport)
    )


def _adapters() -> dict[str, BaseProviderAdapter]:
    return {
        "openai": OpenAIAdapter("test-key", 5.0),
        "anthropic": AnthropicAdapter("test-key", 5.0),
        "google": GoogleGeminiAdapter("test-key", 5.0),
        "moonshot": MoonshotAdapter("test-key", "https://kimi.test/v1", 5.0),
    }


def _complete(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    body: dict[str, Any],
    tools: ToolConfig | None = None,
) -> ProviderResponse:
    _answer_with(monkeypatch, body)
    messages = [ChatMessage(role="user", content="hi")]
    return asyncio.run(_adapters()[provider].complete(model, messages, 1_000, tools))


CLAUDE_CACHED = _claude(
    50,
    400,
    cache_read_input_tokens=100_000,
    cache_creation_input_tokens=2_000,
    cache_creation={"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 1_500},
)
# $4 input, $0.20 read, $5 five-minute write, $8 one-hour write, $20 output:
# 50*4 + 100,000*0.20 + 500*5 + 1,500*8 + 400*20 = 42,700 per 1M.
CLAUDE_CACHED_USD = 0.0427
# The same 102,050 prompt tokens at $4: 408,200 + 8,000 = 416,200 per 1M.
CLAUDE_FULL_USD = 0.4162


@pytest.mark.parametrize(
    ("provider", "model", "body", "tools", "input_tokens", "cost_usd"),
    [
        pytest.param(
            "openai",
            "gpt-6.2-sol",
            _chat(12_000, 500, cached_tokens=4_000, cache_write_tokens=7_000),
            None,
            12_000,
            # 1,000*$2 + 4,000*$0.10 + 7,000*$2.50 + 500*$10
            0.0249,
            id="openai-chat",
        ),
        pytest.param(
            "openai",
            "gpt-6.2-sol",
            _responses(
                12_000,
                500,
                cached_tokens=4_000,
                cache_write_tokens=7_000,
                cache_write_tokens_details={"ttl_30m_tokens": 3_000, "ttl_12h_tokens": 4_000},
            ),
            _TOOLS,
            12_000,
            # 1,000*$2 + 4,000*$0.10 + 3,000*$2.50 + 4,000*$5 + 500*$10
            0.0349,
            id="openai-responses-two-write-lifetimes",
        ),
        pytest.param(
            "openai",
            "gpt-6.3-astra",
            _chat(300_000, 1_000, cached_tokens=290_000),
            None,
            300_000,
            # Above 272K: 10,000*$16 + 290,000*$0.80 + 1,000*$60
            0.452,
            id="openai-long-prompt",
        ),
        pytest.param(
            "anthropic", OPUS, CLAUDE_CACHED, None, 102_050, CLAUDE_CACHED_USD, id="anthropic"
        ),
        pytest.param(
            "anthropic",
            "claude-haiku-5-5",
            _claude(1_000, 200, cache_read_input_tokens=99_500),
            None,
            100_500,
            # Cached tokens count toward the 100K tier: 1,000*$0.50 + 99,500*$0.05 + 200*$2.50
            0.005975,
            id="anthropic-long-prompt",
        ),
        pytest.param(
            "google",
            "gemini-helium",
            _gemini(50_000, 800, thoughtsTokenCount=200, cachedContentTokenCount=40_000),
            None,
            50_000,
            # 10,000*$1.50 + 40,000*$0.075 + 1,000*$7.50
            0.0255,
            id="google",
        ),
        pytest.param(
            "moonshot",
            "kimi-k3.1-pro",
            _chat(20_000, 300, cached_tokens=15_000, cache_write_tokens=4_000),
            None,
            20_000,
            # Five-minute writes cost the input rate: 5,000*$2 + 15,000*$0.20 + 300*$10
            0.016,
            id="kimi",
        ),
        pytest.param(
            "moonshot",
            "kimi-k3.2-flash",
            _chat(100_000, 1_000, cached_tokens=90_000),
            None,
            100_000,
            # 10,000*$0.30 + 90,000*$0.006 + 1,000*$1.20
            0.00474,
            id="kimi-flash",
        ),
        pytest.param(
            "openai",
            "gpt-5.5",
            _chat(300_000, 1_000, cached_tokens=290_000),
            None,
            300_000,
            # Above 272K: 10,000*$10 + 290,000*$1 + 1,000*$45
            0.435,
            id="gpt-5.5-long-prompt",
        ),
        pytest.param(
            "openai",
            "gpt-4.1-mini",
            _chat(10_000, 1_000, cached_tokens=8_000),
            None,
            10_000,
            # 2,000*$0.40 + 8,000*$0.10 + 1,000*$1.60
            0.0032,
            id="gpt-4.1-mini",
        ),
        pytest.param(
            "anthropic",
            "claude-haiku-4-5",
            _claude(1_000, 100, cache_creation_input_tokens=2_000),
            None,
            3_000,
            # 1,000*$1 + 2,000*$1.25 + 100*$5
            0.004,
            id="claude-haiku-4-5",
        ),
        pytest.param(
            "google",
            "gemini-3.1-pro-preview",
            _gemini(250_000, 100, cachedContentTokenCount=200_000),
            None,
            250_000,
            # Above 200K: 50,000*$4 + 200,000*$0.40 + 100*$18
            0.2818,
            id="gemini-3.1-pro-long-prompt",
        ),
        pytest.param(
            "google",
            "gemini-3.5-flash",
            _gemini(10_000, 0, cachedContentTokenCount=8_000),
            None,
            10_000,
            # No documented cached rate: 10,000*$1.50
            0.015,
            id="no-documented-cached-rate",
        ),
    ],
)
def test_reported_cache_usage_is_billed_at_the_documented_rates(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    body: dict[str, Any],
    tools: ToolConfig | None,
    input_tokens: int,
    cost_usd: float,
) -> None:
    result = _complete(monkeypatch, provider, model, body, tools)

    assert result.input_tokens == input_tokens
    assert result.cost_usd == pytest.approx(cost_usd, rel=1e-9)


@pytest.mark.parametrize(
    "cached", [None, True, -5, 1.5, "many", [], 12_001, 10**30], ids=lambda value: repr(value)[:8]
)
def test_an_unusable_cached_count_bills_the_full_input_rate(
    monkeypatch: pytest.MonkeyPatch, cached: object
) -> None:
    body = _chat(12_000, 500, cached_tokens=cached)

    result = _complete(monkeypatch, "openai", "gpt-6.2-sol", body)

    assert result.cost_usd == pytest.approx(0.029)  # 12,000*$2 + 500*$10
    assert result.prompt_cache.cached_tokens == 0


def test_reads_that_do_not_fit_beside_the_writes_are_not_discounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _chat(12_000, 0, cached_tokens=8_000, cache_write_tokens=7_000)

    result = _complete(monkeypatch, "openai", "gpt-6.2-sol", body)

    assert result.cost_usd == pytest.approx(0.0275)  # 5,000*$2 + 7,000*$2.50


@pytest.mark.parametrize("junk", [None, -1, False, 10**30])
def test_unusable_anthropic_counts_leave_the_reported_input_alone(
    monkeypatch: pytest.MonkeyPatch, junk: object
) -> None:
    body = _claude(1_000, 100, cache_read_input_tokens=junk, cache_creation_input_tokens=junk)

    result = _complete(monkeypatch, "anthropic", OPUS, body)

    assert result.input_tokens == 1_000
    assert result.cost_usd == pytest.approx(0.006)  # 1,000*$4 + 100*$20


@dataclass
class _Gateway:
    """The HTTP API routing every request to one model on the real adapters."""

    client: TestClient
    router: NexusRouter
    audit_path: Path

    def post(self, path: str, **extra: object) -> httpx.Response:
        prompt = "Draft a reply."
        body: dict[str, object] = {"max_tokens": 1_000, "messages": [_user(prompt)]}
        if path == "/v1/responses":
            body = {"input": prompt}
        headers = {"X-Router-Strategy": "failover-priority", **extra.pop("headers", {})}  # type: ignore[dict-item]
        response = self.client.post(path, json={"model": "auto", **body, **extra}, headers=headers)
        assert response.status_code == 200, response.text
        return response

    def audit(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.audit_path.read_text("utf-8").splitlines()]

    def spend(self) -> dict[str, Any]:
        body: dict[str, Any] = self.client.get("/v1/spend").json()
        return body


def _user(text: str) -> dict[str, str]:
    return {"role": "user", "content": text}


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Gateway]:
    """Build a gateway whose providers answer with one recorded-shape payload."""

    def build(
        model: str,
        body: dict[str, Any],
        *,
        budget_cap_usd: float = 25.0,
        at: datetime | None = None,
        row: ModelCandidate | None = None,
        response_cache: bool = False,
    ) -> _Gateway:
        settings = RouterSettings(
            audit_log_path=str(tmp_path / "audit-log.jsonl"),
            spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
            idempotency_path=str(tmp_path / "idempotency.sqlite3"),
            feedback_path=str(tmp_path / "feedback.sqlite3"),
            budget_cap_usd=budget_cap_usd,
            failover_priority=[model],
        )
        catalog = default_model_catalog() | ({model: row} if row else {})
        registry = AdapterRegistry(_adapters())
        clock = (lambda: at) if at else None
        router = NexusRouter(settings, registry, model_catalog=catalog, clock=clock)
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
        )
        cache = ResponseCache(enabled=response_cache)
        ledger = SpendLedger(settings.spend_ledger_path)
        _answer_with(monkeypatch, body)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
        monkeypatch.setattr(main, "get_router", lambda: router)
        monkeypatch.setattr(main, "get_response_cache", lambda: cache)
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_spend_ledger", lambda: ledger)
        return _Gateway(TestClient(main.app), router, Path(settings.audit_log_path))

    return build


def _cached_token_metric(model: str) -> float:
    labels = {"provider": "anthropic", "model": model}
    return REGISTRY.get_sample_value("provider_cached_tokens_total", labels) or 0.0


def test_each_api_reports_cached_tokens_in_its_own_shape(
    gateway: Callable[..., _Gateway],
) -> None:
    gw = gateway(OPUS, CLAUDE_CACHED)

    chat = gw.post("/v1/chat/completions").json()["usage"]
    responses = gw.post("/v1/responses").json()["usage"]
    messages = gw.post("/v1/messages").json()["usage"]

    details = {"cached_tokens": 100_000, "cache_write_tokens": 2_000}
    assert chat == {
        "prompt_tokens": 102_050,
        "completion_tokens": 400,
        "total_tokens": 102_450,
        "prompt_tokens_details": details,
    }
    assert responses["input_tokens"] == 102_050
    assert responses["input_tokens_details"] == details
    assert messages == {
        "input_tokens": 50,
        "cache_creation_input_tokens": 2_000,
        "cache_read_input_tokens": 100_000,
        "output_tokens": 400,
    }


def test_streams_report_and_bill_cached_tokens(gateway: Callable[..., _Gateway]) -> None:
    gw = gateway(OPUS, CLAUDE_CACHED)

    messages = gw.post("/v1/messages", stream=True).text
    responses = gw.post("/v1/responses", stream=True).text

    events = [json.loads(line[6:]) for line in messages.splitlines() if line.startswith("data: {")]
    (delta,) = [event for event in events if event["type"] == "message_delta"]
    assert delta["usage"]["input_tokens"] == 50
    assert delta["usage"]["cache_read_input_tokens"] == 100_000
    events = [json.loads(line[6:]) for line in responses.splitlines() if line.startswith("data: {")]
    completed = events[-1]["response"]["usage"]
    assert completed["input_tokens_details"]["cached_tokens"] == 100_000
    assert gw.spend()["total_cost_usd"] == pytest.approx(2 * CLAUDE_CACHED_USD)


def test_ledger_audit_log_and_metric_record_the_discounted_cost(
    gateway: Callable[..., _Gateway],
) -> None:
    gw = gateway(OPUS, CLAUDE_CACHED)
    before = _cached_token_metric(OPUS)

    router_block = gw.post("/v1/chat/completions").json()["router"]

    assert router_block["cost_usd"] == pytest.approx(CLAUDE_CACHED_USD)
    spend = gw.spend()
    assert spend["total_cost_usd"] == pytest.approx(CLAUDE_CACHED_USD)
    assert spend["prompt_cache"] == {
        "cached_tokens": 100_000,
        "cache_write_tokens": 2_000,
        "savings_usd": pytest.approx(CLAUDE_FULL_USD - CLAUDE_CACHED_USD),
    }
    (line,) = gw.audit()
    assert line["token_cost"] == pytest.approx(CLAUDE_CACHED_USD)
    assert (line["cached_tokens"], line["cache_write_tokens"]) == (100_000, 2_000)
    assert _cached_token_metric(OPUS) - before == 100_000


def test_a_request_without_cache_usage_keeps_its_audit_line(
    gateway: Callable[..., _Gateway],
) -> None:
    gw = gateway(OPUS, _claude(1_000, 100))

    gw.post("/v1/chat/completions")

    (line,) = gw.audit()
    assert not {key for key in line if "cache" in key}
    assert gw.spend()["prompt_cache"]["savings_usd"] == 0


def test_a_cache_write_costs_more_than_plain_input(gateway: Callable[..., _Gateway]) -> None:
    gw = gateway(OPUS, _claude(0, 0, cache_creation_input_tokens=10_000))

    gw.post("/v1/chat/completions")

    spend = gw.spend()
    assert spend["total_cost_usd"] == pytest.approx(0.05)  # 10,000*$5, not 10,000*$4
    assert spend["prompt_cache"]["savings_usd"] == pytest.approx(-0.01)


@pytest.mark.parametrize("replay", ["idempotency-key", "gateway-response-cache"])
def test_a_replayed_answer_is_not_billed_or_counted_again(
    gateway: Callable[..., _Gateway], replay: str
) -> None:
    gw = gateway(OPUS, CLAUDE_CACHED, response_cache=replay == "gateway-response-cache")
    headers = {"Idempotency-Key": "retry-1"} if replay == "idempotency-key" else {}
    first = gw.post("/v1/chat/completions", headers=headers).json()
    counted = _cached_token_metric(OPUS)

    second = gw.post("/v1/chat/completions", headers=headers).json()

    assert second["usage"] == first["usage"]
    assert gw.spend()["request_count"] == 1
    assert gw.spend()["prompt_cache"]["cached_tokens"] == 100_000
    assert _cached_token_metric(OPUS) == counted


def test_the_budget_check_before_dispatch_assumes_no_cache_hit(
    gateway: Callable[..., _Gateway],
) -> None:
    """About 10,000 prompt tokens cost $0.04 at the full rate and $0.002 from the cache."""
    gw = gateway(OPUS, CLAUDE_CACHED, budget_cap_usd=0.03)

    refused = gw.client.post(
        "/v1/chat/completions",
        json={"messages": [_user("word " * 8_000)], "max_tokens": 100},
        headers={"X-Router-Strategy": "failover-priority"},
    )

    assert refused.status_code == 402
    assert gw.spend()["request_count"] == 0


@pytest.mark.parametrize(
    ("model", "at", "cost_usd"),
    [
        # 20,000*$0.75 + 80,000*$0.075 + 20,000*$3.75
        pytest.param(
            "gemini-3.8-flash", datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), 0.096, id="before"
        ),
        # 20,000*$1.50 + 80,000*$0.15 + 20,000*$7.50
        pytest.param("gemini-3.8-flash", datetime(2027, 1, 1, tzinfo=UTC), 0.192, id="after"),
        # 20,000*$4 + 80,000*$0.20 + 20,000*$20
        pytest.param("gemini-4-carbon", datetime(2026, 12, 31, tzinfo=UTC), 0.496, id="carbon"),
    ],
)
def test_the_cached_rate_changes_with_a_dated_list_price(
    gateway: Callable[..., _Gateway], model: str, at: datetime, cost_usd: float
) -> None:
    gw = gateway(model, _gemini(100_000, 20_000, cachedContentTokenCount=80_000), at=at)

    gw.post("/v1/chat/completions")

    assert gw.spend()["total_cost_usd"] == pytest.approx(cost_usd)


def _custom_row(**prices: object) -> ModelCandidate:
    return ModelCandidate.model_validate(
        {
            "model": CUSTOM,
            "provider": "openai",
            "quality_score": 0.9,
            "input_cost_per_1k": 0.003,
            "output_cost_per_1k": 0.012,
            "supports_domains": {DomainTag.GENERAL},
            **prices,
        }
    )


@pytest.mark.parametrize(
    ("prices", "cost_usd"),
    [
        # 10,000*$3
        pytest.param({}, 0.030, id="no-cached-price"),
        # 2,000*$3 + 8,000*$0.30
        pytest.param({"cached_input_cost_per_1k": 0.0003}, 0.0084, id="cached-price"),
        # The long-prompt tier has no cached price of its own: 10,000*$6
        pytest.param(
            {
                "cached_input_cost_per_1k": 0.0003,
                "long_prompt_pricing": LongPromptPricing(
                    threshold_tokens=9_000, input_cost_per_1k=0.006, output_cost_per_1k=0.012
                ),
            },
            0.060,
            id="tier-without-cached-price",
        ),
    ],
)
def test_custom_models_bill_the_operators_prices(
    gateway: Callable[..., _Gateway], prices: dict[str, object], cost_usd: float
) -> None:
    gw = gateway(CUSTOM, _chat(10_000, 0, cached_tokens=8_000), row=_custom_row(**prices))

    gw.post("/v1/chat/completions")

    assert gw.spend()["total_cost_usd"] == pytest.approx(cost_usd)


def test_a_cached_price_above_the_input_price_is_refused() -> None:
    with pytest.raises(ValidationError, match="must not exceed input_cost_per_1k"):
        _custom_row(cached_input_cost_per_1k=0.3)


def test_cache_discounts_do_not_lower_the_cost_anomaly_baseline(
    gateway: Callable[..., _Gateway],
) -> None:
    """Otherwise the first request after a run of cache hits would look like a cost spike."""
    gw = gateway(OPUS, CLAUDE_CACHED)

    gw.post("/v1/chat/completions")

    mean = gw.router._cost_anomaly_stats.mean()
    assert mean == pytest.approx(CLAUDE_FULL_USD / 102_450 * 1_000)


def test_an_older_ledger_gains_the_columns_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE spend_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "request_id TEXT NOT NULL, tenant TEXT NOT NULL, provider TEXT NOT NULL, "
            "model TEXT NOT NULL, cost_usd REAL NOT NULL, input_tokens INTEGER NOT NULL, "
            "output_tokens INTEGER NOT NULL, recorded_at REAL NOT NULL, api_key_id TEXT)"
        )
        connection.execute(
            "INSERT INTO spend_events VALUES (1, 'old', 't', 'openai', 'm', 0.5, 10, 1, 1.0, NULL)"
        )

    ledger = SpendLedger(path)
    ledger.record(
        request_id="new",
        tenant="t",
        provider="openai",
        model="m",
        cost_usd=0.25,
        cached_tokens=8,
        prompt_cache_savings_usd=0.1,
    )

    summary = SpendLedger(path).summary()
    assert (summary.total_cost_usd, summary.request_count) == (pytest.approx(0.75), 2)
    assert (summary.cached_tokens, summary.prompt_cache_savings_usd) == (8, pytest.approx(0.1))


def _stream_request() -> RouterRequest:
    return RouterRequest(
        request_id="stream-1",
        messages=[ChatMessage(content="Hi")],
        strategy=RoutingStrategyName.FAILOVER_PRIORITY,
        stream=True,
    )


async def test_a_client_that_stops_reading_is_still_charged(
    gateway: Callable[..., _Gateway],
) -> None:
    """The built-in adapters hold the whole answer before the first chunk is sent."""
    gw = gateway(OPUS, CLAUDE_CACHED)
    counted = _cached_token_metric(OPUS)
    chunks = gw.router.complete_stream(_stream_request())

    assert (await anext(chunks))[1] == "ok"
    await chunks.aclose()

    spend = gw.spend()
    assert (spend["request_count"], spend["total_cost_usd"]) == (
        1,
        pytest.approx(CLAUDE_CACHED_USD),
    )
    assert len(gw.audit()) == 1
    assert _cached_token_metric(OPUS) - counted == 100_000


async def test_a_stream_read_to_the_end_is_charged_once(gateway: Callable[..., _Gateway]) -> None:
    gw = gateway(OPUS, CLAUDE_CACHED)
    request = _stream_request()

    text = [chunk async for _, chunk in gw.router.complete_stream(request)]

    assert text == ["ok"]
    assert gw.spend()["request_count"] == len(gw.audit()) == 1


def test_message_start_carries_the_reported_prompt_usage(
    gateway: Callable[..., _Gateway],
) -> None:
    """Clients that read input counts only from ``message_start`` get the real ones."""
    gw = gateway(OPUS, CLAUDE_CACHED)

    lines = gw.post("/v1/messages", stream=True).text.splitlines()

    start = json.loads(next(line for line in lines if line.startswith("data: "))[6:])
    assert start["message"]["usage"] == {
        "input_tokens": 50,
        "cache_creation_input_tokens": 2_000,
        "cache_read_input_tokens": 100_000,
        "output_tokens": 0,
    }


def _with_total(body: dict[str, Any], total: int) -> dict[str, Any]:
    return {**body, "usage": {**body["usage"], "total_tokens": total}}


# About 10,000 prompt tokens by the router's estimate of four characters each.
LONG_PROMPT = "word " * 8_000


@pytest.mark.parametrize(
    ("model", "body", "input_tokens", "cost_usd"),
    [
        # A negative count is no count: at least the 100,000 cached tokens, at $4.
        pytest.param(
            OPUS, _claude(-100_000, 0, cache_read_input_tokens=100_000), 100_000, 0.4, id="negative"
        ),
        # More than the context window: the 10,000-token estimate at $4, plus 400*$20.
        pytest.param(
            OPUS, _claude(50, 400, cache_creation_input_tokens=1_500_000), 10_000, 0.048, id="write"
        ),
        pytest.param(OPUS, _claude(1_500_000, 400), 10_000, 0.048, id="uncached"),
        # Each count fits the window, their sum does not: the reported 600,000 at $4.
        pytest.param(
            OPUS, _claude(600_000, 0, cache_read_input_tokens=600_000), 600_000, 2.4, id="sum"
        ),
        # No usable total either: the estimate at $2, plus 500*$10.
        pytest.param(
            "gpt-6.2-sol", _chat(None, 500, cached_tokens=8_192), 10_000, 0.025, id="null"
        ),
        pytest.param("kimi-k3.1-pro", _chat("many", 500), 10_000, 0.025, id="text"),
        # Every request has a prompt, so a total equal to the output left it out.
        pytest.param(
            "gpt-6.2-sol", _with_total(_chat(None, 500), 500), 10_000, 0.025, id="total-is-output"
        ),
        # The estimate at $3, plus 100*$15.
        pytest.param("gemini-4-neon", _gemini(None, 100), 10_000, 0.0315, id="gemini"),
    ],
)
def test_an_unusable_input_count_is_estimated_and_marked(
    gateway: Callable[..., _Gateway],
    model: str,
    body: dict[str, Any],
    input_tokens: int,
    cost_usd: float,
) -> None:
    gw = gateway(model, body)

    usage = gw.post("/v1/chat/completions", messages=[_user(LONG_PROMPT)]).json()["usage"]

    assert usage["prompt_tokens"] == input_tokens
    assert usage["prompt_tokens_details"]["cached_tokens"] == 0
    assert gw.spend()["total_cost_usd"] == pytest.approx(cost_usd)
    assert gw.audit()[0]["usage_estimated"] is True


@pytest.mark.parametrize(
    ("model", "body"),
    [
        ("gemini-4-neon", _gemini(0, None)),
        ("gemini-4-neon", _gemini(1_000, None, totalTokenCount=1_000)),
        ("gpt-6.2-sol", _with_total(_chat(1_000, None), 1_000)),
    ],
    ids=["gemini-no-total", "gemini-total-is-prompt", "openai-total-is-prompt"],
)
def test_an_answer_with_text_never_counts_zero_output_tokens(
    gateway: Callable[..., _Gateway], model: str, body: dict[str, Any]
) -> None:
    gw = gateway(model, body)

    usage = gw.post("/v1/chat/completions").json()["usage"]

    assert usage["completion_tokens"] == 1  # "ok"
    assert gw.audit()[0]["usage_estimated"] is True


def test_a_missing_output_count_is_estimated_from_the_answer(
    gateway: Callable[..., _Gateway],
) -> None:
    body = _claude(1_000, 0)
    body["usage"]["output_tokens"] = None
    body["content"] = [{"type": "text", "text": "word" * 100}]
    gw = gateway(OPUS, body)

    usage = gw.post("/v1/chat/completions").json()["usage"]

    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (1_000, 100)
    assert gw.spend()["total_cost_usd"] == pytest.approx(0.006)  # 1,000*$4 + 100*$20


@pytest.mark.parametrize(
    ("model", "body", "input_tokens", "cost_usd"),
    [
        # 8,192*$2 + 500*$10
        ("gpt-6.2-sol", _chat(None, 500, cached_tokens=8_192), 8_192, 0.021384),
        ("kimi-k3.1-pro", _chat(None, 500, cached_tokens=8_192), 8_192, 0.021384),
        # 8,192*$3 + 500*$15
        ("gemini-4-neon", _gemini(None, 500, cachedContentTokenCount=8_192), 8_192, 0.032076),
        # More than the model accepts, so only the estimate of "Draft a reply." counts.
        ("gpt-6.2-sol", _chat(None, 500, cached_tokens=1_900_000), 3, 0.005006),
    ],
    ids=["openai", "kimi", "google", "above-the-window"],
)
def test_an_estimated_prompt_is_at_least_the_reported_cache_use(
    gateway: Callable[..., _Gateway],
    model: str,
    body: dict[str, Any],
    input_tokens: int,
    cost_usd: float,
) -> None:
    gw = gateway(model, body)

    usage = gw.post("/v1/chat/completions").json()["usage"]

    assert usage["prompt_tokens"] == input_tokens
    assert usage["prompt_tokens_details"]["cached_tokens"] == 0
    assert gw.spend()["total_cost_usd"] == pytest.approx(cost_usd)


def test_reported_thinking_is_billed_when_the_answer_count_is_missing(
    gateway: Callable[..., _Gateway],
) -> None:
    gw = gateway("gemini-4-neon", _gemini(1_000, None, thoughtsTokenCount=3_000))

    usage = gw.post("/v1/chat/completions").json()["usage"]

    assert usage["completion_tokens"] == 3_001  # "ok" is estimated at one token.
    assert gw.spend()["total_cost_usd"] == pytest.approx(0.048015)  # 1,000*$3 + 3,001*$15
    assert gw.audit()[0]["usage_estimated"] is True


@pytest.mark.parametrize(
    ("model", "body", "total_field"),
    [
        ("gpt-6.2-sol", _chat(None, 0, cached_tokens=8_192), "total_tokens"),
        ("gemini-4-neon", _gemini(None, 0, cachedContentTokenCount=8_192), "totalTokenCount"),
    ],
    ids=["openai", "google"],
)
def test_a_missing_input_count_is_recovered_from_the_total(
    gateway: Callable[..., _Gateway], model: str, body: dict[str, Any], total_field: str
) -> None:
    usage_key = "usage" if "usage" in body else "usageMetadata"
    gw = gateway(model, {**body, usage_key: {**body[usage_key], total_field: 10_000}})

    usage = gw.post("/v1/chat/completions").json()["usage"]

    assert usage["prompt_tokens"] == 10_000
    assert usage["prompt_tokens_details"]["cached_tokens"] == 8_192
    assert "usage_estimated" not in gw.audit()[0]


def test_a_reported_zero_is_not_an_estimate(gateway: Callable[..., _Gateway]) -> None:
    gw = gateway("gpt-6.2-sol", _chat(0, 0))

    gw.post("/v1/chat/completions")

    assert gw.spend()["total_cost_usd"] == 0
    assert "usage_estimated" not in gw.audit()[0]


@pytest.mark.parametrize(
    "junk", ["\u00b2", "9" * 4_400, "\u0661"], ids=["squared", "long", "arabic"]
)
def test_malformed_digits_never_cause_a_second_paid_call(
    gateway: Callable[..., _Gateway], junk: str
) -> None:
    gw = gateway("gpt-6.2-sol", _chat(12_000, 500, cached_tokens=junk))

    answer = gw.post("/v1/chat/completions").json()

    assert answer["model"] == "gpt-6.2-sol"
    assert gw.spend()["total_cost_usd"] == pytest.approx(0.029)  # 12,000*$2 + 500*$10


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("model", "at", "cap_usd", "status"),
    [
        # 10,000*$2 + 100*$10 = $0.021, or $0.026 when OpenAI stores the prompt at $2.50.
        pytest.param("gpt-6.2-sol", datetime(2026, 12, 31, tzinfo=UTC), 0.022, 402, id="openai"),
        pytest.param("gpt-6.2-sol", datetime(2026, 12, 31, tzinfo=UTC), 0.027, 200, id="fits"),
        # 10,000*$3 + 100*$15 = $0.0315, or $0.039 once Google charges $3.75 for storing it.
        pytest.param("gemini-4-neon", datetime(2027, 1, 11, tzinfo=UTC), 0.035, 200, id="free"),
        pytest.param("gemini-4-neon", datetime(2027, 1, 12, tzinfo=UTC), 0.035, 402, id="paid"),
        # Claude stores nothing unless asked: 10,000*$4 + 100*$20 = $0.042.
        pytest.param(OPUS, datetime(2026, 12, 31, tzinfo=UTC), 0.043, 200, id="claude"),
    ],
)
def test_the_budget_check_includes_automatic_cache_writes(
    gateway: Callable[..., _Gateway],
    model: str,
    at: datetime,
    cap_usd: float,
    status: int,
    stream: bool,
) -> None:
    body = {OPUS: _claude(1, 1), "gemini-4-neon": _gemini(1, 1)}.get(model, _chat(1, 1))
    gw = gateway(model, body, budget_cap_usd=cap_usd, at=at)

    response = gw.client.post(
        "/v1/messages",
        json={
            "model": "auto",
            "messages": [_user(LONG_PROMPT)],
            "max_tokens": 100,
            "stream": stream,
        },
        headers={"X-Router-Strategy": "failover-priority"},
    )

    assert response.status_code == status


@pytest.mark.parametrize(
    ("provider", "model", "body", "cost_usd"),
    [
        # 1,000*$2 + 4,000*$0.10 + 7,000*$2.50 + 500*$10
        pytest.param(
            "openai",
            "gpt-6.2-sol",
            _chat(
                12_000,
                500,
                cached_tokens=4_000,
                cache_write_tokens=7_000,
                cache_write_tokens_details={"ttl_30m_tokens": 0, "ttl_12h_tokens": 13_000},
            ),
            0.0249,
            id="openai",
        ),
        # 1,000*$4 + 2,000*$5
        pytest.param(
            "anthropic",
            OPUS,
            _claude(
                1_000,
                0,
                cache_creation_input_tokens=2_000,
                cache_creation={"ephemeral_1h_input_tokens": 9_000},
            ),
            0.014,
            id="anthropic",
        ),
        # An explicit total of zero wins over the split: 1,000*$4
        pytest.param(
            "anthropic",
            OPUS,
            _claude(
                1_000,
                0,
                cache_creation_input_tokens=0,
                cache_creation={"ephemeral_5m_input_tokens": 500},
            ),
            0.004,
            id="explicit-zero",
        ),
    ],
)
def test_a_split_that_contradicts_the_total_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    body: dict[str, Any],
    cost_usd: float,
) -> None:
    result = _complete(monkeypatch, provider, model, body)

    assert result.cost_usd == pytest.approx(cost_usd)


def test_a_catalog_priced_row_follows_the_dated_cached_rate(
    gateway: Callable[..., _Gateway],
) -> None:
    """The row bills 20,000*$1.50 + 80,000*$0.15 + 20,000*$7.50 from 2027-01-01."""
    row = _custom_row(
        model="gemini-3.8-flash",
        input_cost_per_1k=0.00075,
        output_cost_per_1k=0.00375,
        cached_input_cost_per_1k=0.000075,
    )
    body = _chat(100_000, 20_000, cached_tokens=80_000)
    gw = gateway(row.model, body, row=row, at=datetime(2027, 1, 1, tzinfo=UTC))

    gw.post("/v1/chat/completions")

    assert gw.spend()["total_cost_usd"] == pytest.approx(0.192)
