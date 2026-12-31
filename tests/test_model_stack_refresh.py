"""Regression tests for the November 2026 provider model refresh.

Pins the behaviour nexus needs for the current OpenAI GPT-6.2 / GPT-6, Anthropic
Claude 5.5 / Fable 5.2, Google Gemini 4 / 3.x and Kimi K3.x line-ups: tier
classification, provider parameter compatibility, list prices, and catalog/adapter
consistency.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from adapters.anthropic import AnthropicAdapter
from adapters.base import BaseProviderAdapter
from adapters.google import GoogleGeminiAdapter
from adapters.mock import MockProviderAdapter
from adapters.moonshot import MoonshotAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from router.config import RouterSettings, default_model_catalog
from router.engine import NexusRouter
from router.model_ids import GEMINI_PRO_MODEL, OPENAI_BALANCED_MODEL
from router.schemas import (
    ChatMessage,
    DomainTag,
    FunctionDefinition,
    LatencyRequirement,
    RouterRequest,
    RoutingStrategyName,
    TaskSignals,
    ToolConfig,
    ToolDefinition,
)
from router.strategies import (
    LongContextPreferStrategy,
    ModelTier,
    MultimodalInputPreferStrategy,
    StreamingPreferStrategy,
    StructuredOutputPreferStrategy,
    TokenBudgetStrategy,
    ToolCallingPreferStrategy,
    infer_model_tier,
)
from safety.circuit_breaker import CircuitBreakerRegistry
from safety.model_deprecation import ModelDeprecationGuard

CURRENT_MODELS = {
    "openai": ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"),
    "anthropic": ("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"),
    "google": (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
    ),
    "moonshot": ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3.2-flash", "kimi-k3"),
}
# A general prompt that no rule-based rule claims, so an explicit model is honored.
GENERAL_PROMPT = (
    "Design a multi-region failover strategy for a payments platform: compare "
    "active-active, active-passive, and pilot-light architectures, analyze cost, "
    "latency, and consistency trade-offs, and recommend one with a phased rollout plan."
)
# Superseded, not deprecated: still served by the provider, so still priced.
# Gemini 4 Argon is deprecated (2026-12-01) but answered with Gemini 4 Carbon from
# 2026-12-15 at Carbon's price, so it stays priced for catalogs that still list it.
SUPERSEDED_MODELS = {
    "openai": ("gpt-6.2-astra", "gpt-6-astra", "gpt-6.1-sol"),
    "anthropic": ("claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5"),
    "google": ("gemini-4-hydrogen", "gemini-4-argon"),
}
PRICED_MODELS = [
    (provider, model)
    for models_by_provider in (CURRENT_MODELS, SUPERSEDED_MODELS)
    for provider, models in models_by_provider.items()
    for model in models
]
# USD per 1M tokens (input, output) verified against provider pricing pages on 2026-12-13;
# every Google row re-checked, and Gemini Helium added, on 2026-12-24.
# Gemini 4 Carbon and Argon rose to $4 / $20 on 2026-12-01 (via PRICE_SCHEDULE).
LIST_PRICES: dict[str, tuple[float, float]] = {
    "gpt-6.3-astra": (8.0, 40.0),
    "gpt-6.2-astra": (8.0, 40.0),
    "gpt-6.2-sol": (2.0, 10.0),
    "gpt-6-astra": (10.0, 50.0),
    "gpt-6.1-sol": (2.0, 10.0),
    "gpt-6.1-terra": (1.0, 5.0),
    "gpt-6-luna": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "gemini-4-carbon": (2.0, 10.0),
    "gemini-4-argon": (2.0, 10.0),
    "gemini-4-neon": (3.0, 15.0),
    "gemini-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "kimi-k3.1-pro": (2.0, 10.0),
    "kimi-k3.1-pro-highspeed": (4.0, 20.0),
    # Added, and every Kimi row re-checked, on 2026-12-29.
    "kimi-k3.2-flash": (0.30, 1.20),
    "kimi-k3": (3.0, 15.0),
}


def _adapters() -> dict[str, BaseProviderAdapter]:
    return {
        "openai": OpenAIAdapter(api_key="test-key", timeout_seconds=5.0),
        "anthropic": AnthropicAdapter(api_key="test-key", timeout_seconds=5.0),
        "google": GoogleGeminiAdapter(api_key="test-key", timeout_seconds=5.0),
        "moonshot": MoonshotAdapter(
            api_key="test-key", base_url="https://api.moonshot.ai/v1", timeout_seconds=5.0
        ),
    }


async def _captured_payload(
    module: str, adapter: BaseProviderAdapter, model: str
) -> dict[str, object]:
    captured: dict[str, dict[str, object]] = {}

    async def fake_post(*args: object, **kwargs: object) -> MagicMock:
        del args
        payload = kwargs.get("json")
        assert isinstance(payload, dict)
        captured["json"] = payload
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "content": [{"type": "text", "text": "ok"}],
            "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        return response

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = fake_post
    with patch(f"adapters.{module}.httpx.AsyncClient", return_value=client):
        await adapter.complete(model, [ChatMessage(role="user", content="Hi.")], max_tokens=64)
    return captured["json"]


@pytest.mark.parametrize(
    ("model", "tier"),
    [
        ("gpt-6-astra", ModelTier.FRONTIER),
        ("gpt-6.1-sol", ModelTier.FRONTIER),
        ("gpt-6.1-terra", ModelTier.MID),
        ("gpt-6-luna", ModelTier.ECONOMY),
        ("claude-fable-5-1", ModelTier.FRONTIER),
        ("claude-opus-5-5", ModelTier.FRONTIER),
        ("claude-sonnet-5-5", ModelTier.FRONTIER),
        ("claude-haiku-5-5", ModelTier.MID),
        ("gemini-4-argon", ModelTier.FRONTIER),
        ("gemini-3.8-flash", ModelTier.ECONOMY),
        ("kimi-k3.1-pro", ModelTier.FRONTIER),
        ("kimi-k3.1-pro-highspeed", ModelTier.FRONTIER),
        # 2026-11-12 lineup: Fable 5.2 and Gemini 4 Carbon are flagships, Gemini 4
        # Hydrogen is Google's fast workhorse (the upgrade path from 3.8 Flash, priced
        # between it and the Gemini 4 frontier models), and Flash-Lite is the cheapest.
        ("claude-fable-5-2", ModelTier.FRONTIER),
        ("gemini-4-carbon", ModelTier.FRONTIER),
        ("gemini-4-hydrogen", ModelTier.MID),
        ("gemini-3.5-flash-lite", ModelTier.ECONOMY),
        # 2026-11-19 lineup: GPT-6.2 Astra / Sol succeed GPT-6 Astra / GPT-6.1 Sol in
        # the same tier (also behind a gateway prefix), and Gemini 4 Neon is
        # frontier-level ("quality close to Gemini 4 Carbon") at $3 / $15, twice
        # Hydrogen's price, so it sits with Carbon and Argon.
        ("gpt-6.2-astra", ModelTier.FRONTIER),
        ("gpt-6.2-sol", ModelTier.FRONTIER),
        ("openai/gpt-6.2-astra", ModelTier.FRONTIER),
        # 2026-12-13 lineup: GPT-6.3 Astra supersedes GPT-6.2 Astra as OpenAI's flagship.
        ("gpt-6.3-astra", ModelTier.FRONTIER),
        ("openai/gpt-6.3-astra", ModelTier.FRONTIER),
        ("gemini-4-neon", ModelTier.FRONTIER),
        # 2026-12-18: Gemini Helium succeeds Gemini 4 Hydrogen in the same tier and at
        # the same price. Its id has no "gemini-4" marker, so it needs its own.
        ("gemini-helium", ModelTier.MID),
        ("google/gemini-helium", ModelTier.MID),
        # December 2026: Kimi's first Flash model is an economy model, not a K3 frontier one.
        ("kimi-k3.2-flash", ModelTier.ECONOMY),
    ],
)
def test_infer_model_tier_classifies_current_lineups(model: str, tier: ModelTier) -> None:
    """Flagships classify as frontier, workhorses as mid, and flash / lite SKUs as economy."""
    assert infer_model_tier(model) is tier


@pytest.mark.parametrize("model", CURRENT_MODELS["openai"])
async def test_openai_adapter_sends_max_completion_tokens_for_gpt6(model: str) -> None:
    """GPT-6 chat completions take ``max_completion_tokens``, never legacy ``max_tokens``."""
    payload = await _captured_payload("openai", _adapters()["openai"], model)

    assert payload["max_completion_tokens"] == 64
    assert "max_tokens" not in payload


@pytest.mark.parametrize("model", CURRENT_MODELS["moonshot"])
async def test_moonshot_k3_payload_uses_max_completion_tokens_without_fixed_sampling(
    model: str,
) -> None:
    """Kimi K3.x: ``max_tokens`` is deprecated and fixed sampling params must be omitted."""
    payload = await _captured_payload("moonshot", _adapters()["moonshot"], model)

    assert payload["max_completion_tokens"] == 64
    assert "max_tokens" not in payload
    fixed = {"temperature", "top_p", "n", "presence_penalty", "frequency_penalty"}
    assert fixed.isdisjoint(payload)


@pytest.mark.parametrize(("provider", "model"), PRICED_MODELS)
def test_adapter_price_tables_match_provider_list_prices(provider: str, model: str) -> None:
    """Spend and budgets need real prices for every current model (unknown models cost $0)."""
    input_price, output_price = LIST_PRICES[model]

    # 10K tokens stays below every long-prompt pricing threshold.
    cost = _adapters()[provider].estimate_cost(model, 10_000, 10_000)

    assert cost == pytest.approx((input_price + output_price) * 10_000 / 1_000_000)


def test_gemini_4_carbon_replaces_the_deprecated_argon_in_every_default() -> None:
    """Google deprecated Gemini 4 Argon on 2026-12-01: Carbon, its replacement, is the pro role.

    No catalog role, default failover list, A/B arm, or canary names Argon any more.
    """
    settings = RouterSettings(_env_file=None)
    defaults = {
        settings.ab_model_a,
        settings.ab_model_b,
        settings.canary_stable_model,
        settings.canary_model,
        *settings.failover_priority,
    }

    assert GEMINI_PRO_MODEL == "gemini-4-carbon"
    assert settings.failover_priority == [
        "gpt-6.3-astra",
        "claude-opus-5-5",
        "gemini-4-carbon",
        "kimi-k3.1-pro",
    ]
    assert "gemini-4-argon" not in default_model_catalog()
    assert "gemini-4-argon" not in defaults
    pro = default_model_catalog()["gemini-4-carbon"]
    assert (pro.provider, pro.quality_score, pro.context_window) == ("google", 0.95, 1_048_576)


async def test_settings_that_still_name_gemini_4_argon_route_to_carbon(tmp_path: Path) -> None:
    """A ``.env`` written for the old default still starts: Argon settings route to Carbon.

    Strategies refuse A/B arms and canaries outside the catalog, so before this
    mapping a gateway configured with ``NEXUS_CANARY_MODEL=gemini-4-argon`` failed
    to build its router once Argon left the default catalog.
    """
    settings = RouterSettings(
        _env_file=None,
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        ab_model_b="gemini-4-argon",
        canary_model="gemini-4-argon",
        failover_priority=["gemini-4-argon", "gemini-4-carbon", "kimi-k3.1-pro"],
    )
    providers = ("openai", "anthropic", "google", "moonshot")
    registry = AdapterRegistry({provider: MockProviderAdapter(provider) for provider in providers})

    with capture_logs() as logs:
        router = NexusRouter(settings, registry)
    response = await router.complete(
        RouterRequest(
            request_id="argon-settings",
            messages=[ChatMessage(content="Draft a reply.")],
            strategy=RoutingStrategyName.FAILOVER_PRIORITY,
        )
    )

    assert response.model_used == "gemini-4-carbon"
    substitutions = sorted(
        (entry["setting"], entry["model"], entry["successor"])
        for entry in logs
        if entry["event"] == "former_catalog_model_setting"
    )
    assert substitutions == [
        ("NEXUS_AB_MODEL_B", "gemini-4-argon", "gemini-4-carbon"),
        ("NEXUS_CANARY_MODEL", "gemini-4-argon", "gemini-4-carbon"),
        ("NEXUS_FAILOVER_PRIORITY", "gemini-4-argon", "gemini-4-carbon"),
    ]


async def test_settings_that_still_name_gpt_6_2_astra_route_to_gpt_6_3_astra(
    tmp_path: Path,
) -> None:
    """A ``.env`` pinning ``gpt-6.2-astra`` still starts and routes to ``gpt-6.3-astra``."""
    settings = RouterSettings(
        _env_file=None,
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
        canary_model="gpt-6.2-astra",
        failover_priority=["gpt-6.2-astra", "claude-opus-5-5"],
    )
    providers = ("openai", "anthropic", "google", "moonshot")
    registry = AdapterRegistry({provider: MockProviderAdapter(provider) for provider in providers})

    with capture_logs() as logs:
        router = NexusRouter(settings, registry)
    response = await router.complete(
        RouterRequest(
            request_id="astra-62-settings",
            messages=[
                ChatMessage(
                    content=(
                        "Design a multi-region failover strategy for a payments platform: "
                        "compare active-active, active-passive, and pilot-light architectures, "
                        "analyze cost, latency, and consistency trade-offs, and recommend one "
                        "with a phased rollout plan."
                    )
                )
            ],
            requested_model="gpt-6.2-astra",
            strategy=RoutingStrategyName.RULE_BASED,
        )
    )
    failover = await router.complete(
        RouterRequest(
            request_id="astra-62-failover",
            messages=[ChatMessage(content="Draft a reply.")],
            strategy=RoutingStrategyName.FAILOVER_PRIORITY,
        )
    )

    assert response.model_used == "gpt-6.3-astra"
    assert failover.model_used == "gpt-6.3-astra"
    substitutions = sorted(
        (entry["setting"], entry["model"], entry["successor"])
        for entry in logs
        if entry["event"] == "former_catalog_model_setting"
    )
    assert substitutions == [
        ("NEXUS_CANARY_MODEL", "gpt-6.2-astra", "gpt-6.3-astra"),
        ("NEXUS_FAILOVER_PRIORITY", "gpt-6.2-astra", "gpt-6.3-astra"),
    ]


def test_default_catalog_routes_to_current_models_with_matching_prices() -> None:
    """Catalog cost priors must equal the adapter price tables for every default model."""
    adapters = _adapters()
    catalog = default_model_catalog()

    assert set(catalog) == {
        "gpt-6.3-astra",
        "gpt-6.2-sol",
        "gpt-6-luna",
        "claude-opus-5-5",
        "claude-haiku-5-5",
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-3.8-flash",
        "kimi-k3.1-pro",
    }
    for model, candidate in catalog.items():
        expected = adapters[candidate.provider].estimate_cost(model, 1_000, 1_000)
        assert candidate.estimate_cost(1_000, 1_000) == pytest.approx(expected), model


async def test_opt_in_kimi_flash_serves_tool_requests_at_list_price(tmp_path: Path) -> None:
    """A catalog row is all an operator adds to pin Kimi K3.2 Flash, tools included.

    Without built-in capabilities the tool gate skipped the model, so a request that
    named it and offered a tool was answered by another model.
    """
    catalog = default_model_catalog()
    catalog["kimi-k3.2-flash"] = catalog["kimi-k3.1-pro"].model_copy(
        update={
            "model": "kimi-k3.2-flash",
            "quality_score": 0.70,
            "input_cost_per_1k": 0.0003,
            "output_cost_per_1k": 0.0012,
        }
    )
    adapters: dict[str, BaseProviderAdapter] = {
        name: MockProviderAdapter(name) for name in ("openai", "anthropic", "google")
    }
    adapters["moonshot"] = _adapters()["moonshot"]
    router = NexusRouter(
        RouterSettings(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            spend_ledger_path=str(tmp_path / "spend.sqlite3"),
        ),
        AdapterRegistry(adapters),
        model_catalog=catalog,
    )
    provider_response = MagicMock(status_code=200)
    provider_response.json.return_value = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10_000, "completion_tokens": 2_000},
    }
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=provider_response)
    tool = ToolDefinition(function=FunctionDefinition(name="get_status"))

    with patch("adapters.moonshot.httpx.AsyncClient", return_value=client):
        response = await router.complete(
            RouterRequest(
                request_id="opt-in-kimi",
                messages=[ChatMessage(content=GENERAL_PROMPT)],
                requested_model="kimi-k3.2-flash",
                tool_config=ToolConfig(tools=(tool,)),
            )
        )

    assert response.model_used == "kimi-k3.2-flash"
    assert response.cost_usd == pytest.approx((10_000 * 0.30 + 2_000 * 1.20) / 1_000_000)
    # Kimi rejects any temperature, top_p, n or penalty other than its fixed value.
    payload = client.post.await_args.kwargs["json"]
    assert payload["model"] == "kimi-k3.2-flash"
    assert set(payload) == {"model", "messages", "max_completion_tokens", "tools"}


@pytest.mark.parametrize("model", ["gemini-helium", "gemini-4-hydrogen"])
async def test_opt_in_gemini_workhorses_serve_tool_requests_at_list_price(
    model: str, tmp_path: Path
) -> None:
    """A catalog row is all an operator adds to pin Helium or Hydrogen, tools included.

    Without built-in capabilities the tool gate skipped both models, so a request
    that named one and offered a tool was answered by another provider's model.
    """
    catalog = default_model_catalog()
    catalog[model] = catalog["gemini-4-neon"].model_copy(
        update={
            "model": model,
            "quality_score": 0.90,
            "input_cost_per_1k": 0.0015,
            "output_cost_per_1k": 0.0075,
        }
    )
    adapters: dict[str, BaseProviderAdapter] = {
        name: MockProviderAdapter(name) for name in ("openai", "anthropic", "moonshot")
    }
    adapters["google"] = _adapters()["google"]
    router = NexusRouter(
        RouterSettings(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            spend_ledger_path=str(tmp_path / "spend.sqlite3"),
        ),
        AdapterRegistry(adapters),
        model_catalog=catalog,
    )
    provider_response = MagicMock(status_code=200)
    provider_response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 10_000, "candidatesTokenCount": 2_000},
    }
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=provider_response)
    tool = ToolDefinition(function=FunctionDefinition(name="get_status"))

    with patch("adapters.google.httpx.AsyncClient", return_value=client):
        response = await router.complete(
            RouterRequest(
                request_id="opt-in",
                messages=[ChatMessage(content=GENERAL_PROMPT)],
                requested_model=model,
                tool_config=ToolConfig(tools=(tool,)),
            )
        )

    assert response.model_used == model
    assert response.cost_usd == pytest.approx((10_000 * 1.50 + 2_000 * 7.50) / 1_000_000)


@pytest.mark.parametrize(
    ("strategy_type", "method"),
    [
        (StructuredOutputPreferStrategy, "_supports_structured"),
        (ToolCallingPreferStrategy, "_supports_tools"),
        (StreamingPreferStrategy, "_supports_streaming"),
        (MultimodalInputPreferStrategy, "_supports_multimodal"),
    ],
)
def test_name_fallback_recognizes_gpt6_and_kimi_k3_models(
    strategy_type: type[StructuredOutputPreferStrategy]
    | type[ToolCallingPreferStrategy]
    | type[StreamingPreferStrategy]
    | type[MultimodalInputPreferStrategy],
    method: str,
) -> None:
    """Models outside the capability map still match the name-based fallbacks."""
    strategy = strategy_type(default_model_catalog(), CircuitBreakerRegistry(), capability_map={})
    request = RouterRequest(request_id="refresh", messages=[ChatMessage(content="hi")])

    for model in ("gpt-6.1-sol", "kimi-k3.1-pro-highspeed"):
        assert getattr(strategy, method)(model, request), model


@pytest.mark.parametrize(
    ("model", "replacement"),
    [
        ("kimi-k2", "kimi-k3.1-pro"),
        ("kimi-k2.6", "kimi-k3.1-pro"),
        ("kimi-k2.7-code", "kimi-k3.1-pro"),
        ("kimi-k2.7-code-highspeed", "kimi-k3.1-pro-highspeed"),
        ("moonshot-v1-128k", "kimi-k3.1-pro"),
        ("gpt-4o", "gpt-6.2-sol"),
        ("gpt-4o-mini", "gpt-6-luna"),
        ("gemini-1.5-pro", "gemini-4-carbon"),
        ("gemini-2.5-pro", "gemini-4-carbon"),
        ("gemini-2.5-flash", "gemini-3.5-flash-lite"),
        ("gemini-4-argon", "gemini-4-carbon"),
    ],
)
def test_deprecation_guard_points_retired_models_at_current_replacements(
    model: str, replacement: str
) -> None:
    """Kimi K2 is closed to new users and retires by end of 2026; replacements are current."""
    verdict = ModelDeprecationGuard().check(model)

    assert verdict.is_deprecated is True
    assert verdict.replacement == replacement
    assert verdict.severity == "warn"


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6.2-astra",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "claude-fable-5-1",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
    ],
)
def test_deprecation_guard_does_not_flag_superseded_models(model: str) -> None:
    """Superseded models the provider still serves stay supported.

    GPT-6.2 Astra and GPT-6 Astra (superseded by GPT-6.3 Astra), GPT-6.1 Sol
    (superseded by GPT-6.2 Sol), Fable 5.1 (superseded by 5.2), Gemini 4 Hydrogen
    (succeeded by Gemini Helium, no shutdown date) and 3.8 Flash (upgradable to Helium).
    """
    verdict = ModelDeprecationGuard().check(model)

    assert verdict.is_deprecated is False
    assert verdict.replacement is None


# (provider, model, threshold, base $/1M (in, out), long-prompt $/1M (in, out))
LONG_PROMPT_TIERS = [
    ("openai", "gpt-6.3-astra", 272_000, (8.0, 40.0), (16.0, 60.0)),
    ("openai", "gpt-6.2-astra", 272_000, (8.0, 40.0), (16.0, 60.0)),
    ("openai", "gpt-6.2-sol", 272_000, (2.0, 10.0), (4.0, 15.0)),
    ("openai", "gpt-6-astra", 272_000, (10.0, 50.0), (20.0, 75.0)),
    ("openai", "gpt-6.1-sol", 272_000, (2.0, 10.0), (4.0, 15.0)),
    ("openai", "gpt-6.1-terra", 272_000, (1.0, 5.0), (2.0, 7.5)),
    ("openai", "gpt-6-luna", 272_000, (0.10, 0.50), (0.20, 0.75)),
    ("anthropic", "claude-haiku-5-5", 100_000, (0.10, 0.50), (0.50, 2.50)),
    ("openai", "gpt-5.5", 272_000, (5.0, 30.0), (10.0, 45.0)),
    ("google", "gemini-3.1-pro-preview", 200_000, (2.0, 12.0), (4.0, 18.0)),
]


@pytest.mark.parametrize(("provider", "model", "threshold", "base", "long"), LONG_PROMPT_TIERS)
def test_long_prompt_pricing_applies_to_the_whole_request(
    provider: str,
    model: str,
    threshold: int,
    base: tuple[float, float],
    long: tuple[float, float],
) -> None:
    """Above a model's prompt-length threshold the whole request bills at the higher rates."""

    def usd(rates: tuple[float, float], input_tokens: int) -> float:
        return (input_tokens * rates[0] + 1_000 * rates[1]) / 1_000_000

    estimators = [lambda i, o: _adapters()[provider].estimate_cost(model, i, o)]
    catalog = default_model_catalog()
    if model in catalog:
        estimators.append(catalog[model].estimate_cost)

    for estimate in estimators:
        assert estimate(threshold, 1_000) == pytest.approx(usd(base, threshold))
        assert estimate(threshold + 1, 1_000) == pytest.approx(usd(long, threshold + 1))


