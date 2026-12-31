"""Tests for how adapters, routing, estimates, scrubbing, and caches treat images."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from adapters.anthropic import AnthropicAdapter
from adapters.base import BaseProviderAdapter, ProviderError
from adapters.google import GoogleGeminiAdapter
from adapters.mock import MockProviderAdapter
from adapters.moonshot import MoonshotAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from cache.semantic_fuzzy_cache import SemanticFuzzyCache
from router.analyzer import RequestAnalyzer
from router.capability_catalog import ModelCapabilityCatalog
from router.config import RouterSettings, default_model_catalog
from router.engine import BudgetRefusedError, ImageInputUnsupportedError, NexusRouter
from router.images import ImageInput
from router.model_ids import (
    ANTHROPIC_FAST_MODEL,
    MOONSHOT_BALANCED_MODEL,
    OPENAI_BALANCED_MODEL,
    OPENAI_FRONTIER_MODEL,
)
from router.response_format import ResponseFormat
from router.schemas import (
    ChatMessage,
    KeyLimits,
    ProviderResponse,
    RouterRequest,
    RoutingStrategyName,
    ToolConfig,
)
from safety.pii import PiiScrubber
from tests.image_samples import encoded, image_bytes, image_part, text_part

PROVIDERS = ("openai", "anthropic", "google", "moonshot")
MIME_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
TOOLS = ToolConfig.model_validate({"tools": [{"type": "function", "function": {"name": "lookup"}}]})
PNG = image_bytes()
DATA = encoded(PNG)
DATA_URL = f"data:image/png;base64,{DATA}"
REDS = ("#ff0000", "#fe0000")


def _user(*parts: dict[str, Any]) -> ChatMessage:
    return ChatMessage.model_validate({"role": "user", "content": list(parts)})


def _request(*parts: dict[str, Any], **fields: object) -> RouterRequest:
    fields.setdefault("strategy", RoutingStrategyName.FAILOVER_PRIORITY)
    return RouterRequest(request_id=uuid4().hex, messages=[_user(*parts)], **fields)


class RecordingAdapter(MockProviderAdapter):
    """Mock provider that keeps the messages it saw and can fail afterwards."""

    def __init__(self, provider_name: str, *, failing: bool = False) -> None:
        super().__init__(provider_name)
        self.calls: list[list[ChatMessage]] = []
        self._failing = failing

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        self.calls.append(messages)
        if self._failing:
            raise ProviderError("unavailable", status_code=503)
        return await super().complete(model, messages, max_tokens, tool_config, response_format)


class LegacyAdapter(RecordingAdapter):
    """Adapter written before image input: it never declared support."""

    supports_image_input = BaseProviderAdapter.supports_image_input


def _router(
    tmp_path: Path,
    adapters: Mapping[str, MockProviderAdapter],
    capability_catalog: ModelCapabilityCatalog | None = None,
    **settings_fields: object,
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
    return NexusRouter(
        settings, AdapterRegistry(dict(adapters)), capability_catalog=capability_catalog
    )


async def _sent(
    module: str,
    adapter: BaseProviderAdapter,
    messages: list[ChatMessage],
    tools: ToolConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return the URL and JSON payload the adapter posts."""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock(status_code=200)
    response.json.return_value = {}
    client.post = AsyncMock(return_value=response)
    with patch(f"adapters.{module}.httpx.AsyncClient", return_value=client):
        await adapter.complete("model", messages, 64, tools)
    call = client.post.await_args
    return call.args[0], call.kwargs["json"]


MESSAGE = _user(
    text_part("Before"), image_part(PNG, detail="low"), text_part("  "), image_part(PNG)
)


