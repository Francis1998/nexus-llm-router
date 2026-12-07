"""Budget alerts end to end: key fields, settlement, refusals, admin API, and webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import api.main as main
from adapters.base import BaseProviderAdapter
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.audit import AuditLog
from router.config import RouterSettings
from router.engine import NexusRouter
from router.schemas import ChatMessage, KeyLimits, RouterRequest
from safety.alert_webhooks import WebhookSender
from safety.budget_alerts import BudgetAlertService, BudgetAlertStore, WebhookDispatcher
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter
from safety.virtual_keys import KeyRateLimiter, VirtualKeyStore

MASTER_KEY = "sk-master-test-0123456789abcdef"
MASTER = {"Authorization": f"Bearer {MASTER_KEY}"}
# The Standard Webhooks reference test secret (public, test-only).
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # noqa: S105
HOOK = "https://hooks.example.com/nexus"
CHAT = {"messages": [{"role": "user", "content": "Summarize the on-call notes."}], "max_tokens": 16}


def verify(request: httpx.Request) -> dict[str, Any]:
    """Verify a Standard Webhooks signature independently and return the body."""
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    signed = (
        f"{request.headers['webhook-id']}.{request.headers['webhook-timestamp']}.".encode()
        + request.content
    )
    expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    assert hmac.compare_digest(request.headers["webhook-signature"], expected)
    body: dict[str, Any] = json.loads(request.content)
    return body


@dataclass
class Gateway:
    """A test client over mock providers with budget alerts wired like ``api.main``."""

    client: TestClient
    settings: RouterSettings
    store: VirtualKeyStore
    ledger: SpendLedger
    alerts: BudgetAlertService | None
    received: list[httpx.Request]

    def create_key(self, **fields: object) -> dict[str, Any]:
        response = self.client.post("/v1/keys", json=fields, headers=MASTER)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    def spend(self, key_id: str, cost: float) -> None:
        self.ledger.record(
            request_id=f"seed-{cost}",
            tenant="seed",
            provider="openai",
            model="gpt-6.2-sol",
            cost_usd=cost,
            api_key_id=key_id,
        )

    def settle(self) -> None:
        """Wait for the alert worker: evaluation runs off the request path."""
        if self.alerts is not None:
            assert self.alerts.flush(5.0)

    def history(self, key_id: str, **params: object) -> dict[str, Any]:
        self.settle()
        response = self.client.get(f"/v1/keys/{key_id}/alerts", params=params, headers=MASTER)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    def deliver(self) -> int:
        assert self.alerts is not None and self.alerts.dispatcher is not None
        self.settle()
        return self.alerts.dispatcher.deliver_due()


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Gateway]:
    """Build a ``virtual_keys`` nexus whose alert webhooks go to an in-memory receiver."""

    def build(*, statuses: list[int] | None = None, **overrides: object) -> Gateway:
        fields: dict[str, Any] = {
            "auth_mode": "virtual_keys",
            "master_key": MASTER_KEY,
            "audit_log_path": str(tmp_path / "audit-log.jsonl"),
            "spend_ledger_path": str(tmp_path / "spend-ledger.sqlite3"),
            "idempotency_path": str(tmp_path / "idempotency.sqlite3"),
            "feedback_path": str(tmp_path / "feedback.sqlite3"),
            "virtual_keys_path": str(tmp_path / "virtual-keys.sqlite3"),
            "budget_alerts_enabled": True,
            "budget_alert_webhook_urls": [HOOK],
            "budget_alert_webhook_secret": SECRET,
        }
        settings = RouterSettings(**(fields | overrides))
        received: list[httpx.Request] = []
        scripted = list(statuses or [])

        def receive(request: httpx.Request) -> httpx.Response:
            received.append(request)
            return httpx.Response(scripted.pop(0) if scripted else 204)

        store = VirtualKeyStore(settings.virtual_keys_path)
        ledger = SpendLedger(settings.spend_ledger_path)
        alert_store = BudgetAlertStore(settings.virtual_keys_path)
        alerts: BudgetAlertService | None = None
        if settings.budget_alerts_enabled:
            config = main.budget_alert_webhook_config(settings)
            sender = WebhookSender(
                config,
                transport=httpx.MockTransport(receive),
                resolver=lambda host, port: ["93.184.216.34"],
            )
            alerts = BudgetAlertService(
                store=alert_store,
                keys=store,
                ledger=ledger,
                config=config,
                default_thresholds=settings.budget_alert_default_thresholds,
                dispatcher=WebhookDispatcher(alert_store, config, sender=sender, background=False),
                sender=sender,
                audit=AuditLog(settings.audit_log_path).append_event,
            )
        adapters: dict[str, BaseProviderAdapter] = {
            name: MockProviderAdapter(name)
            for name in ("openai", "anthropic", "google", "moonshot")
        }
        registry = AdapterRegistry(adapters)
        router = NexusRouter(settings, registry, key_spend_listener=alerts)
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
        )
        limiter = KeyRateLimiter()
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
        monkeypatch.setattr(main, "get_router", lambda: router)
        monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_spend_ledger", lambda: ledger)
        monkeypatch.setattr(main, "get_virtual_key_store", lambda: store)
        monkeypatch.setattr(main, "get_key_rate_limiter", lambda: limiter)
        monkeypatch.setattr(main, "get_budget_alert_store", lambda: alert_store)
        monkeypatch.setattr(main, "get_budget_alerts", lambda: alerts)
        return Gateway(TestClient(main.app), settings, store, ledger, alerts, received)

    return build


def _bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _alert_labels(page: dict[str, Any]) -> list[str]:
    labels = []
    for alert in reversed(page["data"]):
        if alert["type"] == "budget.threshold_crossed":
            labels.append(f"{alert['threshold_percent']}%")
        else:
            labels.append(alert["type"].removeprefix("budget."))
    return labels


# --- Off by default ---------------------------------------------------------------


def test_alerts_are_off_by_default_and_requests_behave_as_before(
    gateway: Callable[..., Gateway],
) -> None:
    """Without NEXUS_BUDGET_ALERTS_ENABLED nothing is evaluated, recorded, or sent."""
    gw = gateway(budget_alerts_enabled=False, budget_alert_webhook_urls=[])
    assert main.get_budget_alerts() is None
    key = gw.create_key(max_budget_usd=1.0, soft_budget_usd=0.5, alert_thresholds=[10])
    gw.spend(key["id"], 0.9)
    assert (
        gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"])).status_code
        == 200
    )
    page = gw.history(key["id"])
    assert (page["data"], page["total"]) == ([], 0)
    test = gw.client.post("/v1/alerts/test", headers=MASTER)
    assert test.status_code == 400
    assert test.json()["error"]["code"] == "budget_alerts_not_configured"
    audit = (Path(gw.settings.audit_log_path)).read_text().splitlines()
    assert all("record_type" not in json.loads(line) for line in audit)


def test_get_budget_alerts_is_none_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real factory returns no service (and starts no thread) with default settings."""
    monkeypatch.setattr(main, "get_settings", lambda: RouterSettings(_env_file=None))
    main.get_budget_alerts.cache_clear()
    try:
        assert main.get_budget_alerts() is None
    finally:
        main.get_budget_alerts.cache_clear()


