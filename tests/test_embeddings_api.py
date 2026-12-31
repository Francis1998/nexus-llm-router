"""``POST /v1/embeddings``: request checks, provider calls, and the gateway's controls."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import sqlite3
import time
from array import array
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import api.main as main
from adapters.base import BaseProviderAdapter, IndexedVector, ProviderEmbeddings, ProviderError
from adapters.google import GoogleGeminiAdapter
from adapters.mock import MockProviderAdapter
from adapters.openai import OpenAIAdapter
from adapters.registry import AdapterRegistry
from api.schemas import EmbeddingCreateRequest
from cache.response_cache import ResponseCache
from router.config import ProviderSettings, RouterSettings
from router.embeddings import EMBEDDING_MODELS, texts_digest
from router.engine import NexusRouter
from router.schemas import ChatMessage, RouterRequest, RoutingStrategyName
from safety.gateway_guards import GatewayGuardService
from safety.guardrails import parse_guardrails
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter
from safety.virtual_keys import KeyRateLimiter, VirtualKeyStore

SMALL = "text-embedding-3-small"
GEMINI = "gemini-embedding-2"
MASTER_KEY = "sk-master-test-0123456789abcdef"
MASTER = {"Authorization": f"Bearer {MASTER_KEY}"}
CHAT = {"messages": [{"role": "user", "content": "Hello"}], "max_tokens": 16}

Outcome = Exception | ProviderEmbeddings | float


class ScriptedAdapter(MockProviderAdapter):
    """Mock adapter that plays ``outcomes`` in order, then answers normally.

    An exception is raised, a ``ProviderEmbeddings`` is returned as is, and a
    number delays the normal answer by that many seconds.
    """

    def __init__(self, provider_name: str) -> None:
        super().__init__(provider_name)
        self.outcomes: list[Outcome] = []
        self.calls: list[tuple[str, tuple[str, ...], int | None]] = []

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        self.calls.append((model, tuple(texts), dimensions))
        outcome = self.outcomes.pop(0) if self.outcomes else 0.0
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, ProviderEmbeddings):
            return outcome
        await asyncio.sleep(outcome)
        return await super().embed(model, texts, dimensions)


@dataclass
class Gateway:
    """A test client over scripted providers plus the state its requests touch."""

    client: TestClient
    settings: RouterSettings
    router: NexusRouter
    ledger: SpendLedger
    adapters: dict[str, ScriptedAdapter] = field(default_factory=dict)

    def embed(self, headers: dict[str, str] | None = None, **body: object) -> httpx.Response:
        payload = {"model": SMALL, "input": "refund policy", "dimensions": 8} | body
        payload = {key: value for key, value in payload.items() if value is not None}
        response: httpx.Response = self.client.post(
            "/v1/embeddings", json=payload, headers=headers or {}
        )
        return response

    def create_key(self, **fields: object) -> dict[str, str]:
        response = self.client.post("/v1/keys", json=fields, headers=MASTER)
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['key']}"}

    def audit_lines(self) -> list[dict[str, Any]]:
        path = Path(self.settings.audit_log_path)
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Gateway]:
    """Build a gateway in ``open`` mode; ``adapters`` replaces the scripted providers."""

    def build(
        adapters: dict[str, BaseProviderAdapter] | None = None, **overrides: object
    ) -> Gateway:
        fields: dict[str, Any] = {
            "audit_log_path": str(tmp_path / "audit-log.jsonl"),
            "spend_ledger_path": str(tmp_path / "spend-ledger.sqlite3"),
            "idempotency_path": str(tmp_path / "idempotency.sqlite3"),
            "feedback_path": str(tmp_path / "feedback.sqlite3"),
            "virtual_keys_path": str(tmp_path / "virtual-keys.sqlite3"),
            "embedding_retry_backoff_seconds": 0.0,
        }
        settings = RouterSettings(**(fields | overrides))
        scripted = {
            name: ScriptedAdapter(name) for name in ("openai", "anthropic", "google", "moonshot")
        }
        registry = AdapterRegistry({**scripted, **(adapters or {})})
        router = NexusRouter(settings, registry)
        ledger = SpendLedger(settings.spend_ledger_path)
        store = VirtualKeyStore(settings.virtual_keys_path)
        limiter = KeyRateLimiter()
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
        )
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
        monkeypatch.setattr(main, "get_router", lambda: router)
        monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_spend_ledger", lambda: ledger)
        monkeypatch.setattr(main, "get_virtual_key_store", lambda: store)
        monkeypatch.setattr(main, "get_key_rate_limiter", lambda: limiter)
        return Gateway(TestClient(main.app), settings, router, ledger, scripted)

    return build


@pytest.fixture
def provider_http(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[httpx.Request]]:
    """Answer the real adapters' HTTP calls in-process; returns the captured requests."""

    def install(
        status_code: int = 200, *, content: bytes | None = None, **body: object
    ) -> list[httpx.Request]:
        requests: list[httpx.Request] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if content is not None:
                return httpx.Response(status_code, content=content)
            return httpx.Response(status_code, json=body)

        monkeypatch.setattr(
            "httpx.AsyncClient",
            lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
        )
        return requests

    return install