def test_token_budget_respects_gpt6_max_input_tokens() -> None:
    """GPT-6 accepts at most 922K input tokens even though its window is 1.05M."""
    request = RouterRequest(
        request_id="huge-prompt",
        messages=[ChatMessage(content="hi")],
        token_budget=1_050_000,
        max_tokens=1_000,
    )
    signals = TaskSignals(
        complexity_score=0.5,
        domain_tag=DomainTag.GENERAL,
        latency_requirement=LatencyRequirement.BATCH,
        token_budget=1_050_000,
        prompt_tokens_estimate=1_020_000,
    )

    decision = TokenBudgetStrategy(default_model_catalog()).choose(request, signals)

    assert decision.chosen_model == GEMINI_PRO_MODEL


def test_long_context_prefer_caps_gpt6_at_max_input_tokens() -> None:
    """A 950K-token context request cannot be served by GPT-6's 922K input limit."""
    strategy = LongContextPreferStrategy(default_model_catalog(), CircuitBreakerRegistry())
    request = RouterRequest(
        request_id="long-context",
        messages=[ChatMessage(content="hi")],
        metadata={"min_context_tokens": 950_000},
    )
    signals = TaskSignals(
        complexity_score=0.5,
        domain_tag=DomainTag.GENERAL,
        latency_requirement=LatencyRequirement.BATCH,
        token_budget=4096,
        prompt_tokens_estimate=100,
    )

    decision = strategy.choose(request, signals)

    assert decision.chosen_model == GEMINI_PRO_MODEL
    assert "context 1048576" in decision.rationale