@pytest.mark.parametrize(
    ("module", "adapter", "tools", "path", "field", "content"),
    [
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            None,
            "/chat/completions",
            "messages",
            [
                {"type": "text", "text": "Before"},
                {"type": "image_url", "image_url": {"url": DATA_URL, "detail": "low"}},
                {"type": "image_url", "image_url": {"url": DATA_URL}},
            ],
        ),
        # Tool requests go through the Responses API, which has its own part types.
        (
            "openai",
            OpenAIAdapter("key", 5.0),
            TOOLS,
            "/responses",
            "input",
            [
                {"type": "input_text", "text": "Before"},
                {"type": "input_image", "image_url": DATA_URL, "detail": "low"},
                {"type": "input_image", "image_url": DATA_URL},
            ],
        ),
        (
            "anthropic",
            AnthropicAdapter("key", 5.0),
            None,
            "/messages",
            "messages",
            [
                {"type": "text", "text": "Before"},
                *[
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": DATA},
                    }
                ]
                * 2,
            ],
        ),
        (
            "google",
            GoogleGeminiAdapter("key", 5.0),
            None,
            ":generateContent",
            "contents",
            [{"text": "Before"}, *[{"inlineData": {"mimeType": "image/png", "data": DATA}}] * 2],
        ),
        # Kimi documents no ``detail``.
        (
            "moonshot",
            MoonshotAdapter("key", "https://api.moonshot.ai/v1", 5.0),
            None,
            "/chat/completions",
            "messages",
            [
                {"type": "text", "text": "Before"},
                *[{"type": "image_url", "image_url": {"url": DATA_URL}}] * 2,
            ],
        ),
    ],
)
async def test_each_provider_gets_its_own_image_format_and_unchanged_text_messages(
    module: str,
    adapter: BaseProviderAdapter,
    tools: ToolConfig | None,
    path: str,
    field: str,
    content: list[dict[str, Any]],
) -> None:
    url, payload = await _sent(module, adapter, [ChatMessage(content="Hi"), MESSAGE], tools)
    assert url.endswith(path)
    plain, with_images = payload[field]
    key = "parts" if module == "google" else "content"
    assert with_images[key] == content
    assert plain[key] == ([{"text": "Hi"}] if module == "google" else "Hi")


@pytest.mark.parametrize(
    ("adapter", "model", "types"),
    [
        (OpenAIAdapter("key", 5.0), "gpt-6.3-astra", MIME_TYPES),
        (OpenAIAdapter("key", 5.0), "gpt-6.2-sol-2026-11-01", MIME_TYPES),
        # Billed by tiles, which the token bound does not cover.
        (OpenAIAdapter("key", 5.0), "gpt-4o-mini", ()),
        (OpenAIAdapter("key", 5.0), "gpt-6-luna-audio", ()),
        (AnthropicAdapter("key", 5.0), "claude-haiku-5-5", MIME_TYPES),
        (GoogleGeminiAdapter("key", 5.0), "gemini-helium", MIME_TYPES[:3]),
        (MoonshotAdapter("key", "https://x", 5.0), "kimi-k3.2-flash", MIME_TYPES),
        (MoonshotAdapter("key", "https://x", 5.0), "kimi-k2", ()),
    ],
)
def test_adapters_declare_the_image_types_their_models_read(
    adapter: BaseProviderAdapter, model: str, types: tuple[str, ...]
) -> None:
    accepted = [
        kind for kind in (*MIME_TYPES, "image/bmp") if adapter.supports_image_input(model, kind)
    ]
    assert accepted == list(types)