def _answer(*vectors: tuple[int, tuple[float, ...]], tokens: int | None = 7) -> ProviderEmbeddings:
    return ProviderEmbeddings(tuple(IndexedVector(*vector) for vector in vectors), tokens)


def _packed(*values: float) -> str:
    return base64.b64encode(array("f", values).tobytes()).decode()


def _vector(*values: object, index: int = 0) -> dict[str, object]:
    return {"object": "embedding", "index": index, "embedding": list(values)}


def _error(response: httpx.Response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error["param"]


@pytest.mark.parametrize(
    ("input_value", "field"),
    [("private \ud83d", "input"), (["valid", "private \ud83d"], "input[1]")],
)
def test_invalid_unicode_is_rejected_before_provider(
    gateway: Callable[..., Gateway], input_value: object, field: str
) -> None:
    instance = gateway()
    response = instance.client.post(
        "/v1/embeddings",
        content=json.dumps({"model": SMALL, "input": input_value}),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["param"] == field
    assert "private" not in response.text
    assert instance.adapters["openai"].calls == []


def test_response_has_the_openai_shape_in_float_and_base64(gateway: Callable[..., Gateway]) -> None:
    """Both encodings carry the same vectors; base64 is packed little-endian float32."""
    gw = gateway()
    texts = ["refund policy", "opening hours", "refund policy"]

    floats = gw.embed(input=texts, user="u-1").json()
    packed = gw.embed(input=texts, encoding_format="base64").json()

    assert floats["object"] == "list"
    assert floats["model"] == SMALL
    assert floats["usage"] == {"prompt_tokens": 9, "total_tokens": 9}
    assert [item["object"] for item in floats["data"]] == ["embedding"] * 3
    assert [item["index"] for item in floats["data"]] == [0, 1, 2]
    vectors = [item["embedding"] for item in floats["data"]]
    assert vectors[0] == vectors[2] != vectors[1]
    for vector, item in zip(vectors, packed["data"], strict=True):
        decoded = array("f", base64.b64decode(item["embedding"]))
        assert decoded.tolist() == pytest.approx(vector)
    assert gw.embed(input="one text", dimensions=None).json()["data"][0]["index"] == 0


def test_openai_call_and_out_of_order_answer(
    gateway: Callable[..., Gateway], provider_http: Callable[..., list[httpx.Request]]
) -> None:
    """The OpenAI endpoint gets the named model; vectors are matched to inputs by index."""
    requests = provider_http(
        data=[
            {"object": "embedding", "index": 1, "embedding": _packed(0.0, 1.0)},
            {"object": "embedding", "index": 0, "embedding": [1, 0]},
        ],
        usage={"prompt_tokens": 1_000_000, "total_tokens": 1_000_000},
    )
    gw = gateway({"openai": OpenAIAdapter("sk-test", 5.0)})

    response = gw.embed(input=["first", "second"], dimensions=2)

    assert [item["embedding"] for item in response.json()["data"]] == [[1.0, 0.0], [0.0, 1.0]]
    assert str(requests[0].url) == "https://api.openai.com/v1/embeddings"
    assert requests[0].headers["authorization"] == "Bearer sk-test"
    assert json.loads(requests[0].content) == {
        "model": SMALL,
        "input": ["first", "second"],
        "encoding_format": "base64",
        "dimensions": 2,
    }
    assert response.json()["nexus"]["cost_usd"] == pytest.approx(0.02)


@pytest.mark.parametrize(
    ("model", "expected"), [(GEMINI, [3.0, 4.0]), ("gemini-embedding-001", [0.6, 0.8])]
)
def test_google_call_normalizes_only_the_model_that_needs_it(
    gateway: Callable[..., Gateway],
    provider_http: Callable[..., list[httpx.Request]],
    model: str,
    expected: list[float],
) -> None:
    """Each text is its own batch entry; Google reports no usage here, so it is estimated."""
    values = [3.0, 4.0] + [0.0] * 126
    requests = provider_http(embeddings=[{"values": values}, {"values": values}])
    gw = gateway({"google": GoogleGeminiAdapter("g-key", 5.0)})

    response = gw.embed(model=model, input=["a" * 40, "b" * 40], dimensions=128)

    body = response.json()
    assert body["data"][1]["embedding"][:2] == pytest.approx(expected)
    assert body["usage"]["prompt_tokens"] == 80
    assert body["nexus"]["usage_estimated"] is True
    assert str(requests[0].url).endswith(f"/v1beta/models/{model}:batchEmbedContents")
    assert requests[0].headers["x-goog-api-key"] == "g-key"
    sent = json.loads(requests[0].content)["requests"]
    assert [entry["content"]["parts"][0]["text"] for entry in sent] == ["a" * 40, "b" * 40]
    assert sent[0]["model"] == f"models/{model}"
    assert sent[0]["embedContentConfig"] == {"autoTruncate": False, "outputDimensionality": 128}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"input": None}, (400, "missing_required_parameter", "input")),
        ({"input": []}, (400, "empty_array", "input")),
        ({"input": ["ok", ""]}, (400, "invalid_value", "input")),
        ({"input": {"text": "x"}}, (400, "invalid_value", "input")),
        ({"input": ["x"] * 2049}, (400, "array_above_max_length", "input")),
        ({"input": [1212, 318]}, (400, "unsupported_input_type", "input")),
        ({"input": [[1212, 318]]}, (400, "unsupported_input_type", "input")),
        ({"dimensions": 1537}, (400, "invalid_value", "dimensions")),
        ({"dimensions": 0}, (400, "invalid_value", "dimensions")),
        ({"model": GEMINI, "dimensions": 127}, (400, "invalid_value", "dimensions")),
        (
            {"model": "text-embedding-ada-002", "dimensions": 1536},
            (400, "invalid_value", "dimensions"),
        ),
        ({"encoding_format": "int8"}, (400, "invalid_value", "encoding_format")),
        ({"task_type": "RETRIEVAL_QUERY"}, (400, "invalid_value", "task_type")),
        ({"model": "gpt-6.2-sol"}, (404, "model_not_found", "model")),
    ],
)
def test_invalid_requests_never_reach_a_provider(
    gateway: Callable[..., Gateway], body: dict[str, object], expected: tuple[int, str, str]
) -> None:
    gw = gateway()

    assert _error(gw.embed(**body)) == expected
    assert not any(adapter.calls for adapter in gw.adapters.values())