# --- Key fields through the admin API ------------------------------------------------


def test_keys_show_their_soft_budget_thresholds_and_next_threshold(
    gateway: Callable[..., Gateway],
) -> None:
    """Create, read, and /v1/key/info show the alert fields; null thresholds use the default."""
    gw = gateway()
    custom = gw.create_key(max_budget_usd=2.0, soft_budget_usd=1.5, alert_thresholds=[90, 25])
    assert (custom["soft_budget_usd"], custom["alert_thresholds"]) == (1.5, [25, 90])
    assert custom["spend"]["next_alert_threshold_percent"] == 25
    assert custom["spend"]["next_alert_threshold_usd"] == 0.5
    default = gw.create_key(max_budget_usd=1.0)
    assert (default["soft_budget_usd"], default["alert_thresholds"]) == (None, [50, 80, 95])

    gw.spend(custom["id"], 0.6)
    info = gw.client.get("/v1/key/info", headers=_bearer(custom["key"])).json()
    assert info["soft_budget_usd"] == 1.5
    assert info["spend"]["next_alert_threshold_percent"] == 90
    assert info["spend"]["next_alert_threshold_usd"] == pytest.approx(1.8)

    patched = gw.client.patch(
        f"/v1/keys/{custom['id']}", json={"alert_thresholds": None}, headers=MASTER
    ).json()
    assert patched["alert_thresholds"] == [50, 80, 95]
    assert patched["spend"]["next_alert_threshold_percent"] == 50


