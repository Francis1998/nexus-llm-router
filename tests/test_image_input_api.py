"""API tests for image parts on POST /v1/chat/completions (offline, mock providers)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from hashlib import sha256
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
from router.images import MAX_IMAGE_BYTES, MAX_IMAGES_PER_REQUEST
from router.model_ids import GEMINI_PRO_MODEL, OPENAI_BALANCED_MODEL
from router.prompt_registry import PromptRegistry
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolConfig
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.tenant_rate_limiter import TenantRateLimiter
from tests.image_samples import encoded, image_bytes, image_part, text_part

PROVIDERS = ("openai", "anthropic", "google", "moonshot")
TOOLS = [{"type": "function", "function": {"name": "lookup"}}]


class RecordingAdapter(MockProviderAdapter):
    """Mock provider that keeps the messages of every call."""

    def __init__(self, provider_name: str) -> None:
        super().__init__(provider_name)
        self.calls: list[list[ChatMessage]] = []

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        self.calls.append(messages)
        return await super().complete(model, messages, max_tokens, tool_config, response_format)


class Gateway:
    """Test client over recording mock providers."""

    def __init__(self, client: TestClient, adapters: dict[str, RecordingAdapter]) -> None:
        self.client = client
        self._adapters = adapters

    @property
    def calls(self) -> list[list[ChatMessage]]:
        """Messages of every provider call so far."""
        return [call for adapter in self._adapters.values() for call in adapter.calls]

    def ask(
        self, content: object, headers: dict[str, str] | None = None, **body: object
    ) -> Response:
        """Send one user message with ``content``."""
        payload = {"messages": [{"role": "user", "content": content}], **body}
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


def _refusal(response: Response) -> dict[str, str]:
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert isinstance(error, dict)
    return error


def test_an_image_reaches_the_provider_in_the_order_it_was_sent(gateway: GatewayFactory) -> None:
    gw = gateway()
    raw = image_bytes()
    response = gw.ask([text_part("Before"), image_part(raw, detail="high"), text_part("After")])
    assert "1 image(s): image/png 64x48" in _content(response)
    [[message]] = gw.calls
    before, image, after = message.parts
    assert (before, after, message.content) == ("Before", "After", "Before\nAfter")
    assert (image.data, image.detail) == (encoded(raw), "high")
    # Pre-dispatch and mock usage count the image instead of its base64 text.
    assert response.json()["usage"]["prompt_tokens"] == len("Before\nAfter") // 4 + 1120


@pytest.mark.parametrize("role", ["system", "user", "assistant"])
def test_an_array_of_text_parts_is_the_same_request_as_the_joined_string(
    gateway: GatewayFactory, role: str
) -> None:
    gw = gateway(cache=True)
    question = {"role": "user", "content": "Go on."}
    for content in ("One\nTwo", [text_part("One"), text_part("Two")]):
        body = {"messages": [{"role": role, "content": content}, question]}
        _content(gw.client.post("/v1/chat/completions", json=body))
    # The second request is a response-cache hit, so the provider saw one call.
    [[message, _]] = gw.calls
    assert (message.content, message.parts) == ("One\nTwo", ())


def test_the_response_cache_tells_images_apart(gateway: GatewayFactory) -> None:
    gw = gateway(cache=True)
    red, blue = image_part(image_bytes()), image_part(image_bytes(color="blue"))
    for content in ([red], [blue], [red], [blue, red], [red, blue], [image_part(detail="low")]):
        _content(gw.ask([text_part("What is this?"), *content]))
    assert len(gw.calls) == 5


def test_a_model_group_skips_the_provider_without_gif(gateway: GatewayFactory) -> None:
    groups = {"see": [GEMINI_PRO_MODEL, OPENAI_BALANCED_MODEL], "gemini": [GEMINI_PRO_MODEL]}
    gw = gateway(model_groups=groups)
    gif = image_part(mime_type="image/gif")
    response = gw.ask([gif], model="group:see")
    assert response.json()["model"] == OPENAI_BALANCED_MODEL
    assert f"image input skipped {GEMINI_PRO_MODEL}" in response.json()["router"]["rationale"]
    for stream in (False, True):
        error = _refusal(gw.ask([gif], model="group:gemini", stream=stream))
        assert (error["code"], error["param"]) == ("image_input_unsupported", "messages")
    assert len(gw.calls) == 1


def test_a_streamed_image_request_and_an_image_with_tools_are_answered(
    gateway: GatewayFactory,
) -> None:
    gw = gateway()
    streamed = gw.ask([image_part()], stream=True)
    assert "image/png 64x48" in streamed.text and streamed.text.endswith("data: [DONE]\n\n")
    called = gw.ask([image_part()], tools=TOOLS).json()["choices"][0]
    assert called["finish_reason"] == "tool_calls"
    assert all(messages[0].images for messages in gw.calls)


def test_a_registered_prompt_and_an_image_work_together(gateway: GatewayFactory) -> None:
    gw = gateway()
    template = {"messages": [{"role": "system", "content": "Answer in {{language}}."}]}
    created = gw.client.post("/v1/prompts", json={"id": "see", **template})
    assert created.status_code < 300, created.text
    _content(gw.ask([image_part()], prompt_id="see", prompt_variables={"language": "French"}))
    [[system, user]] = gw.calls
    assert (system.content, len(user.images)) == ("Answer in French.", 1)
    parts = {"messages": [{"role": "user", "content": [image_part()]}]}
    refused = gw.client.post("/v1/prompts", json={"id": "parts", **parts})
    assert refused.status_code == 400
    assert encoded(image_bytes()) not in refused.text


PNG = image_bytes()
OVERSIZED = PNG + bytes(MAX_IMAGE_BYTES)


def _png_of(width: int, height: int) -> bytes:
    """Return a PNG whose header claims another size."""
    return PNG[:16] + width.to_bytes(4) + height.to_bytes(4) + PNG[24:]


def _url(url: object, **fields: object) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url, **fields}}


@pytest.mark.parametrize(
    ("part", "param", "reason"),
    [
        (_url("https://example.com/cat.png"), ".image_url.url", "never downloads"),
        (_url("HTTP://169.254.169.254/latest"), ".image_url.url", "never downloads"),
        (_url("file:///etc/passwd"), ".image_url.url", "expected a base64 data URL"),
        (_url("data:image/png,rawbytes"), ".image_url.url", "expected a base64 data URL"),
        (_url(f"data:image/svg+xml;base64,{encoded(b'<svg/>')}"), ".image_url.url", "svg"),
        (_url(f"data:image/jpeg;base64,{encoded(PNG)}"), ".image_url.url", "is image/png"),
        (_url(f"data:image/png;base64,{encoded(b'plain text')}"), ".image_url.url", "is not a PNG"),
        (_url(f"data:image/png;base64,{encoded(PNG[:20])}"), ".image_url.url", "damaged"),
        (_url(f"data:image/png;base64,{encoded(PNG)[:-3]}"), ".image_url.url", "valid base64"),
        (_url(f"data:image/png;base64,{encoded(PNG)[:40]}\n"), ".image_url.url", "valid base64"),
        (_url("data:image/png;base64,"), ".image_url.url", "is not a PNG"),
        (image_part(OVERSIZED), ".image_url.url", "larger than 5242880 bytes"),
        (image_part(_png_of(8001, 10)), ".image_url.url", "8001 x 10"),
        (image_part(_png_of(6000, 6000)), ".image_url.url", "30000 patches"),
        (image_part(_png_of(0, 10)), ".image_url.url", "damaged"),
        (
            image_part(image_bytes("image/gif", frames=3), "image/gif"),
            ".image_url.url",
            "animated",
        ),
        (
            image_part(image_bytes("image/webp", frames=3), "image/webp"),
            ".image_url.url",
            "animated",
        ),
        (image_part(detail="max"), ".image_url.detail", "auto, low, high, original"),
        ({"type": "image_url", "image_url": "data:image/png;base64,"}, ".image_url", "an object"),
        ({"type": "image_url"}, ".image_url", "an object"),
        ({"type": "input_audio", "input_audio": {"data": "UklGRg=="}}, ".type", "input_audio"),
        ({"type": "file", "file": {"file_data": "JVBERi0="}}, ".type", "'file'"),
        ({"text": "no type"}, ".type", "none"),
        ("bare string", ".type", "none"),
        ({"type": "text", "text": None}, ".text", "expected a string"),
    ],
)
def test_an_invalid_part_is_a_400_that_names_the_field(
    gateway: GatewayFactory, part: object, param: str, reason: str
) -> None:
    gw = gateway()
    response = gw.ask([text_part("Look"), part])
    error = _refusal(response)
    assert error["param"] == f"messages[0].content[1]{param}"
    assert reason in error["message"]
    assert len(response.text) < 500
    assert gw.calls == []


@pytest.mark.parametrize("role", ["system", "assistant", "tool"])
def test_only_user_messages_may_carry_images(gateway: GatewayFactory, role: str) -> None:
    gw = gateway()
    message = {"role": role, "content": [image_part()], "tool_call_id": "call_1"}
    body = {"messages": [{"role": "user", "content": "Hi"}, message]}
    error = _refusal(gw.client.post("/v1/chat/completions", json=body))
    assert error["param"] == "messages[1].content[0]"
    assert "only in user messages" in error["message"]


def _gif(frames: int, *, controls: bool, canvas: tuple[int, int] = (2, 2)) -> bytes:
    """Return a GIF built by hand; graphic control extensions are optional."""
    width, height = (side.to_bytes(2, "little") for side in canvas)
    frame = b"\x2c" + bytes(4) + b"\x02\x00\x02\x00\x00" + b"\x02\x02\x84\x51\x00"
    control = b"\x21\xf9\x04\x00\x0a\x00\x00\x00" if controls else b""
    comment = b"\x21\xfe\x05\x2c\x2c\x2c\x2c\x2c\x00"
    table = b"\x00\x00\x00\xff\xff\xff"
    head = b"GIF89a" + width + height + b"\x80\x00\x00" + table + comment
    return head + (control + frame) * frames + b"\x3b"


def test_gif_frames_are_counted_by_their_image_blocks(gateway: GatewayFactory) -> None:
    gw = gateway()
    for controls in (True, False):
        still = image_part(_gif(1, controls=controls), "image/gif")
        assert "image/gif 2x2" in _content(gw.ask([still]))
        moving = image_part(_gif(2, controls=controls), "image/gif")
        assert "animated" in _refusal(gw.ask([moving]))["message"]
    # A frame larger than the canvas sets the size, as decoders do.
    small_canvas = image_part(_gif(1, controls=False, canvas=(1, 1)), "image/gif")
    assert "image/gif 2x2" in _content(gw.ask([small_canvas]))
    for broken in (_gif(1, controls=True)[:-9], _gif(0, controls=True)):
        assert "damaged" in _refusal(gw.ask([image_part(broken, "image/gif")]))["message"]


def test_images_and_text_together_fit_the_smallest_provider_request(
    gateway: GatewayFactory,
) -> None:
    gw = gateway()
    big = image_part(PNG + bytes(MAX_IMAGE_BYTES - len(PNG)))
    allowed = [text_part("x" * 1_000_000), big, big]
    assert gw.ask(allowed).status_code == 200
    error = _refusal(gw.ask([text_part("\n" * 2_600_000), big, big]))
    assert "19000000 bytes" in error["message"]
    schema = {"type": "object", "description": "x" * 5_100_000}
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": schema}}]
    assert "19000000 bytes" in _refusal(gw.ask([big, big], tools=tools))["message"]
    # Text alone keeps its behaviour.
    assert gw.ask("x" * 20_000_000).status_code == 200


def test_request_totals_are_checked_before_any_image_is_decoded(
    gateway: GatewayFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = gateway()

    def no_decoding(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("decoded an image of a request that is over a total limit")

    monkeypatch.setattr("router.images.binascii.a2b_base64", no_decoding)
    big = image_part(PNG + bytes(MAX_IMAGE_BYTES - len(PNG)))
    for images, reason in (([image_part()] * 21, "at most 20 images"), ([big] * 3, "12582912")):
        messages = [{"role": "user", "content": [image]} for image in images]
        error = _refusal(gw.client.post("/v1/chat/completions", json={"messages": messages}))
        assert reason in error["message"] and error["param"] == "messages"


def test_a_prompt_preview_refuses_images_instead_of_dropping_them(gateway: GatewayFactory) -> None:
    gw = gateway()
    template = {"id": "see", "messages": [{"role": "system", "content": "Be brief."}]}
    assert gw.client.post("/v1/prompts", json=template).status_code < 300

    def render(*parts: dict[str, Any]) -> Response:
        extra = [{"role": "user", "content": list(parts)}]
        return gw.client.post("/v1/prompts/see/render", json={"extra_messages": extra})

    assert render(text_part("Hi")).json()["messages"][-1]["content"] == "Hi"
    error = _refusal(render(text_part("Hi"), image_part()))
    assert (error["code"], error["param"]) == ("unsupported_value", "extra_messages")


def test_count_and_total_size_are_limited_across_messages(gateway: GatewayFactory) -> None:
    gw = gateway()

    def send(*contents: list[Any]) -> Response:
        messages = [{"role": "user", "content": content} for content in contents]
        return gw.client.post("/v1/chat/completions", json={"messages": messages})

    small, half = [image_part()], MAX_IMAGES_PER_REQUEST // 2
    assert send(small * half, small * half).status_code == 200
    assert "at most 20 images" in _refusal(send(small * half, small * (half + 1)))["message"]
    assert "at most 20 images" in _refusal(send(small * 21))["message"]
    # Trailing bytes after the last PNG chunk are ignored by decoders but still sent.
    big = [image_part(PNG + bytes(MAX_IMAGE_BYTES - len(PNG)))]
    assert send(big, big).status_code == 200
    assert "the limit is 12582912" in _refusal(send(big, big, big))["message"]
    assert _refusal(gw.ask([]))["param"] == "messages[0].content"


def test_image_data_stays_out_of_logs_audit_and_error_bodies(
    gateway: GatewayFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    gw = gateway()
    raw = image_bytes("image/jpeg", (640, 480))
    data = encoded(raw)
    part = image_part(raw, "image/jpeg")
    with caplog.at_level(logging.DEBUG):
        _content(gw.ask([text_part("Hi"), part], headers={"Idempotency-Key": "once"}))
        # Both errors echo the whole body in FastAPI's 422.
        both_limits = gw.ask([part], max_tokens=5, max_completion_tokens=5)
        not_a_list = gw.client.post(
            "/v1/chat/completions", json={"messages": {"role": "user", "content": [part]}}
        )
    assert (both_limits.status_code, not_a_list.status_code) == (422, 422)
    assert "send only one of" in both_limits.text
    output = capfd.readouterr()
    stored = b"".join(path.read_bytes() for path in tmp_path.iterdir())
    for text in (
        both_limits.text,
        not_a_list.text,
        caplog.text,
        output.out,
        output.err,
        stored.decode(errors="replace"),
    ):
        assert data[:60] not in text and data[-60:] not in text
    [record] = [json.loads(line) for line in (tmp_path / "audit-log.jsonl").open()]
    digest = sha256(raw).hexdigest()
    assert record["images"] == [
        {"mime_type": "image/jpeg", "size_bytes": len(raw), "sha256": digest}
    ]


def test_an_idempotent_retry_with_an_image_is_answered_once(gateway: GatewayFactory) -> None:
    gw = gateway()
    first, second = (gw.ask([image_part()], headers={"Idempotency-Key": "k"}) for _ in range(2))
    assert _content(first) == _content(second)
    assert first.json()["id"] == second.json()["id"]
    assert len(gw.calls) == 1


def test_other_endpoints_keep_refusing_images(gateway: GatewayFactory) -> None:
    gw = gateway()
    data = encoded(PNG)
    source = {"type": "base64", "media_type": "image/png", "data": data}
    block = {"type": "image", "source": source}
    message = {"model": OPENAI_BALANCED_MODEL, "max_tokens": 16}
    messages = gw.client.post(
        "/v1/messages", json={**message, "messages": [{"role": "user", "content": [block]}]}
    )
    item = {"type": "input_image", "image_url": f"data:image/png;base64,{data}"}
    responses = gw.client.post(
        "/v1/responses", json={"input": [{"role": "user", "content": [item]}]}
    )
    for response in (messages, responses):
        assert response.status_code == 400
        assert re.search(r"image", response.text) and data not in response.text
    assert gw.calls == []


def test_the_openapi_schema_documents_content_parts() -> None:
    schemas = main.app.openapi()["components"]["schemas"]
    text, parts = schemas["ChatMessage"]["properties"]["content"]["anyOf"]
    assert text == {"type": "string"}
    kinds = [part["properties"]["type"]["const"] for part in parts["items"]["anyOf"]]
    assert kinds == ["text", "image_url"]