@pytest.mark.parametrize(
    "answer",
    [
        _answer((0, (1.0, 0.0))),
        _answer((0, (1.0, 0.0)), (1, (1.0, 0.0)), (2, (1.0, 0.0))),
        _answer((0, (1.0, 0.0)), (0, (0.0, 1.0))),
        _answer((1, (1.0, 0.0)), (2, (0.0, 1.0))),
        _answer((0, (1.0, 0.0)), (1, (1.0, 0.0, 0.0))),
        _answer((0, (1.0, 0.0)), (1, (math.nan, 0.0))),
        _answer((0, (1.0, 0.0)), (1, (0.0, -0.0))),
        _answer((0, (1.0, 0.0)), (1, (1e-60, 0.0))),
    ],
    ids=[
        "too few",
        "too many",
        "repeated index",
        "index gap",
        "wrong length",
        "not finite",
        "all zeros",
        "zero as a 32-bit float",
    ],
)
def test_mismatched_provider_answer_is_refused_but_billed_once(
    gateway: Callable[..., Gateway], answer: ProviderEmbeddings
) -> None:
    """No vector is returned, and the call the provider charged for stays in the ledger."""
    gw = gateway()
    gw.adapters["openai"].outcomes = [answer]

    response = gw.embed(input=["first", "second"], dimensions=2)

    assert _error(response) == (502, "invalid_provider_response", None)
    assert len(gw.adapters["openai"].calls) == 1
    summary = gw.ledger.summary()
    assert (summary.request_count, summary.total_cost_usd) == (1, pytest.approx(7 * 0.02 / 1e6))
    assert gw.audit_lines()[0]["state"] == "FAILED"


@pytest.mark.parametrize(
    ("answer", "tokens"),
    [
        ({"data": [_vector(10**310, 0.0)], "usage": {"prompt_tokens": 7}}, 7),
        ({"data": [_vector(1.0, 0.0), _vector(1.0, 0.0)], "usage": {"prompt_tokens": -7}}, 13),
        ({"data": [], "usage": {"prompt_tokens": 10**400}}, 13),
        ({"content": b'{"data":[{"index":0,"embedding":[0.123456789,\xff'}, 13),
        ({"content": b"<html>0.123456789</html>"}, 13),
        ({"data": [_vector() | {"embedding": "0.123456789"}], "usage": {"prompt_tokens": 7}}, 7),
        ({"data": [_vector() | {"embedding": "AAAA"}], "usage": {"prompt_tokens": 7}}, 7),
    ],
    ids=[
        "integer over float range",
        "negative usage",
        "huge usage",
        "not UTF-8",
        "not JSON",
        "not base64",
        "base64 of part of a number",
    ],
)
def test_unreadable_provider_answer_is_billed_and_never_logged(
    gateway: Callable[..., Gateway],
    provider_http: Callable[..., list[httpx.Request]],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    tokens: int,
) -> None:
    """A success status means the provider charged, whatever the body holds."""
    requests = provider_http(**answer)
    gw = gateway({"openai": OpenAIAdapter("sk-test", 5.0)})

    response = gw.embed(dimensions=2)

    assert _error(response) == (502, "invalid_provider_response", None)
    assert len(requests) == 1
    assert gw.ledger.summary().total_cost_usd == pytest.approx(tokens * 0.02 / 1e6)
    (line,) = gw.audit_lines()
    assert (line["state"], line["input_tokens"]) == ("FAILED", tokens)
    assert line["usage_estimated"] is (tokens != 7)
    assert "0.123456789" not in caplog.text + "".join(capsys.readouterr())