@pytest.mark.parametrize(
    ("body", "param"),
    [
        ({"max_budget_usd": 1.0, "soft_budget_usd": 1.0}, "soft_budget_usd"),
        ({"max_budget_usd": 1.0, "soft_budget_usd": 0}, "soft_budget_usd"),
        ({"max_budget_usd": 1.0, "alert_thresholds": [0]}, "alert_thresholds"),
        ({"max_budget_usd": 1.0, "alert_thresholds": [101]}, "alert_thresholds"),
        ({"max_budget_usd": 1.0, "alert_thresholds": [50, 50]}, "alert_thresholds"),
        ({"max_budget_usd": 1.0, "alert_thresholds": [50.5]}, "alert_thresholds"),
        ({"max_budget_usd": 1.0, "alert_thresholds": list(range(1, 12))}, "alert_thresholds"),
        ({"max_budget_usd": 1.0, "alert_thresholds": "50"}, "alert_thresholds"),
    ],
)
def test_invalid_alert_fields_are_400s_naming_the_parameter(
    gateway: Callable[..., Gateway], body: dict[str, Any], param: str
) -> None:
    """Validation errors use the key API's OpenAI error envelope."""
    gw = gateway()
    response = gw.client.post("/v1/keys", json=body, headers=MASTER)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert (error["type"], error["param"]) == ("invalid_request_error", param)


def test_lowering_the_hard_budget_below_the_soft_budget_is_refused(
    gateway: Callable[..., Gateway],
) -> None:
    """PATCH checks the soft budget against the key's resulting hard budget."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=5.0, soft_budget_usd=4.0)
    response = gw.client.patch(
        f"/v1/keys/{key['id']}", json={"max_budget_usd": 3.0}, headers=MASTER
    )
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "soft_budget_usd"
    assert gw.store.get(key["id"]).max_budget_usd == 5.0


# --- Settlement and refusals ----------------------------------------------------------


def test_one_request_crossing_several_levels_sends_one_signed_webhook_each(
    gateway: Callable[..., Gateway],
) -> None:
    """A settled completion crossing 50 % and 80 % records and delivers both, once."""
    gw = gateway()
    key = gw.create_key(
        alias="search-team", max_budget_usd=1.0, budget_duration="1d", alert_thresholds=[50, 80]
    )
    gw.spend(key["id"], 0.85)
    assert (
        gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"])).status_code
        == 200
    )
    page = gw.history(key["id"])
    assert _alert_labels(page) == ["50%", "80%"]
    assert {alert["delivery_status"] for alert in page["data"]} == {"pending"}

    assert gw.deliver() == 2
    bodies = [verify(request) for request in gw.received]
    assert [body["data"]["threshold_percent"] for body in bodies] == [50, 80]
    first = bodies[0]
    assert first["type"] == "budget.threshold_crossed"
    assert first["data"]["key"] == {
        "id": key["id"],
        "alias": "search-team",
        "key_prefix": key["key_prefix"],
        "tenant": None,
    }
    assert first["data"]["request_id"]
    assert key["key"] not in json.dumps(bodies)

    page = gw.history(key["id"])
    assert {alert["delivery_status"] for alert in page["data"]} == {"delivered"}
    delivery = page["data"][0]["deliveries"][0]
    assert delivery["destination"] == "https://hooks.example.com"
    assert (delivery["status"], delivery["attempts"], delivery["last_status_code"]) == (
        "delivered",
        1,
        204,
    )
    assert page["data"][0]["payload"]["id"] == page["data"][0]["id"]

    assert (
        gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"])).status_code
        == 200
    )
    assert gw.history(key["id"])["total"] == 2
    audit = [json.loads(line) for line in Path(gw.settings.audit_log_path).read_text().splitlines()]
    alerts_audited = [line for line in audit if line.get("record_type") == "budget_alert"]
    assert [line["threshold_percent"] for line in alerts_audited] == [50, 80]
    assert all(line["api_key_id"] == key["id"] for line in alerts_audited)


def test_streamed_completions_settle_alerts_too(gateway: Callable[..., Gateway]) -> None:
    """Spend settled at the end of a stream is evaluated like a non-streamed answer."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0, soft_budget_usd=0.6, alert_thresholds=[])
    gw.spend(key["id"], 0.7)
    with gw.client.stream(
        "POST", "/v1/chat/completions", json=CHAT | {"stream": True}, headers=_bearer(key["key"])
    ) as response:
        assert response.status_code == 200
        response.read()
    assert _alert_labels(gw.history(key["id"])) == ["soft_limit_crossed"]