@pytest.mark.parametrize("streaming", [False, True])
async def test_every_fallback_attempt_keeps_the_image(tmp_path: Path, streaming: bool) -> None:
    adapters = {name: RecordingAdapter(name, failing=name != "moonshot") for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    request = _request(image_part(PNG))
    if streaming:
        chunks = [chunk async for _, chunk in router.complete_stream(request)]
        assert "image/png 64x48" in "".join(chunks)
    else:
        assert "image/png 64x48" in (await router.complete(request)).content
    calls = [call for adapter in adapters.values() for call in adapter.calls]
    assert len(calls) > 1
    assert all(messages[0].images[0].data == DATA for messages in calls)


async def test_models_without_vision_and_older_adapters_are_never_sent_images(
    tmp_path: Path,
) -> None:
    vision = {model: {"vision", "tools"} for model in default_model_catalog()}
    vision[OPENAI_FRONTIER_MODEL] = {"tools"}
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    adapters["anthropic"] = LegacyAdapter("anthropic")
    router = _router(
        tmp_path, adapters, ModelCapabilityCatalog(seed=vision), rate_limit_capacity=10_000
    )
    answered = 0
    for strategy in RoutingStrategyName:
        try:
            response = await router.complete(_request(image_part(PNG), strategy=strategy))
        except ImageInputUnsupportedError:
            continue
        answered += 1
        assert response.model_used != OPENAI_FRONTIER_MODEL, strategy
        assert not response.model_used.startswith("claude"), strategy
    assert adapters["anthropic"].calls == []
    assert answered > len(RoutingStrategyName) // 2

    only_blind = KeyLimits(allowed_models=frozenset({OPENAI_FRONTIER_MODEL}))
    with pytest.raises(ImageInputUnsupportedError, match="accepts image/png input"):
        await router.complete(_request(image_part(PNG), key_limits=only_blind))


async def test_every_default_model_can_serve_an_image(tmp_path: Path) -> None:
    router = _router(
        tmp_path, {name: RecordingAdapter(name) for name in PROVIDERS}, rate_limit_capacity=10_000
    )
    for model in default_model_catalog():
        limits = KeyLimits(allowed_models=frozenset({model}))
        response = await router.complete(_request(image_part(PNG), key_limits=limits))
        assert response.model_used == model


@pytest.mark.parametrize(
    "strategy", [RoutingStrategyName.RULE_BASED, RoutingStrategyName.MULTIMODAL_INPUT_PREFER]
)
async def test_a_key_reaches_its_one_model_that_reads_the_image(
    tmp_path: Path, strategy: RoutingStrategyName
) -> None:
    """Models that cannot serve the request must not use up the key's attempts."""
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    vision = {model: {"vision", "tools"} for model in default_model_catalog()}
    vision[ANTHROPIC_FAST_MODEL] = {"tools"}
    router = _router(tmp_path, adapters, ModelCapabilityCatalog(seed=vision))
    gemini = {name for name, model in default_model_catalog().items() if model.provider == "google"}
    allowed = frozenset({*gemini, ANTHROPIC_FAST_MODEL, MOONSHOT_BALANCED_MODEL})
    gif = image_part(image_bytes("image/gif"), "image/gif")
    limits = KeyLimits(allowed_models=allowed)
    response = await router.complete(_request(gif, key_limits=limits, strategy=strategy))
    assert response.model_used == MOONSHOT_BALANCED_MODEL
    # Text keeps the strategy's order: the same key still gets a Gemini model first.
    text = await router.complete(_request(text_part("Hi"), key_limits=limits, strategy=strategy))
    assert text.model_used in gemini
    blind = KeyLimits(allowed_models=frozenset(gemini))
    with pytest.raises(ImageInputUnsupportedError):
        await router.complete(_request(gif, key_limits=blind, strategy=strategy))


async def test_multimodal_prefer_follows_the_live_capability_catalog(tmp_path: Path) -> None:
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    only_luna: dict[str, set[str]] = {model: set() for model in default_model_catalog()}
    only_luna[OPENAI_BALANCED_MODEL] = {"vision"}
    router = _router(tmp_path, adapters, ModelCapabilityCatalog(seed=only_luna))
    strategy = RoutingStrategyName.MULTIMODAL_INPUT_PREFER
    response = await router.complete(_request(image_part(PNG), strategy=strategy))
    assert response.model_used == OPENAI_BALANCED_MODEL


async def test_multimodal_prefer_sees_real_images(tmp_path: Path) -> None:
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    strategy = RoutingStrategyName.MULTIMODAL_INPUT_PREFER
    metadata = {"multimodal_models": OPENAI_BALANCED_MODEL}
    with_image = await router.complete(
        _request(image_part(PNG), strategy=strategy, metadata=metadata)
    )
    text_only = await router.complete(
        _request(text_part("Hi"), strategy=strategy, metadata=metadata)
    )
    assert with_image.model_used == OPENAI_BALANCED_MODEL
    assert text_only.model_used != OPENAI_BALANCED_MODEL


@pytest.mark.parametrize(
    ("size", "tokens"),
    [
        ((1, 1), 1120),  # Gemini's fixed count.
        ((1000, 1000), 36 * 36),  # Anthropic documents 1,296 for this size.
        ((1920, 1080), 69 * 39),  # Anthropic documents 2,691.
        ((7995, 97), 1200),  # 250 x 4 patches at OpenAI's 1.2 tokens.
        ((5472, 5472), 196 * 196),
    ],
)
def test_the_token_bound_follows_the_vendor_formulas(size: tuple[int, int], tokens: int) -> None:
    image = ImageInput("image/png", "", None, 0, *size, sha256="")
    assert image.token_bound == tokens


def test_the_prompt_estimate_adds_images_and_ignores_their_base64() -> None:
    analyzer = RequestAnalyzer()
    text = analyzer.analyze(_request(text_part("x" * 400))).prompt_tokens_estimate
    noisy = image_part(PNG + bytes(300_000))
    both = analyzer.analyze(_request(text_part("x" * 400), noisy, noisy)).prompt_tokens_estimate
    assert (text, both) == (100, 100 + 2 * 1120)


async def test_a_key_budget_that_covers_the_text_but_not_the_image_refuses(tmp_path: Path) -> None:
    adapters = {name: RecordingAdapter(name) for name in PROVIDERS}
    router = _router(tmp_path, adapters)
    limits = KeyLimits(remaining_budget_usd=0.0001)
    await router.complete(_request(text_part("Hi"), key_limits=limits, max_tokens=1))
    dispatched = sum(len(adapter.calls) for adapter in adapters.values())
    large = image_part(image_bytes(size=(2000, 2000)))
    with pytest.raises(BudgetRefusedError):
        await router.complete(_request(large, key_limits=limits, max_tokens=1))
    assert sum(len(adapter.calls) for adapter in adapters.values()) == dispatched


def test_scrubbing_redacts_each_text_run_and_keeps_images_in_place() -> None:
    message = _user(text_part("I am ada@example.com"), image_part(PNG), text_part("call b@x.org"))
    [clean] = PiiScrubber(enabled=True).scrub_messages([message])
    before, image, after = clean.parts
    assert (before, after) == ("I am [REDACTED_EMAIL]", "call [REDACTED_EMAIL]")
    assert clean.content == f"{before}\n{after}"
    assert isinstance(image, ImageInput) and image.data == DATA
    assert message.content.startswith("I am ada@")


@pytest.mark.parametrize("texts", [("415 555", "1234 ok"), ("415", "555", "1234 ok")])
def test_scrubbing_finds_a_phone_number_that_an_image_splits(texts: tuple[str, ...]) -> None:
    parts = [part for text in texts for part in (text_part(text), image_part(PNG))]
    message = _user(*parts)
    [clean] = PiiScrubber(enabled=True).scrub_messages([message])
    assert clean.content == "[REDACTED_PHONE] ok"
    # The number belonged to several runs, so its replacement precedes the images.
    assert clean.parts == ("[REDACTED_PHONE] ok", *message.images)


def test_the_router_itself_enforces_the_totals() -> None:
    def request(*parts: dict[str, Any], count: int) -> RouterRequest:
        return RouterRequest(request_id="r", messages=[_user(*parts)] * count)

    assert len(request(image_part(PNG), count=20).images) == 20
    big = image_part(PNG + bytes(5_000_000))
    text = text_part("x" * 6_000_000)
    for parts, count, reason in (
        ([image_part(PNG)], 21, "at most 20 images"),
        ([big], 3, "limit is 12582912"),
        ([big, text], 2, "limited to 19000000 bytes"),
    ):
        with pytest.raises(ValidationError, match=reason):
            request(*parts, count=count)


def test_replaced_content_wins_over_the_original_text_runs() -> None:
    message = _user(text_part("secret"), image_part(PNG), text_part("more"))
    redacted = message.model_copy(update={"content": "[removed]"})
    assert redacted.parts == ("[removed]", *message.images)


def test_a_message_never_prints_or_dumps_its_image() -> None:
    message = _user(text_part("Hi"), image_part(PNG))
    assert message.model_dump() == ChatMessage(content="Hi").model_dump()
    for text in (repr(message), str(message), repr(message.images), message.model_dump_json()):
        assert DATA[:40] not in text


def test_the_fuzzy_cache_never_answers_for_a_request_with_an_image() -> None:
    cache = SemanticFuzzyCache()
    question = text_part("What is in this picture of a street?")
    near = [image_part(image_bytes("image/jpeg", color=color), "image/jpeg") for color in REDS]
    for as_message in (dict, ChatMessage.model_validate):
        stored, asked = (
            [as_message({"role": "user", "content": [question, image]})] for image in near
        )
        assert cache.set(stored, "a red car") == ""
        assert cache.get(asked) is None
        assert cache.get(stored) is None
    assert len(cache) == 0
    parts = [{"role": "user", "content": [question]}]
    cache.set(parts, "text only")
    hit = cache.get(parts)
    assert hit is not None and hit.value == "text only"


@pytest.mark.parametrize("mime_type", MIME_TYPES)
def test_dimensions_are_read_from_real_files(mime_type: str) -> None:
    [image] = _user(image_part(image_bytes(mime_type, (321, 123)), mime_type)).images
    assert (image.width, image.height) == (321, 123)