@pytest.mark.parametrize(
    ("requested", "reported", "status_code"),
    [
        (SMALL, SMALL, 200),
        (SMALL, None, 200),
        (SMALL, f"openai/{SMALL}", 200),
        (SMALL, f"{SMALL}-2024-01-25", 200),
        ("text-embedding-ada-002", "text-embedding-ada-002-v2", 200),
        (SMALL, "text-embedding-3-large", 502),
        (SMALL, "text-embedding-ada-002-v2", 502),
        (SMALL, f"{SMALL}-experimental", 502),
        (SMALL, "sample patient note", 502),
        (SMALL, 3, 502),
    ],
)
def test_vectors_of_another_model_are_refused(
    gateway: Callable[..., Gateway],
    provider_http: Callable[..., list[httpx.Request]],
    requested: str,
    reported: object,
    status_code: int,
) -> None:
    """A dated, versioned, or prefixed name of the same model is not a conflict."""
    dimensions = EMBEDDING_MODELS[requested].default_dimensions
    provider_http(
        data=[_vector(*[1.0] * dimensions)], model=reported, usage={"prompt_tokens": 1_000_000}
    )
    gw = gateway({"openai": OpenAIAdapter("sk-test", 5.0)})

    response = gw.embed(model=requested, dimensions=None)

    assert response.status_code == status_code, response.text
    assert "patient" not in response.text
    # The provider charges for the model it says it ran.
    other = {"text-embedding-3-large", "text-embedding-ada-002-v2"}
    ran = str(reported).removesuffix("-v2") if reported in other else requested
    assert gw.ledger.summary().by_model == {
        ran: pytest.approx(EMBEDDING_MODELS[str(ran)].input_cost_per_1m)
    }


def test_billed_failure_is_replayed_instead_of_paid_again(gateway: Callable[..., Gateway]) -> None:
    """The OpenAI SDKs repeat a 502 by themselves unless ``x-should-retry`` says no."""
    gw = gateway()
    openai = gw.adapters["openai"]
    openai.outcomes = [_answer((0, (1.0,)))] * 3
    headers = {"Idempotency-Key": "batch-1"}

    responses = [gw.embed(headers=headers) for _ in range(3)]

    assert [_error(response)[:2] for response in responses] == [
        (502, "invalid_provider_response")
    ] * 3
    assert {response.headers["x-should-retry"] for response in responses} == {"false"}
    assert len(openai.calls) == gw.ledger.summary().request_count == 1