def test_gpt6_luna_is_structured_output_capable() -> None:
    """Luna supports structured outputs, so JSON-preferring routes must not skip it."""
    strategy = StructuredOutputPreferStrategy(default_model_catalog(), CircuitBreakerRegistry())
    request = RouterRequest(request_id="json", messages=[ChatMessage(content="hi")])

    assert strategy._supports_structured(OPENAI_BALANCED_MODEL, request)


# Keys each provider rejects (or ignores) for the current models: Claude 5.x returns
# 400 for temperature/top_p/top_k, GPT-6 rejects them unless reasoning effort is
# ``none`` (which GPT-6.2 rejects outright), Gemini 3.x/4 ignores them, and Kimi
# K3.x fixes them.
FORBIDDEN_SAMPLING_KEYS = {
    "openai": {"temperature", "top_p", "logprobs", "top_logprobs"},
    "anthropic": {"temperature", "top_p", "top_k"},
    "google": {"temperature", "topP", "topK", "top_p", "top_k"},
    "moonshot": {"temperature", "top_p", "n", "presence_penalty", "frequency_penalty"},
}


@pytest.mark.parametrize(("provider", "model"), PRICED_MODELS)
async def test_adapters_never_send_sampling_parameters(provider: str, model: str) -> None:
    """Provider payloads for current models carry no sampling parameters at all."""
    payload = await _captured_payload(provider, _adapters()[provider], model)
    generation_config = payload.get("generationConfig")
    sent_keys = set(payload) | (
        set(generation_config) if isinstance(generation_config, dict) else set()
    )

    assert FORBIDDEN_SAMPLING_KEYS[provider].isdisjoint(sent_keys)