def test_the_first_hard_budget_refusal_in_a_window_alerts_once(
    gateway: Callable[..., Gateway],
) -> None:
    """A key whose window spend reached its budget: every request is a 402, one alert."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0, budget_duration="1d", alert_thresholds=[])
    gw.spend(key["id"], 1.0)
    for _ in range(3):
        response = gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"]))
        assert response.status_code == 402
    page = gw.history(key["id"])
    assert _alert_labels(page) == ["exhausted"]
    assert page["data"][0]["payload"]["data"]["reason"] == "budget_reached"
    gw.deliver()
    assert [verify(request)["type"] for request in gw.received] == ["budget.exhausted"]


def test_a_refusal_because_no_model_fits_the_remaining_budget_alerts(
    gateway: Callable[..., Gateway],
) -> None:
    """The router's per-request estimate refusing every candidate is a key-budget 402 too."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0, alert_thresholds=[])
    gw.spend(key["id"], 1.0 - 1e-7)
    response = gw.client.post(
        "/v1/chat/completions", json=CHAT | {"max_tokens": 4000}, headers=_bearer(key["key"])
    )
    assert response.status_code == 402
    page = gw.history(key["id"])
    assert _alert_labels(page) == ["exhausted"]
    assert page["data"][0]["payload"]["data"]["reason"] == "insufficient_budget"


def test_the_master_key_and_unbudgeted_keys_raise_no_alerts(
    gateway: Callable[..., Gateway],
) -> None:
    """Only virtual keys with a budget (or a soft budget) are watched."""
    gw = gateway()
    unlimited = gw.create_key()
    gw.spend(unlimited["id"], 50.0)
    assert (
        gw.client.post(
            "/v1/chat/completions", json=CHAT, headers=_bearer(unlimited["key"])
        ).status_code
        == 200
    )
    assert gw.client.post("/v1/chat/completions", json=CHAT, headers=MASTER).status_code == 200
    assert gw.history(unlimited["id"])["total"] == 0