def test_recording_failure_is_replayed_and_unbilled_failure_is_not(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = gateway()
    openai = gw.adapters["openai"]

    openai.outcomes = [ProviderError("down", status_code=503)] * 2
    failed = gw.embed(headers={"Idempotency-Key": "unbilled"})
    assert failed.status_code == 503
    assert "x-should-retry" not in failed.headers
    assert gw.embed(headers={"Idempotency-Key": "unbilled"}).status_code == 200

    def broken(*args: object) -> None:
        raise RuntimeError("bug")

    calls = len(openai.calls)
    monkeypatch.setattr(gw.router, "_settle_spend", broken)
    billed = [gw.embed(headers={"Idempotency-Key": "billed"}) for _ in range(2)]
    assert [_error(response)[1] for response in billed] == ["response_recording_failed"] * 2
    assert {response.headers["x-should-retry"] for response in billed} == {"false"}
    assert len(openai.calls) == calls + 1


def test_answer_survives_a_failing_idempotency_store(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vectors are paid for, so a full disk must not turn them into an error."""
    gw = gateway()

    def full_disk(*args: object, **kwargs: object) -> bool:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(main.get_gateway_guards(), "complete_idempotency", full_disk)

    assert gw.embed(headers={"Idempotency-Key": "batch-1"}).status_code == 200


def test_missing_usage_is_billed_at_an_upper_bound(gateway: Callable[..., Gateway]) -> None:
    """Four characters per token undercounts most languages; one token per UTF-8 byte does not."""
    gw = gateway()
    texts = ["退款政策说明", "x" * 40_000]
    gw.adapters["openai"].outcomes = [_answer((0, (1.0, 0.0)), (1, (0.0, 1.0)), tokens=None)]

    body = gw.embed(input=texts, dimensions=2).json()

    # 6 characters of 3 bytes, and a text the provider would refuse above 8,192 tokens.
    assert body["usage"]["prompt_tokens"] == 18 + 8192
    assert body["nexus"]["usage_estimated"] is True
    assert gw.ledger.summary().total_cost_usd == pytest.approx((18 + 8192) * 0.02 / 1e6)


def test_missing_usage_of_another_model_is_billed_with_that_models_limits(
    gateway: Callable[..., Gateway], provider_http: Callable[..., list[httpx.Request]]
) -> None:
    provider_http(embeddings=[{"values": [1.0] * 128}], model=GEMINI)
    gw = gateway({"google": GoogleGeminiAdapter("g-key", 5.0)})

    response = gw.embed(model="gemini-embedding-001", input="x" * 10_000, dimensions=128)

    assert response.status_code == 502
    assert gw.ledger.summary().by_model == {GEMINI: pytest.approx(8192 * 0.20 / 1e6)}


@pytest.mark.parametrize("model", [SMALL, GEMINI])
def test_admitted_request_never_records_more_than_the_budget(
    gateway: Callable[..., Gateway], model: str
) -> None:
    """The check before the call uses the amount recorded when the answer has no token count."""
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)
    entry = EMBEDDING_MODELS[model]
    budget = entry.cost(1_500)
    headers = gw.create_key(max_budget_usd=budget)
    no_usage = _answer((0, (1.0,) * 128), tokens=None)
    gw.adapters[entry.provider].outcomes = [no_usage]

    refused = gw.embed(headers=headers, model=model, dimensions=128, input="x" * 4_000)
    assert _error(refused) == (402, "budget_exceeded", None)
    assert gw.adapters[entry.provider].calls == []

    accepted = gw.embed(headers=headers, model=model, dimensions=128, input="x" * 1_400)
    assert accepted.status_code == 200
    assert gw.ledger.summary().total_cost_usd == pytest.approx(entry.cost(1_400))


class _BrokenBody(httpx.AsyncByteStream):
    """A response body that stops after its first bytes: with an error, or by never ending."""

    def __init__(self, failure: Exception | None) -> None:
        self._failure = failure

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"data": ['
        if self._failure is not None:
            raise self._failure
        await asyncio.sleep(30)


@pytest.mark.parametrize("model", [SMALL, GEMINI])
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("incomplete body"),
        httpx.DecodingError("bad gzip data"),
        None,
    ],
    ids=["reset", "cut off", "undecodable", "request timeout"],
)
def test_answer_lost_after_a_success_status_is_billed_and_not_repeated(
    gateway: Callable[..., Gateway],
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    failure: Exception | None,
) -> None:
    """With the success status the provider has done the work, so a second call pays again."""
    calls: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=_BrokenBody(failure))

    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    gw = gateway(
        {"openai": OpenAIAdapter("sk-test", 5.0), "google": GoogleGeminiAdapter("g-key", 5.0)},
        provider_settings=ProviderSettings(request_timeout_seconds=0.2),
    )
    headers = {"Idempotency-Key": "batch-1"}

    responses = [gw.embed(headers=headers, model=model, dimensions=128) for _ in range(2)]

    assert [_error(response)[:2] for response in responses] == [
        (502, "invalid_provider_response")
    ] * 2
    assert len(calls) == 1
    # 13 bytes of text: the high estimate, because the token count was lost too.
    assert gw.ledger.summary().by_model == {
        model: pytest.approx(EMBEDDING_MODELS[model].cost(13))
    }
    (line,) = gw.audit_lines()
    assert (line["state"], line["usage_estimated"]) == ("FAILED", True)


def test_cancelled_request_still_stores_its_paid_answer(gateway: Callable[..., Gateway]) -> None:
    """The provider charges for a call that has started, so a retry must find its answer."""
    gw = gateway()
    gw.adapters["openai"].outcomes = [0.05]
    payload = EmbeddingCreateRequest(model=SMALL, input="refund policy", dimensions=8)
    request = Request({"type": "http", "headers": []})

    async def cancel_then_retry() -> int:
        first = asyncio.create_task(main.create_embeddings(payload, request, "batch-1"))
        await asyncio.sleep(0.01)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.sleep(0.3)
        return (await main.create_embeddings(payload, request, "batch-1")).status_code

    assert asyncio.run(cancel_then_retry()) == 200
    assert len(gw.adapters["openai"].calls) == gw.ledger.summary().request_count == 1


def test_validation_errors_authenticate_first(gateway: Callable[..., Gateway]) -> None:
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)

    for body in ({"model": None}, {"dimensions": 0}, {"task_type": "x"}, {"input": []}):
        assert gw.embed(**body).status_code == 401, body
        assert gw.embed(headers=MASTER, **body).status_code == 400, body
    for content in ("{", json.dumps({"model": SMALL, "input": "\ud800"})):
        assert gw.client.post("/v1/embeddings", content=content).status_code == 401


@pytest.mark.parametrize("encoding_format", [None, "base64"])
def test_idempotency_key_needs_a_batch_small_enough_to_store(
    gateway: Callable[..., Gateway], encoding_format: str | None
) -> None:
    """The stored answer is bounded before the call, so no paid answer is left unstored."""
    gw = gateway()
    headers = {"Idempotency-Key": "batch-1"}
    largest = {"input": ["text"] * 65, "dimensions": 1536, "encoding_format": encoding_format}

    stored = gw.embed(headers=headers, **largest)
    replay = gw.embed(headers=headers, **largest)
    refused = gw.embed(headers=headers, **largest | {"input": ["text"] * 66})

    assert stored.status_code == 200
    assert replay.content == stored.content
    assert len(stored.content) < 2_500_000
    assert _error(refused) == (400, "invalid_value", "Idempotency-Key")
    assert len(gw.adapters["openai"].calls) == 1
    assert gw.embed(**largest | {"input": ["text"] * 66}).status_code == 200


def test_blocked_request_with_an_idempotency_key_counts_toward_the_rpm_limit(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = {"name": "short", "stage": "input", "check": "max_chars", "action": "block"}
    rules = parse_guardrails(json.dumps({"guardrails": [rule | {"max_chars": 20}]}).encode())
    monkeypatch.setattr(main, "get_guardrails", lambda: rules)
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)
    headers = gw.create_key(rpm_limit=2) | {"Idempotency-Key": "batch-1"}
    assert gw.embed(headers).status_code == 200
    assert gw.embed(headers, input="x" * 21).status_code == 400
    assert gw.embed(headers, input="x" * 21).status_code == 429
    assert gw.embed(headers).status_code == 200  # a replay stays exempt


def test_replay_works_after_the_budget_is_spent(gateway: Callable[..., Gateway]) -> None:
    """A client that lost a paid answer can still fetch it; a new request is refused."""
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)
    headers = gw.create_key(max_budget_usd=0.00001, rpm_limit=2) | {"Idempotency-Key": "batch-1"}
    gw.adapters["openai"].outcomes = [_answer((0, (1.0, 0.0)), tokens=1_000)]

    first = gw.embed(headers=headers, dimensions=2)
    replays = [gw.embed(headers=headers, dimensions=2) for _ in range(3)]
    other = [gw.embed(headers=headers, dimensions=2, input="other") for _ in range(2)]

    assert first.status_code == 200
    assert [replay.content for replay in replays] == [first.content] * 3
    # Refused before dispatch, so the key was released: the second try is not a 409.
    assert [_error(response)[:2] for response in other] == [(402, "budget_exceeded")] * 2
    assert len(gw.adapters["openai"].calls) == 1


def test_idempotency_lease_covers_every_retry(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five attempts with a 30 s first wait take up to 600 s, longer than the 300 s default."""
    gw = gateway(embedding_max_attempts=5, embedding_retry_backoff_seconds=30.0)
    leases: list[float] = []
    store = main.get_gateway_guards().idempotency_store
    reserve = store.reserve

    def record(key: str, tenant: str, *, lease_seconds: float) -> object:
        leases.append(lease_seconds)
        return reserve(key, tenant, lease_seconds=lease_seconds)

    monkeypatch.setattr(store, "reserve", record)

    assert gw.embed(headers={"Idempotency-Key": "batch-1"}).status_code == 200
    assert leases[0] > 5 * 30 + (30 + 60 + 120 + 240)


@pytest.mark.parametrize("status_code", [403, 404])
def test_unavailable_model_does_not_block_the_providers_other_models(
    gateway: Callable[..., Gateway], status_code: int
) -> None:
    gw = gateway()
    denied = ProviderError("no access", status_code=status_code)
    gw.adapters["openai"].outcomes = [denied] * 4

    assert [gw.embed().status_code for _ in range(4)] == [503] * 4
    assert gw.embed(model="text-embedding-3-large").status_code == 200


def test_google_batches_are_limited_to_100_texts(gateway: Callable[..., Gateway]) -> None:
    """Google refuses the 101st entry of a ``batchEmbedContents`` call."""
    gw = gateway()

    refused = gw.embed(model=GEMINI, dimensions=128, input=["x"] * 101)

    assert _error(refused) == (400, "array_above_max_length", "input")
    assert gw.adapters["google"].calls == []
    assert gw.embed(model=GEMINI, dimensions=128, input=["x"] * 100).status_code == 200
    listed = gw.client.get("/v1/models?output_modalities=embeddings").json()["data"]
    limits = {model["id"]: model["nexus"]["max_inputs"] for model in listed}
    assert (limits[SMALL], limits[GEMINI]) == (2048, 100)


def _measure_pause(
    payload: EmbeddingCreateRequest, idempotency_key: str | None = None
) -> tuple[float, float]:
    """Return the longest pause of the event loop and the time a request took."""

    async def measure() -> tuple[float, float]:
        longest, answered = 0.0, asyncio.Event()

        async def watch() -> None:
            nonlocal longest
            last = time.perf_counter()
            while not answered.is_set():
                await asyncio.sleep(0.001)
                now = time.perf_counter()
                longest, last = max(longest, now - last), now

        watcher = asyncio.create_task(watch())
        await asyncio.sleep(0.01)
        started_at = time.perf_counter()
        request = Request({"type": "http", "headers": []})
        response = await main.create_embeddings(payload, request, idempotency_key)
        elapsed = time.perf_counter() - started_at
        answered.set()
        await watcher
        assert response.status_code == 200
        return longest, elapsed

    return asyncio.run(measure())


def test_large_answer_leaves_the_event_loop_free(gateway: Callable[..., Gateway]) -> None:
    """Checking and writing 3 million numbers takes a second; other requests go on meanwhile."""
    gw = gateway()
    values = array("f", [0.123456] * 1536)
    gw.adapters["openai"].outcomes = [
        ProviderEmbeddings(tuple(IndexedVector(index, values) for index in range(2048)), 7)
    ]

    longest, elapsed = _measure_pause(EmbeddingCreateRequest(model=SMALL, input=["x"] * 2048))

    assert longest < elapsed / 2, (longest, elapsed)


def test_busy_idempotency_store_leaves_the_event_loop_free(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserving a key also deletes expired answers, which can take a while."""
    gateway()
    store = main.get_gateway_guards().idempotency_store
    reserve = store.reserve

    def slow(key: str, tenant: str, *, lease_seconds: float) -> object:
        time.sleep(0.4)
        return reserve(key, tenant, lease_seconds=lease_seconds)

    monkeypatch.setattr(store, "reserve", slow)

    longest, elapsed = _measure_pause(EmbeddingCreateRequest(model=SMALL, input="x"), "batch-1")

    assert longest < elapsed / 2, (longest, elapsed)


def test_half_a_surrogate_pair_is_refused_before_dispatch(
    gateway: Callable[..., Gateway], provider_http: Callable[..., list[httpx.Request]]
) -> None:
    requests = provider_http()
    gw = gateway({"openai": OpenAIAdapter("sk-test", 5.0)})
    body = json.dumps({"model": SMALL, "input": ["sample patient note", "\ud800"]})

    headers = {"Content-Type": "application/json"}
    response = gw.client.post("/v1/embeddings", content=body, headers=headers)

    assert _error(response) == (400, "invalid_value", "input[1]")
    assert requests == []
    assert gw.router.provider_routable("openai/embeddings")


def test_failure_log_names_the_error_but_not_its_content(
    gateway: Callable[..., Gateway],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exceptions such as ``UnicodeDecodeError`` carry the text or answer they failed on."""
    gw = gateway(embedding_max_attempts=1)
    gw.adapters["openai"].outcomes = [
        UnicodeDecodeError("utf-8", b"sample patient note \xff", 20, 21, "invalid start byte"),
        ProviderError("sample patient note", status_code=503),
    ]

    assert [gw.embed().status_code for _ in range(2)] == [503, 503]

    logged = caplog.text + "".join(capsys.readouterr())
    assert "patient" not in logged
    assert "UnicodeDecodeError" in logged and "ProviderError (HTTP 503)" in logged


@pytest.mark.parametrize(
    "failure",
    [
        ProviderError("overloaded", status_code=503),
        ProviderError("slow down", status_code=429),
        httpx.ConnectError("connection reset"),
        0.5,
    ],
    ids=["503", "429", "connection", "timeout"],
)
def test_transient_failure_is_retried_on_the_same_model(
    gateway: Callable[..., Gateway], failure: Exception | float
) -> None:
    gw = gateway(provider_settings=ProviderSettings(request_timeout_seconds=0.1))
    gw.adapters["openai"].outcomes = [failure]

    response = gw.embed()

    assert response.status_code == 200, response.text
    assert response.json()["nexus"]["attempts"] == 2
    assert [call[0] for call in gw.adapters["openai"].calls] == [SMALL, SMALL]


@pytest.mark.parametrize(
    ("status_code", "calls", "expected"),
    [
        (500, 2, (503, "routing_failed", None)),
        (401, 1, (503, "routing_failed", None)),
        (400, 1, (400, "provider_rejected_request", None)),
    ],
)
def test_lasting_failure_never_switches_model(
    gateway: Callable[..., Gateway],
    status_code: int,
    calls: int,
    expected: tuple[int, str, str | None],
) -> None:
    gw = gateway()
    gw.adapters["openai"].outcomes = [ProviderError("no", status_code=status_code)] * 5

    assert _error(gw.embed()) == expected
    assert [call[0] for call in gw.adapters["openai"].calls] == [SMALL] * calls
    assert gw.adapters["google"].calls == []
    assert gw.ledger.summary().request_count == 0


def test_embedding_outage_opens_only_the_embeddings_circuit(
    gateway: Callable[..., Gateway],
) -> None:
    """Chat on the same provider keeps working, and the open circuit stops further calls."""
    gw = gateway()
    openai = gw.adapters["openai"]
    openai.outcomes = [ProviderError("down", status_code=503)] * 10

    statuses = [gw.embed().status_code for _ in range(3)]

    assert statuses == [503, 503, 503]
    assert len(openai.calls) == 3
    listed = gw.client.get("/v1/models?output_modalities=all").json()["data"]
    routable = {model["id"]: model["nexus"]["health"]["routable"] for model in listed}
    assert (routable[SMALL], routable[GEMINI], routable["gpt-6.2-sol"]) == (False, True, True)
    chat = gw.client.post("/v1/chat/completions", json=CHAT | {"model": "gpt-6.2-sol"})
    assert chat.status_code == 200


def test_spend_and_audit_record_the_request_without_its_text(
    gateway: Callable[..., Gateway],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gw = gateway()
    texts = ["patient-4711 has a peanut allergy", "second text"]

    body = gw.embed(input=texts, user="clinic", headers={"X-Tenant-Id": "ward-7"}).json()

    summary = gw.client.get("/v1/spend").json()
    assert summary["by_tenant"] == {"clinic": pytest.approx(10 * 0.02 / 1e6)}
    assert list(summary["by_model"]) == [SMALL]
    (line,) = gw.audit_lines()
    assert line["record_type"] == "embedding"
    assert line["request_id"] == body["nexus"]["request_id"]
    assert (line["input_count"], line["input_tokens"], line["dimensions"]) == (2, 10, 8)
    assert line["input_sha256"] == hashlib.sha256(json.dumps(texts).encode()).hexdigest()
    assert (line["tenant_id"], line["state"]) == ("ward-7", "RESPONDED")
    written = json.dumps(line) + caplog.text + "".join(capsys.readouterr())
    assert "peanut" not in written
    metrics = gw.client.get("/metrics").text
    assert f'router_cost_usd_total{{model="{SMALL}",provider="openai"}}' in metrics
    assert 'router_requests_total{state="RESPONDED",strategy="embeddings"}' in metrics


def test_pii_scrubbing_applies_before_the_provider_and_the_audit_digest(
    gateway: Callable[..., Gateway],
) -> None:
    gw = gateway(enable_pii_scrubbing=True)

    assert gw.embed(input=["write to ana@example.com"]).status_code == 200

    scrubbed = ("write to [REDACTED_EMAIL]",)
    assert gw.adapters["openai"].calls[0][1] == scrubbed
    assert gw.audit_lines()[0]["input_sha256"] == texts_digest(scrubbed)


def test_virtual_key_limits_apply(gateway: Callable[..., Gateway]) -> None:
    """Allowlist, budget, RPM, and authentication are enforced before any provider call."""
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)
    chat_only = gw.create_key(models=["gpt-6.2-sol"])
    one_model = gw.create_key(models=[SMALL], rpm_limit=1)
    small_budget = gw.create_key(max_budget_usd=0.000001)

    assert _error(gw.embed(headers=chat_only)) == (403, "model_not_allowed", "model")
    assert _error(gw.embed(headers=one_model, model=GEMINI, dimensions=128))[0] == 403
    assert _error(gw.embed(headers=small_budget, input="x" * 4000)) == (
        402,
        "budget_exceeded",
        None,
    )
    assert gw.embed(model="unknown-model").status_code == 401
    assert gw.embed(input=[]).status_code == 401
    assert not any(adapter.calls for adapter in gw.adapters.values())

    assert gw.embed(headers=one_model).status_code == 200
    assert _error(gw.embed(headers=one_model)) == (429, "rate_limit_exceeded", None)
    listed = gw.client.get("/v1/models?output_modalities=all", headers=one_model).json()["data"]
    assert [model["id"] for model in listed] == [SMALL]
    # A key limited to an embedding model cannot chat: no chat model is left for it.
    refused = gw.client.post("/v1/chat/completions", json=CHAT, headers=one_model)
    assert refused.status_code == 403


def test_key_budget_counts_settled_embedding_spend(gateway: Callable[..., Gateway]) -> None:
    gw = gateway(auth_mode="virtual_keys", master_key=MASTER_KEY)
    headers = gw.create_key(max_budget_usd=0.00009)

    # Checked as 4,000 tokens ($0.00008), recorded as the 1,000 the provider reports.
    first = gw.embed(headers=headers, input="x" * 4000)
    second = gw.embed(headers=headers, input="x" * 4000)

    assert first.status_code == 200
    assert _error(second) == (402, "budget_exceeded", None)
    info = gw.client.get("/v1/key/info", headers=headers).json()
    assert info["spend"]["spend_usd"] == pytest.approx(0.00002)


def test_idempotency_key_replays_only_the_same_body(gateway: Callable[..., Gateway]) -> None:
    """A reused key with other texts must not return the first texts' vectors."""
    gw = gateway()
    headers = {"Idempotency-Key": "batch-1"}

    first = gw.embed(headers=headers, input="first")
    replay = gw.embed(headers=headers, input="first")
    other = gw.embed(headers=headers, input="second")

    assert replay.json() == first.json()
    assert other.json()["data"] != first.json()["data"]
    assert [call[1] for call in gw.adapters["openai"].calls] == [("first",), ("second",)]


def test_chat_never_uses_an_embedding_model(gateway: Callable[..., Gateway]) -> None:
    """The default model list, every strategy, and chat requests stay on chat models."""
    gw = gateway()

    listed = {model["id"] for model in gw.client.get("/v1/models").json()["data"]}
    assert listed == set(gw.router.model_catalog)
    assert listed.isdisjoint(EMBEDDING_MODELS)
    only = gw.client.get("/v1/models?output_modalities=embeddings").json()["data"]
    assert [model["id"] for model in only] == list(EMBEDDING_MODELS)
    assert gw.client.get(f"/v1/models/{SMALL}").json() == only[0]
    assert only[0]["nexus"]["pricing"] == {"input_per_1m_tokens": 0.02}

    refused = gw.client.post("/v1/responses", json={"model": SMALL, "input": "Hello"})
    assert _error(refused) == (400, "model_not_supported", "model")
    chat = gw.client.post("/v1/chat/completions", json=CHAT | {"model": SMALL})
    assert chat.status_code == 400
    for path in ("/v1/messages", "/v1/messages/count_tokens"):
        body = {"model": SMALL, "messages": CHAT["messages"]}
        body |= {"max_tokens": 16} if path == "/v1/messages" else {}
        message = gw.client.post(path, json=body)
        assert (message.status_code, message.json()["error"]["type"]) == (
            400,
            "invalid_request_error",
        ), path

    async def served_models() -> set[str]:
        used = set()
        for strategy in RoutingStrategyName:
            response = await gw.router.complete(
                RouterRequest(
                    request_id=strategy.value,
                    messages=[ChatMessage(role="user", content="Hello")],
                    api_key_id=strategy.value,
                    user_id=strategy.value,
                    requested_model=SMALL,
                    strategy=strategy,
                    metadata={"requires_embeddings": True},
                )
            )
            used.add(response.model_used)
        return used

    assert asyncio.run(served_models()) <= listed