def test_a_failing_alert_store_never_fails_the_request(
    gateway: Callable[..., Gateway], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evaluation errors are logged; the answered request still returns 200."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0, alert_thresholds=[10])
    gw.spend(key["id"], 0.5)
    assert gw.alerts is not None

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(gw.alerts.store, "record", broken)
    response = gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"]))
    assert response.status_code == 200
    assert gw.history(key["id"])["total"] == 0


# --- Admin endpoints -------------------------------------------------------------------


def test_alert_endpoints_require_the_master_key(gateway: Callable[..., Gateway]) -> None:
    """401 without a key, 403 for a virtual key, 404 for an unknown key id."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0)
    path = f"/v1/keys/{key['id']}/alerts"
    missing = gw.client.get(path)
    assert (missing.status_code, missing.json()["error"]["code"]) == (401, "invalid_api_key")
    denied = gw.client.get(path, headers=_bearer(key["key"]))
    assert (denied.status_code, denied.json()["error"]["code"]) == (403, "permission_denied")
    test_denied = gw.client.post("/v1/alerts/test", headers=_bearer(key["key"]))
    assert test_denied.status_code == 403
    unknown = gw.client.get("/v1/keys/vk_unknown/alerts", headers=MASTER)
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "key_not_found")
    assert gw.received == []


def test_history_pages_and_filters_by_type(gateway: Callable[..., Gateway]) -> None:
    """limit/offset page newest first; ``type`` filters; bad values are OpenAI 400s."""
    gw = gateway()
    key = gw.create_key(max_budget_usd=1.0, soft_budget_usd=0.7, alert_thresholds=[10, 20, 30])
    gw.spend(key["id"], 0.75)
    assert (
        gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"])).status_code
        == 200
    )
    first = gw.history(key["id"], limit=3)
    assert (first["total"], len(first["data"]), first["has_more"]) == (4, 3, True)
    rest = gw.history(key["id"], limit=3, offset=3)
    assert (len(rest["data"]), rest["has_more"]) == (1, False)
    soft = gw.history(key["id"], type="budget.soft_limit_crossed")
    assert [alert["type"] for alert in soft["data"]] == ["budget.soft_limit_crossed"]
    bad = gw.client.get(f"/v1/keys/{key['id']}/alerts?limit=0", headers=MASTER)
    assert (bad.status_code, bad.json()["error"]["param"]) == (400, "limit")
    bad_type = gw.client.get(f"/v1/keys/{key['id']}/alerts?type=budget.nope", headers=MASTER)
    assert bad_type.status_code == 400


def test_the_test_event_is_signed_and_reports_each_destination(
    gateway: Callable[..., Gateway],
) -> None:
    """POST /v1/alerts/test sends one signed budget.test event and records nothing."""
    gw = gateway(statuses=[202])
    response = gw.client.post("/v1/alerts/test", headers=MASTER)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "budget_alert_test"
    assert body["deliveries"] == [
        {
            "destination": "https://hooks.example.com",
            "destination_id": body["deliveries"][0]["destination_id"],
            "delivered": True,
            "status_code": 202,
            "error": None,
        }
    ]
    received = verify(gw.received[0])
    assert received == body["payload"]
    assert received["type"] == "budget.test"
    assert gw.received[0].headers["webhook-id"] == body["id"]


def test_the_test_event_reports_a_failing_receiver(gateway: Callable[..., Gateway]) -> None:
    """A non-2xx answer is reported, not retried."""
    gw = gateway(statuses=[500])
    body = gw.client.post("/v1/alerts/test", headers=MASTER).json()
    assert body["deliveries"][0]["delivered"] is False
    assert body["deliveries"][0]["error"] == "HTTP 500"
    assert len(gw.received) == 1


def test_alerts_without_destinations_are_recorded_but_not_sent(
    gateway: Callable[..., Gateway],
) -> None:
    """Enabled with no URL: history and audit only; the test endpoint explains why."""
    gw = gateway(budget_alert_webhook_urls=[], budget_alert_webhook_secret=None)
    key = gw.create_key(max_budget_usd=1.0, alert_thresholds=[50])
    gw.spend(key["id"], 0.6)
    assert (
        gw.client.post("/v1/chat/completions", json=CHAT, headers=_bearer(key["key"])).status_code
        == 200
    )
    page = gw.history(key["id"])
    assert page["data"][0]["delivery_status"] == "not_sent"
    assert page["data"][0]["deliveries"] == []
    test = gw.client.post("/v1/alerts/test", headers=MASTER)
    assert (test.status_code, test.json()["error"]["code"]) == (400, "budget_alerts_not_configured")


class _RecordingListener:
    """Key spend listener that records what the router tells it."""

    def __init__(self) -> None:
        self.settled: list[tuple[str, str, float | None]] = []

    def key_spend_settled(
        self, api_key_id: str, request_id: str, settled_at: float | None = None
    ) -> None:
        self.settled.append((api_key_id, request_id, settled_at))

    def key_budget_refused(
        self, api_key_id: str, request_id: str, refused_at: float | None = None
    ) -> None:
        return None


async def test_the_router_reports_the_ledger_record_time(tmp_path: Path) -> None:
    """The listener gets the settled row's own timestamp, not a later clock reading."""
    settings = RouterSettings(  # type: ignore[call-arg]
        _env_file=None,
        audit_log_path=str(tmp_path / "audit-log.jsonl"),
        spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
        feedback_path=str(tmp_path / "feedback.sqlite3"),
    )
    registry = AdapterRegistry(
        {name: MockProviderAdapter(name) for name in ("openai", "anthropic", "google", "moonshot")}
    )
    listener = _RecordingListener()
    router = NexusRouter(settings, registry, key_spend_listener=listener)
    request = RouterRequest(
        request_id="req-1",
        messages=[ChatMessage(role="user", content="Summarize the on-call notes.")],
        api_key_id="vk_test",
        key_limits=KeyLimits(remaining_budget_usd=1.0),
        max_tokens=16,
    )
    await router.complete(request)
    with sqlite3.connect(settings.spend_ledger_path) as connection:
        (recorded_at,) = connection.execute(
            "SELECT recorded_at FROM spend_events WHERE request_id = 'req-1'"
        ).fetchone()
    assert listener.settled == [("vk_test", "req-1", recorded_at)]
