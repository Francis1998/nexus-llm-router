"""Budget alerts: threshold math, exactly-once recording, signed delivery, retries, SSRF."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from api.errors import GatewayError
from api.keys import KeyGate
from router.config import RouterSettings, default_model_catalog
from safety import alert_webhooks, budget_alerts
from safety.alert_webhooks import (
    DeliveryResult,
    WebhookConfig,
    WebhookSender,
    WebhookTargetError,
    check_resolved_target,
    check_webhook_url,
    is_refused_address,
    parse_webhook_secret,
    resolve_with_deadline,
    sign_payload,
)
from safety.budget_alerts import (
    EXHAUSTED,
    ORPHAN_GRACE_SECONDS,
    SOFT_LIMIT_CROSSED,
    THRESHOLD_CROSSED,
    BudgetAlertService,
    BudgetAlertStore,
    WebhookDispatcher,
    crossed_levels,
    next_threshold,
)
from safety.spend_ledger import SpendLedger
from safety.virtual_keys import (
    KeyRateLimiter,
    VirtualKey,
    VirtualKeyStore,
    budget_window,
    check_alert_thresholds,
)

# The Standard Webhooks reference test secret (public, test-only).
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # noqa: S105
URL = "https://hooks.example.com/nexus/budget"
PUBLIC_IP = "93.184.216.34"
DAY = 86_400.0
# 2026-12-06T12:00:00Z: the middle of a 1d budget window.
NOON = 1_796_558_400.0


def public_resolver(host: str, port: int) -> list[str]:
    """Resolve every host to one public address, without DNS."""
    return [PUBLIC_IP]


def verify_standard_webhook(secret: str, headers: httpx.Headers, body: bytes) -> dict[str, Any]:
    """Verify a Standard Webhooks request the way a receiver would, independently.

    Follows https://www.standardwebhooks.com/: the key is the base64 part of the
    ``whsec_`` secret, the signed content is ``{id}.{timestamp}.{body}``, and the
    header lists ``v1,<base64 HMAC-SHA256>`` signatures separated by spaces.
    """
    key = base64.b64decode(secret.split("_", 1)[1])
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    signatures = [
        part.split(",", 1)[1]
        for part in headers["webhook-signature"].split(" ")
        if part.startswith("v1,")
    ]
    if not any(hmac.compare_digest(expected, signature) for signature in signatures):
        raise ValueError("invalid signature")
    decoded: dict[str, Any] = json.loads(body)
    return decoded


class Clock:
    """Settable Unix clock."""

    def __init__(self, now: float = NOON) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Receiver:
    """Mock webhook endpoint answering with scripted statuses (default 204)."""

    def __init__(self, statuses: list[int] | None = None) -> None:
        self.statuses = list(statuses or [])
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if self.statuses else 204
        headers = {"location": "https://hooks.example.com/elsewhere"} if status == 302 else {}
        return httpx.Response(status, headers=headers)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def webhook_config(**overrides: object) -> WebhookConfig:
    fields: dict[str, object] = {
        "urls": (URL,),
        "secret": parse_webhook_secret(SECRET),
        "max_attempts": 3,
        "retry_base_seconds": 5.0,
        "retry_max_seconds": 60.0,
    }
    return WebhookConfig(**(fields | overrides))


class Harness:
    """Key store, ledger, alert store, service, and dispatcher over one directory."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        clock: Clock | None = None,
        receiver: Receiver | None = None,
        config: WebhookConfig | None = None,
    ) -> None:
        self.clock = clock or Clock()
        self.receiver = receiver or Receiver()
        self.config = config or webhook_config()
        self.keys = VirtualKeyStore(tmp_path / "virtual-keys.sqlite3", clock=self.clock)
        self.ledger = SpendLedger(tmp_path / "spend-ledger.sqlite3")
        self.store = BudgetAlertStore(tmp_path / "virtual-keys.sqlite3")
        self.audit: list[dict[str, object]] = []
        sender = WebhookSender(
            self.config, transport=self.receiver.transport, resolver=public_resolver
        )
        self.dispatcher = WebhookDispatcher(
            self.store, self.config, sender=sender, clock=self.clock, background=False
        )
        self.service = BudgetAlertService(
            store=self.store,
            keys=self.keys,
            ledger=self.ledger,
            config=self.config,
            dispatcher=self.dispatcher,
            sender=sender,
            audit=lambda record: self.audit.append(dict(record)),
            clock=self.clock,
        )

    def key(self, **fields: object) -> VirtualKey:
        defaults: dict[str, object] = {"max_budget_usd": 1.0, "budget_duration": "1d"}
        return self.keys.create(**(defaults | fields))[1]

    def spend(self, key: VirtualKey, cost: float) -> None:
        self.ledger.record(
            request_id=f"req-{len(self.audit)}-{cost}",
            tenant="t",
            provider="openai",
            model="gpt-6.2-sol",
            cost_usd=cost,
            recorded_at=self.clock(),
            api_key_id=key.key_id,
        )

    def settle(self, key: VirtualKey, cost: float) -> list[str]:
        """Record spend and evaluate, like the router after a completion."""
        self.spend(key, cost)
        recorded = self.service.evaluate(self.keys.get(key.key_id), request_id="req")
        return [_label(json.loads(candidate.payload)) for candidate in recorded]


def _label(payload: dict[str, Any]) -> str:
    data = payload["data"]
    if payload["type"] == THRESHOLD_CROSSED:
        return f"{data['threshold_percent']}%"
    return {SOFT_LIMIT_CROSSED: "soft", EXHAUSTED: "exhausted"}[payload["type"]]


# --- Threshold math ------------------------------------------------------------


def test_one_request_can_cross_several_thresholds_and_the_soft_budget() -> None:
    """Every reached level is returned, lowest amount first."""
    levels = crossed_levels(0.93, max_budget_usd=1.0, soft_budget_usd=0.9, thresholds=[95, 50, 80])
    assert [(level.event_type, level.threshold_percent) for level in levels] == [
        (THRESHOLD_CROSSED, 50),
        (THRESHOLD_CROSSED, 80),
        (SOFT_LIMIT_CROSSED, None),
    ]
    assert levels[1].amount_usd == pytest.approx(0.8)


def test_a_level_is_crossed_at_its_amount_despite_float_rounding() -> None:
    """0.1 + 0.2 is a hair above 0.3 and 0.7 * 3 a hair below 2.1: both count as reached."""
    assert crossed_levels(0.1 + 0.2, max_budget_usd=0.6, soft_budget_usd=None, thresholds=[50])
    spend = 0.7 + 0.7 + 0.7
    assert spend < 2.1
    assert crossed_levels(spend, max_budget_usd=3.0, soft_budget_usd=None, thresholds=[70])
    assert not crossed_levels(0.29, max_budget_usd=0.6, soft_budget_usd=None, thresholds=[50])


def test_thresholds_need_a_finite_positive_hard_budget_but_a_soft_budget_does_not() -> None:
    """Without a hard budget only the soft budget can alert; a $0 budget has no thresholds."""
    assert crossed_levels(5.0, max_budget_usd=math.inf, soft_budget_usd=None, thresholds=[50]) == []
    assert crossed_levels(5.0, max_budget_usd=0.0, soft_budget_usd=None, thresholds=[50]) == []
    soft_only = crossed_levels(5.0, max_budget_usd=math.inf, soft_budget_usd=2.0, thresholds=[50])
    assert [level.event_type for level in soft_only] == [SOFT_LIMIT_CROSSED]


def test_next_threshold_is_the_lowest_unreached_one() -> None:
    """The key info view names the next threshold, or None once all are reached."""
    assert next_threshold(0.0, max_budget_usd=2.0, thresholds=[80, 50]) == (50, 1.0)
    assert next_threshold(1.2, max_budget_usd=2.0, thresholds=[80, 50]) == (80, pytest.approx(1.6))
    assert next_threshold(1.7, max_budget_usd=2.0, thresholds=[80, 50]) is None
    assert next_threshold(0.0, max_budget_usd=math.inf, thresholds=[50]) is None


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([0], "from 1 to 100"),
        ([101], "from 1 to 100"),
        ([50.0], "from 1 to 100"),
        ([True], "from 1 to 100"),
        ([50, 50], "must not repeat"),
        (list(range(1, 12)), "at most 10"),
        ("50", "list of percentages"),
    ],
)
def test_alert_thresholds_are_validated(value: object, message: str) -> None:
    """Thresholds are 1-10 unique whole percentages from 1 to 100."""
    with pytest.raises(ValueError, match=message):
        check_alert_thresholds(value)


def test_alert_thresholds_are_sorted_and_an_empty_list_turns_them_off() -> None:
    """Input order does not matter; [] is kept (no threshold alerts), None means default."""
    assert check_alert_thresholds([90, 25, 50]) == (25, 50, 90)
    assert check_alert_thresholds([]) == ()
    assert check_alert_thresholds(None) is None


# --- Key fields ---------------------------------------------------------------


def test_soft_budget_and_thresholds_are_stored_and_validated(tmp_path: Path) -> None:
    """The soft budget must stay below the hard budget, on create and on update."""
    store = VirtualKeyStore(tmp_path / "keys.sqlite3")
    _, key = store.create(max_budget_usd=10.0, soft_budget_usd=8.0, alert_thresholds=[90, 50])
    assert key.soft_budget_usd == 8.0
    assert key.alert_thresholds == (50, 90)
    reopened = VirtualKeyStore(tmp_path / "keys.sqlite3").get(key.key_id)
    assert (reopened.soft_budget_usd, reopened.alert_thresholds) == (8.0, (50, 90))
    with pytest.raises(ValueError, match="soft_budget_usd must be below max_budget_usd"):
        store.create(max_budget_usd=5.0, soft_budget_usd=5.0)
    with pytest.raises(ValueError, match="soft_budget_usd must be below max_budget_usd"):
        store.update(key.key_id, {"max_budget_usd": 7.5})
    with pytest.raises(ValueError, match="soft_budget_usd must be > 0"):
        store.update(key.key_id, {"soft_budget_usd": 0})
    updated = store.update(key.key_id, {"max_budget_usd": None, "alert_thresholds": None})
    assert (updated.max_budget_usd, updated.soft_budget_usd) == (math.inf, 8.0)
    assert updated.alert_thresholds is None


# --- Recording: exactly once ----------------------------------------------------


def test_settlement_records_each_level_once_per_window(tmp_path: Path) -> None:
    """Several thresholds in one request, then nothing new until spend crosses more."""
    harness = Harness(tmp_path)
    key = harness.key(soft_budget_usd=0.9, alert_thresholds=[50, 80, 95])
    assert harness.settle(key, 0.30) == []
    assert harness.settle(key, 0.55) == ["50%", "80%"]
    assert harness.settle(key, 0.01) == []
    assert harness.settle(key, 0.06) == ["soft"]
    assert harness.settle(key, 0.05) == ["95%"]
    assert [record["type"] for record in harness.audit] == [
        THRESHOLD_CROSSED,
        THRESHOLD_CROSSED,
        SOFT_LIMIT_CROSSED,
        THRESHOLD_CROSSED,
    ]
    alerts, total = harness.store.history(key.key_id)
    assert total == 4
    assert [alert.threshold_percent for alert in alerts] == [95, None, 80, 50]


def test_exhausted_is_recorded_once_per_window_and_a_new_window_re_arms_alerts(
    tmp_path: Path,
) -> None:
    """The first refusal in a window alerts; the next window starts from zero."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    assert harness.settle(key, 1.0) == ["50%"]
    first = harness.service.evaluate(harness.keys.get(key.key_id), refused="budget_reached")
    second = harness.service.evaluate(harness.keys.get(key.key_id), refused="budget_reached")
    assert [json.loads(candidate.payload)["type"] for candidate in first] == [EXHAUSTED]
    assert json.loads(first[0].payload)["data"]["reason"] == "budget_reached"
    assert second == []

    harness.clock.now += DAY
    assert harness.settle(key, 0.6) == ["50%"]
    refused = harness.service.evaluate(harness.keys.get(key.key_id), refused="budget_reached")
    assert len(refused) == 1
    windows = {alert.window_start for alert in harness.store.history(key.key_id)[0]}
    midnight = NOON - DAY / 2
    assert budget_window("1d", NOON) == (midnight, midnight + DAY)
    assert windows == {midnight, midnight + DAY}


def test_an_early_oversized_refusal_does_not_hide_the_budget_running_out(
    tmp_path: Path,
) -> None:
    """budget.exhausted is recorded once per window and reason, not once per window."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[])
    harness.spend(key, 0.2)
    early = harness.service.evaluate(harness.keys.get(key.key_id), refused="insufficient_budget")
    data = json.loads(early[0].payload)["data"]
    assert (data["reason"], data["remaining_usd"]) == ("insufficient_budget", 0.8)
    assert (
        harness.service.evaluate(harness.keys.get(key.key_id), refused="insufficient_budget") == []
    )
    harness.spend(key, 0.8)
    late = harness.service.evaluate(harness.keys.get(key.key_id), refused="budget_reached")
    assert [json.loads(candidate.payload)["data"]["reason"] for candidate in late] == [
        "budget_reached"
    ]
    assert harness.service.evaluate(harness.keys.get(key.key_id), refused="budget_reached") == []


def test_lifetime_budgets_and_budget_changes(tmp_path: Path) -> None:
    """A lifetime budget alerts once; raising the budget re-arms its thresholds."""
    harness = Harness(tmp_path)
    key = harness.key(budget_duration=None, alert_thresholds=[50])
    assert harness.settle(key, 0.6) == ["50%"]
    harness.clock.now += 30 * DAY
    assert harness.settle(key, 0.01) == []
    harness.keys.update(key.key_id, {"max_budget_usd": 1.2})
    assert harness.settle(key, 0.0) == ["50%"]
    payload = harness.store.history(key.key_id)[0][0].payload
    assert payload["data"]["max_budget_usd"] == 1.2  # type: ignore[index]


def test_alerts_are_never_duplicated_across_a_store_reopen(tmp_path: Path) -> None:
    """A restarted gateway (new store and service objects) does not repeat alerts."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50, 80])
    assert harness.settle(key, 0.9) == ["50%", "80%"]
    restarted = Harness(tmp_path, clock=harness.clock)
    assert restarted.service.evaluate(restarted.keys.get(key.key_id)) == []
    assert restarted.store.history(key.key_id)[1] == 2


def test_concurrent_settlements_in_several_processes_record_each_alert_once(
    tmp_path: Path,
) -> None:
    """Eight gateways evaluating the same key at once record every level exactly once."""
    base = Harness(tmp_path)
    key = base.key(soft_budget_usd=0.9, alert_thresholds=[25, 50, 75])
    base.spend(key, 0.95)
    gateways = [Harness(tmp_path, clock=base.clock) for _ in range(8)]
    barrier = threading.Barrier(len(gateways))
    results: list[int] = []
    lock = threading.Lock()

    def settle(gateway: Harness) -> None:
        barrier.wait()
        recorded = gateway.service.evaluate(gateway.keys.get(key.key_id))
        with lock:
            results.append(len(recorded))

    threads = [threading.Thread(target=settle, args=(gateway,)) for gateway in gateways]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(results) == 4
    alerts, total = base.store.history(key.key_id)
    assert total == 4
    assert sorted(alert.event_type for alert in alerts).count(THRESHOLD_CROSSED) == 3
    assert sum(len(alert.deliveries) for alert in alerts) == 4


def test_the_payload_names_the_key_but_never_its_secret(tmp_path: Path) -> None:
    """Payloads carry the key id, alias, and display prefix, never the raw key."""
    harness = Harness(tmp_path)
    raw_key, key = harness.keys.create(
        alias="search-team", max_budget_usd=2.0, budget_duration="1d", alert_thresholds=[50]
    )
    harness.settle(key, 1.5)
    payload = harness.store.history(key.key_id)[0][0].payload
    data = payload["data"]
    assert isinstance(data, dict)
    assert data["key"] == {
        "id": key.key_id,
        "alias": "search-team",
        "key_prefix": key.key_prefix,
        "tenant": None,
    }
    assert data["window"]["duration"] == "1d"
    assert (data["spend_usd"], data["max_budget_usd"], data["threshold_usd"]) == (1.5, 2.0, 1.0)
    assert raw_key not in json.dumps(payload) and raw_key not in json.dumps(harness.audit)
    assert payload["id"] == harness.store.history(key.key_id)[0][0].event_id


def test_payload_amounts_carry_no_float_noise(tmp_path: Path) -> None:
    """0.1 + 0.2 of a $0.6 budget is reported as $0.3 spent and $0.3 remaining."""
    harness = Harness(tmp_path)
    key = harness.key(max_budget_usd=0.6, alert_thresholds=[50])
    harness.settle(key, 0.1)
    harness.settle(key, 0.2)
    data = harness.store.history(key.key_id)[0][0].payload["data"]
    assert isinstance(data, dict)
    assert (data["spend_usd"], data["remaining_usd"], data["threshold_usd"]) == (0.3, 0.3, 0.3)


# --- Signing and delivery ---------------------------------------------------------


def test_signatures_match_the_standard_webhooks_reference_vector() -> None:
    """The reference libraries' test vector (standard-webhooks/libraries/*/tests)."""
    key = parse_webhook_secret(SECRET)
    signature = sign_payload(
        key, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
    )
    assert signature == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


@pytest.mark.parametrize(
    "secret", ["MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "whsec_not base64!", "whsec_c2hvcnQ="]
)
def test_malformed_secrets_are_refused_without_echoing_them(secret: str) -> None:
    """A secret must be whsec_ plus the base64 of 24-64 bytes."""
    with pytest.raises(ValueError, match="webhook secret") as error:
        parse_webhook_secret(secret)
    assert secret not in str(error.value)


def test_delivered_webhooks_verify_with_an_independent_verifier(tmp_path: Path) -> None:
    """Each alert is one signed POST per destination; tampering breaks the signature."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50, 80])
    harness.settle(key, 0.85)
    assert harness.dispatcher.deliver_due() == 2
    bodies = []
    for request in harness.receiver.requests:
        assert request.method == "POST" and request.url.path == "/nexus/budget"
        assert request.headers["host"] == "hooks.example.com"
        assert request.headers["content-type"] == "application/json"
        assert request.headers["webhook-timestamp"] == str(int(NOON))
        bodies.append(verify_standard_webhook(SECRET, request.headers, request.content))
        with pytest.raises(ValueError, match="invalid signature"):
            verify_standard_webhook(SECRET, request.headers, request.content + b" ")
    assert [body["data"]["threshold_percent"] for body in bodies] == [50, 80]
    assert {body["id"] for body in bodies} == {
        request.headers["webhook-id"] for request in harness.receiver.requests
    }
    statuses = [alert.delivery_status for alert in harness.store.history(key.key_id)[0]]
    assert statuses == ["delivered", "delivered"]
    assert harness.dispatcher.deliver_due() == 0


def test_failed_deliveries_retry_with_exponential_backoff_then_fail(tmp_path: Path) -> None:
    """5 s, then 10 s; the third failure (max_attempts=3) is final. Same id, new timestamps."""
    harness = Harness(tmp_path, receiver=Receiver([500, 503, 502]))
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.5)
    assert harness.dispatcher.deliver_due() == 1
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.last_status_code) == ("pending", 1, 500)
    assert delivery.next_attempt_at == NOON + 5.0
    harness.clock.now += 4.9
    assert harness.dispatcher.deliver_due() == 0
    harness.clock.now = NOON + 5.0
    assert harness.dispatcher.deliver_due() == 1
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert (delivery.status, delivery.next_attempt_at) == ("pending", NOON + 15.0)
    harness.clock.now = NOON + 15.0
    assert harness.dispatcher.deliver_due() == 1
    alert = harness.store.history(key.key_id)[0][0]
    delivery = alert.deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.last_error) == ("failed", 3, "HTTP 502")
    assert alert.delivery_status == "failed"
    harness.clock.now += 3600
    assert harness.dispatcher.deliver_due() == 0
    requests = harness.receiver.requests
    assert len({request.headers["webhook-id"] for request in requests}) == 1
    assert [request.headers["webhook-timestamp"] for request in requests] == [
        str(int(NOON)),
        str(int(NOON + 5)),
        str(int(NOON + 15)),
    ]
    for request in requests:
        verify_standard_webhook(SECRET, request.headers, request.content)


def test_a_retry_after_a_transport_error_succeeds(tmp_path: Path) -> None:
    """A connection error is retried like a 5xx; the delay is capped at retry_max_seconds."""
    calls: list[httpx.Request] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200)

    config = webhook_config(retry_base_seconds=50.0, retry_max_seconds=60.0)
    assert [config.retry_delay(attempts) for attempts in (1, 2, 3)] == [50.0, 60.0, 60.0]
    harness = Harness(tmp_path, config=config)
    harness.dispatcher = WebhookDispatcher(
        harness.store,
        config,
        sender=WebhookSender(
            config, transport=httpx.MockTransport(flaky), resolver=public_resolver
        ),
        clock=harness.clock,
        background=False,
    )
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.5)
    harness.dispatcher.deliver_due()
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert delivery.status == "pending" and "ConnectError" in (delivery.last_error or "")
    harness.clock.now += 50
    harness.dispatcher.deliver_due()
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.last_error) == ("delivered", 2, None)


def test_redirects_are_not_followed(tmp_path: Path) -> None:
    """A 3xx is a failed attempt: the gateway never chases a redirect to another host."""
    harness = Harness(tmp_path, receiver=Receiver([302]))
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.5)
    harness.dispatcher.deliver_due()
    assert len(harness.receiver.requests) == 1
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert (delivery.status, delivery.last_status_code) == ("pending", 302)


def test_a_destination_removed_from_the_settings_is_never_called(tmp_path: Path) -> None:
    """A URL that is no longer configured is left alone for the grace period, then failed."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.5)
    other = webhook_config(urls=("https://other.example.com/hook",))
    dispatcher = WebhookDispatcher(
        harness.store,
        other,
        sender=WebhookSender(other, transport=harness.receiver.transport, resolver=public_resolver),
        clock=harness.clock,
        background=False,
    )
    assert dispatcher.deliver_due() == 0
    assert harness.store.history(key.key_id)[0][0].deliveries[0].status == "pending"
    harness.clock.now += ORPHAN_GRACE_SECONDS
    assert dispatcher.deliver_due() == 0
    assert harness.receiver.requests == []
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert delivery.status == "failed"
    assert "no longer" in (delivery.last_error or "")


def test_a_lease_keeps_two_dispatchers_from_sending_the_same_attempt(tmp_path: Path) -> None:
    """A claimed delivery is invisible to other dispatchers until its lease ends."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.5)
    first = harness.store.claim_due(NOON, limit=10, lease_seconds=40)
    assert len(first) == 1
    assert harness.store.claim_due(NOON + 39, limit=10, lease_seconds=40) == []
    assert harness.store.next_due() == NOON + 40
    assert len(harness.store.claim_due(NOON + 40, limit=10, lease_seconds=40)) == 1


# --- SSRF guard -----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.com/x",
        "https://127.0.0.1/x",
        "https://10.1.2.3/x",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/x",
        "https://[::ffff:192.168.1.1]/x",
        "https://localhost:8443/x",
        "https://user:pass@hooks.example.com/x",
        "ftp://hooks.example.com/x",
        "https:///x",
    ],
)
def test_unsafe_webhook_urls_are_refused(url: str) -> None:
    """Only https URLs to public hosts are accepted by default."""
    with pytest.raises(WebhookTargetError):
        check_webhook_url(url)


def test_development_opt_ins_allow_local_http_receivers() -> None:
    """Local receivers need both explicit opt-ins."""
    url = "http://127.0.0.1:8787/hook"
    with pytest.raises(WebhookTargetError):
        check_webhook_url(url, allow_private_targets=True)
    with pytest.raises(WebhookTargetError):
        check_webhook_url(url, allow_insecure_http=True)
    assert check_webhook_url(url, allow_insecure_http=True, allow_private_targets=True) == url


def test_host_names_resolving_to_private_addresses_are_refused() -> None:
    """The DNS-time check refuses a public-looking name that resolves inside the network."""

    def rebinding(host: str, port: int) -> list[str]:
        return [PUBLIC_IP, "10.0.0.7"]

    with pytest.raises(WebhookTargetError):
        check_resolved_target(URL, allow_private_targets=False, resolver=rebinding)
    check_resolved_target(URL, allow_private_targets=False, resolver=public_resolver)
    check_resolved_target(URL, allow_private_targets=True, resolver=rebinding)


def test_a_refused_target_fails_at_once_without_a_request(tmp_path: Path) -> None:
    """A delivery whose host resolves to a private address is failed, not retried."""
    receiver = Receiver()
    config = webhook_config()
    sender = WebhookSender(
        config, transport=receiver.transport, resolver=lambda host, port: ["192.168.0.10"]
    )
    result = sender.send(URL, "evt_1", b"{}", int(NOON))
    assert (result.ok, result.retryable) == (False, False)
    assert receiver.requests == []


def test_a_dns_failure_is_retryable() -> None:
    """A host that does not resolve yet is retried like a network error."""

    def broken(host: str, port: int) -> list[str]:
        raise OSError("temporary failure in name resolution")

    sender = WebhookSender(webhook_config(), transport=Receiver().transport, resolver=broken)
    result = sender.send(URL, "evt_1", b"{}", int(NOON))
    assert (result.ok, result.retryable) == (False, True)
    assert "DNS lookup failed" in (result.error or "")


# --- Settings -------------------------------------------------------------------


def test_budget_alerts_are_off_by_default() -> None:
    """Default settings evaluate nothing and send nothing."""
    settings = RouterSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.budget_alerts_enabled is False
    assert settings.budget_alert_webhook_urls == []
    assert settings.budget_alert_default_thresholds == [50, 80, 95]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"budget_alert_webhook_urls": [URL]}, "NEXUS_BUDGET_ALERT_WEBHOOK_SECRET is required"),
        (
            {
                "budget_alert_webhook_urls": ["http://hooks.example.com"],
                "budget_alert_webhook_secret": SECRET,
            },
            "must use https",
        ),
        (
            {
                "budget_alert_webhook_urls": ["https://10.0.0.1/x"],
                "budget_alert_webhook_secret": SECRET,
            },
            "non-public",
        ),
        (
            {"budget_alert_webhook_urls": [URL, URL], "budget_alert_webhook_secret": SECRET},
            "must not repeat",
        ),
        ({"budget_alert_webhook_secret": "whsec_c2hvcnQ="}, "24 to 64 bytes"),
        ({"budget_alert_default_thresholds": [0]}, "from 1 to 100"),
        (
            {"budget_alert_retry_base_seconds": 60.0, "budget_alert_retry_max_seconds": 30.0},
            "RETRY_MAX_SECONDS",
        ),
    ],
)
def test_budget_alert_settings_are_validated(overrides: dict[str, Any], message: str) -> None:
    """Misconfigured alerting fails at startup, and errors never echo the secret."""
    with pytest.raises(ValidationError, match=message) as error:
        RouterSettings(_env_file=None, **overrides)  # type: ignore[call-arg]
    assert SECRET not in str(error.value)


def test_dispatcher_thread_delivers_in_the_background(tmp_path: Path) -> None:
    """With background=True, notify() starts the thread and alerts arrive without polling."""
    delivered = threading.Event()
    receiver = Receiver()

    def handler(request: httpx.Request) -> httpx.Response:
        response = receiver(request)
        delivered.set()
        return response

    harness = Harness(tmp_path)
    sender = WebhookSender(
        harness.config, transport=httpx.MockTransport(handler), resolver=public_resolver
    )
    dispatcher = WebhookDispatcher(
        harness.store, harness.config, sender=sender, clock=harness.clock
    )
    harness.service = BudgetAlertService(
        store=harness.store,
        keys=harness.keys,
        ledger=harness.ledger,
        config=harness.config,
        dispatcher=dispatcher,
        clock=harness.clock,
    )
    try:
        key = harness.key(alert_thresholds=[50])
        harness.settle(key, 0.6)
        assert delivered.wait(5.0)
    finally:
        dispatcher.stop()
    verify_standard_webhook(SECRET, receiver.requests[0].headers, receiver.requests[0].content)


# --- Review findings (PR #370) ------------------------------------------------------------


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll ``predicate`` until it holds or ``timeout`` seconds pass."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_settlement_never_waits_for_alert_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router's listener call returns at once; a slow alert store delays only the alert."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.spend(key, 0.6)
    release = threading.Event()
    record = harness.store.record

    def slow_record(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        release.wait(5.0)
        return record(*args, **kwargs)

    monkeypatch.setattr(harness.store, "record", slow_record)
    started = time.monotonic()
    harness.service.key_spend_settled(key.key_id, "req-1")
    assert time.monotonic() - started < 1.0
    release.set()
    assert wait_for(lambda: harness.store.history(key.key_id)[1] == 1)


def test_deliveries_connect_to_the_address_that_passed_the_check() -> None:
    """The request goes to the checked IP; Host and TLS SNI keep the hostname."""
    receiver = Receiver()
    sender = WebhookSender(webhook_config(), transport=receiver.transport, resolver=public_resolver)
    assert sender.send(URL, "evt_1", b"{}", int(NOON)).ok
    request = receiver.requests[0]
    assert (request.url.host, request.url.path) == (PUBLIC_IP, "/nexus/budget")
    assert request.headers["host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"


def test_environment_proxies_cannot_bypass_the_address_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPS_PROXY is not trusted: a proxy would resolve and connect to the host itself."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    clients: list[httpx.Client] = []
    real_client = httpx.Client

    def recording_client(*args: Any, **kwargs: Any) -> httpx.Client:  # noqa: ANN401
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", recording_client)
    receiver = Receiver()
    sender = WebhookSender(webhook_config(), transport=receiver.transport, resolver=public_resolver)
    assert sender.send(URL, "evt_1", b"{}", int(NOON)).ok
    assert [client.trust_env for client in clients] == [False]


@pytest.mark.parametrize("url", ["https://a..b/x", f"https://{'a' * 64}.example.com/x"])
def test_malformed_host_names_are_refused(url: str) -> None:
    """Empty or over-long labels never reach the resolver."""
    with pytest.raises(WebhookTargetError):
        check_webhook_url(url)


def test_a_host_the_resolver_cannot_encode_fails_without_raising() -> None:
    """A resolver's UnicodeError is a final failure, not an exception in the dispatcher."""

    def idna_error(host: str, port: int) -> list[str]:
        raise UnicodeError("label empty or too long")

    sender = WebhookSender(webhook_config(), transport=Receiver().transport, resolver=idna_error)
    result = sender.send(URL, "evt_1", b"{}", int(NOON))
    assert (result.ok, result.retryable) == (False, False)


class _FlakySender:
    """Sender double: the first attempt raises, later ones succeed."""

    def __init__(self) -> None:
        self.calls = 0

    def send(self, url: str, message_id: str, payload: bytes, timestamp: int) -> DeliveryResult:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("unexpected sender bug")
        return DeliveryResult(True, status_code=204)


def test_one_failing_delivery_never_blocks_the_others(tmp_path: Path) -> None:
    """An unexpected error in one attempt is recorded and the next delivery still goes out."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50, 80])
    harness.settle(key, 0.9)
    sender = _FlakySender()
    dispatcher = WebhookDispatcher(
        harness.store, harness.config, sender=sender, clock=harness.clock, background=False
    )
    assert dispatcher.deliver_due() == 2
    statuses = sorted(alert.deliveries[0].status for alert in harness.store.history(key.key_id)[0])
    assert statuses == ["delivered", "pending"]


def test_a_stale_attempt_cannot_overwrite_a_newer_delivery(tmp_path: Path) -> None:
    """A dispatcher whose lease expired mid-attempt cannot undo another one's success."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.6)
    entered, release = threading.Event(), threading.Event()

    def slow_failure(request: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(5.0)
        return httpx.Response(500)

    slow = WebhookDispatcher(
        harness.store,
        harness.config,
        sender=WebhookSender(
            harness.config, transport=httpx.MockTransport(slow_failure), resolver=public_resolver
        ),
        clock=harness.clock,
        background=False,
    )
    worker = threading.Thread(target=slow.deliver_due)
    worker.start()
    assert entered.wait(5.0)
    harness.clock.now += 3600
    assert harness.dispatcher.deliver_due() == 1
    release.set()
    worker.join(5.0)
    delivery = harness.store.history(key.key_id)[0][0].deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.last_status_code) == ("delivered", 1, 204)


def test_each_delivery_is_claimed_right_before_its_attempt(tmp_path: Path) -> None:
    """Slow attempts never let another dispatcher send a delivery this one still holds."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[30, 60, 90])
    harness.settle(key, 0.95)
    sent: list[str] = []
    other = Receiver()
    other_dispatcher = WebhookDispatcher(
        harness.store,
        harness.config,
        sender=WebhookSender(harness.config, transport=other.transport, resolver=public_resolver),
        clock=harness.clock,
        background=False,
    )

    def slow(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["webhook-id"])
        harness.clock.now += 30
        if len(sent) == 2:
            other_dispatcher.deliver_due()
        return httpx.Response(204)

    dispatcher = WebhookDispatcher(
        harness.store,
        harness.config,
        sender=WebhookSender(
            harness.config, transport=httpx.MockTransport(slow), resolver=public_resolver
        ),
        clock=harness.clock,
        background=False,
    )
    dispatcher.deliver_due()
    ids = sent + [request.headers["webhook-id"] for request in other.requests]
    assert sorted(ids) == sorted({alert.event_id for alert in harness.store.history(key.key_id)[0]})


@pytest.mark.parametrize("value", [[True], ["50"], [50.0]])
def test_default_thresholds_must_be_integers(value: list[object]) -> None:
    """true, "50", and 50.0 are not silently turned into percentages."""
    with pytest.raises(ValidationError):
        RouterSettings(_env_file=None, budget_alert_default_thresholds=value)  # type: ignore[call-arg]


def test_a_slow_dns_lookup_is_bounded_by_the_attempt_timeout() -> None:
    """A resolver that hangs costs at most the timeout and the attempt is retried later."""

    def hanging(host: str, port: int) -> list[str]:
        time.sleep(2.0)
        return [PUBLIC_IP]

    receiver = Receiver()
    sender = WebhookSender(
        webhook_config(timeout_seconds=0.2), transport=receiver.transport, resolver=hanging
    )
    started = time.monotonic()
    result = sender.send(URL, "evt_1", b"{}", int(NOON))
    assert time.monotonic() - started < 1.5
    assert (result.ok, result.retryable, receiver.requests) == (False, True, [])


def test_queued_deliveries_fail_after_every_destination_is_removed(tmp_path: Path) -> None:
    """With no URL left, the dispatcher still starts and settles what an earlier run queued."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.6)
    harness.clock.now += ORPHAN_GRACE_SECONDS
    dispatcher = WebhookDispatcher(
        harness.store, webhook_config(urls=()), clock=harness.clock, idle_seconds=0.05
    )
    try:
        dispatcher.start()
        assert wait_for(
            lambda: harness.store.history(key.key_id)[0][0].deliveries[0].status == "failed"
        )
    finally:
        dispatcher.stop()


def test_a_refusal_is_recorded_in_the_window_it_happened_in(tmp_path: Path) -> None:
    """The gate's 402 just before a reset is not attributed to the next window."""
    midnight = NOON + DAY / 2
    gate_clock, alert_clock = Clock(midnight - 0.5), Clock(midnight + 0.5)
    harness = Harness(tmp_path, clock=alert_clock)
    raw_key, key = harness.keys.create(
        max_budget_usd=1.0, budget_duration="1d", alert_thresholds=[]
    )
    harness.ledger.record(
        request_id="r1",
        tenant="t",
        provider="openai",
        model="gpt-6.2-sol",
        cost_usd=1.0,
        recorded_at=midnight - 60,
        api_key_id=key.key_id,
    )
    settings = RouterSettings(_env_file=None, auth_mode="virtual_keys", master_key="m" * 32)  # type: ignore[call-arg]
    gate = KeyGate(
        settings=settings,
        store=harness.keys,
        ledger=harness.ledger,
        catalog=default_model_catalog(),
        rate_limiter=KeyRateLimiter(),
        clock=gate_clock,
        alerts=harness.service,
    )
    with pytest.raises(GatewayError):
        gate.admit(f"Bearer {raw_key}", metered=True)
    assert wait_for(lambda: harness.store.history(key.key_id)[1] == 1)
    alert = harness.store.history(key.key_id)[0][0]
    assert (alert.event_type, alert.window_end, alert.spend_usd) == (EXHAUSTED, midnight, 1.0)


def test_spend_after_the_window_ends_is_not_counted_in_it(tmp_path: Path) -> None:
    """Window spend is bounded on both sides: a later window's rows never cross this one."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.spend(key, 0.3)
    harness.ledger.record(
        request_id="next-window",
        tenant="t",
        provider="openai",
        model="gpt-6.2-sol",
        cost_usd=0.5,
        recorded_at=NOON + DAY,
        api_key_id=key.key_id,
    )
    assert harness.service.evaluate(harness.keys.get(key.key_id)) == []


@pytest.mark.parametrize(
    "fields",
    [{"max_budget_usd": None}, {"max_budget_usd": 1.0, "alert_thresholds": []}],
)
def test_keys_that_cannot_alert_skip_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict[str, object]
) -> None:
    """No hard-budget threshold and no soft budget: settlement reads no spend."""
    harness = Harness(tmp_path)
    key = harness.key(**fields)

    def no_scan(*args: object, **kwargs: object) -> tuple[float, int]:
        raise AssertionError("the ledger was scanned")

    monkeypatch.setattr(harness.ledger, "key_spend", no_scan)
    assert harness.service.evaluate(harness.keys.get(key.key_id)) == []


def test_a_new_window_length_with_the_same_start_re_arms_alerts(tmp_path: Path) -> None:
    """1h -> 1d at 00:30 UTC: both windows start at 00:00 but are different windows."""
    harness = Harness(tmp_path, clock=Clock(NOON - DAY / 2 + 1800))
    key = harness.key(budget_duration="1h", alert_thresholds=[50])
    assert harness.settle(key, 0.6) == ["50%"]
    harness.keys.update(key.key_id, {"budget_duration": "1d"})
    assert harness.settle(key, 0.0) == ["50%"]


def test_restoring_an_earlier_budget_re_arms_alerts(tmp_path: Path) -> None:
    """$1 -> $2 -> $1 in one window: the restored budget's 50 % alerts again."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    assert harness.settle(key, 0.6) == ["50%"]
    harness.keys.update(key.key_id, {"max_budget_usd": 2.0})
    assert harness.settle(key, 0.0) == []
    harness.keys.update(key.key_id, {"max_budget_usd": 1.0})
    assert harness.settle(key, 0.0) == ["50%"]


def test_the_webhook_config_never_shows_its_signing_key() -> None:
    """The dataclass repr (debug output, error reports) leaves the HMAC key out."""
    key = parse_webhook_secret(SECRET)
    shown = repr(webhook_config())
    assert repr(key) not in shown and key.hex() not in shown


def test_webhook_urls_never_reach_the_httpx_request_log(caplog: pytest.LogCaptureFixture) -> None:
    """httpx logs URLs at INFO: webhook paths can carry tokens; other requests stay logged."""
    caplog.set_level(logging.INFO, logger="httpx")
    url = "https://hooks.example.com/services/T000/B000/s3cr3t-token?sig=abc"
    receiver = Receiver()
    sender = WebhookSender(
        webhook_config(urls=(url,)), transport=receiver.transport, resolver=public_resolver
    )
    assert sender.send(url, "evt_1", b"{}", int(NOON)).ok
    with httpx.Client(transport=receiver.transport) as client:
        client.get("https://api.example.com/v1/models")
    assert "s3cr3t-token" not in caplog.text and "sig=abc" not in caplog.text
    assert "api.example.com" in caplog.text


# --- Post-merge review findings (#370) ------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "refused"),
    [
        ("fec0::1", True),
        ("4000::1", True),
        ("64:ff9b::a00:1", True),
        ("64:ff9b::808:808", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_site_local_reserved_and_nat64_private_targets_are_refused(
    address: str, refused: bool
) -> None:
    """is_global accepts fec0::/10 and 4000::/3; NAT64 addresses are judged by their IPv4."""
    assert is_refused_address(address) is refused


def test_international_host_names_go_out_in_their_ascii_form() -> None:
    """Host and TLS SNI carry the IDNA name; httpx cannot encode a Unicode Host header."""
    url = "https://bücher.example/hook"
    receiver = Receiver()
    sender = WebhookSender(
        webhook_config(urls=(url,)), transport=receiver.transport, resolver=public_resolver
    )
    assert sender.send(url, "evt_1", b"{}", int(NOON)).ok
    request = receiver.requests[0]
    assert request.headers["host"] == "xn--bcher-kva.example"
    assert request.extensions["sni_hostname"] == "xn--bcher-kva.example"


def test_the_next_checked_address_is_tried_when_one_is_unreachable() -> None:
    """A dead first A record does not doom every retry while another address answers."""
    attempted: list[str] = []

    def first_down(request: httpx.Request) -> httpx.Response:
        attempted.append(request.url.host)
        if request.url.host == PUBLIC_IP:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(204)

    sender = WebhookSender(
        webhook_config(),
        transport=httpx.MockTransport(first_down),
        resolver=lambda host, port: [PUBLIC_IP, "93.184.216.35"],
    )
    assert sender.send(URL, "evt_1", b"{}", int(NOON)).ok
    assert attempted == [PUBLIC_IP, "93.184.216.35"]


def test_an_attempt_has_an_overall_deadline() -> None:
    """A receiver that trickles its answer cannot hold the dispatcher past the deadline."""

    def trickle(request: httpx.Request) -> httpx.Response:
        time.sleep(2.0)
        return httpx.Response(204)

    sender = WebhookSender(
        webhook_config(timeout_seconds=0.2),
        transport=httpx.MockTransport(trickle),
        resolver=public_resolver,
    )
    started = time.monotonic()
    result = sender.send(URL, "evt_1", b"{}", int(NOON))
    assert time.monotonic() - started < 1.5
    assert (result.ok, result.retryable) == (False, True)


def test_outstanding_dns_lookups_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lookups that hang past their timeout hold a slot; at capacity no new thread starts."""
    monkeypatch.setattr(
        alert_webhooks, "_DNS_LOOKUP_SLOTS", threading.BoundedSemaphore(8), raising=False
    )
    release = threading.Event()
    calls: list[str] = []

    def hanging(host: str, port: int) -> list[str]:
        calls.append(host)
        release.wait(5.0)
        return [PUBLIC_IP]

    try:
        for _ in range(9):
            with pytest.raises(OSError):
                resolve_with_deadline(hanging, "hooks.example.com", 443, 0.01)
        assert len(calls) == 8
    finally:
        release.set()

    def lookup_succeeds() -> bool:
        try:
            return list(resolve_with_deadline(public_resolver, "a.example", 443, 1.0)) == [
                PUBLIC_IP
            ]
        except OSError:
            return False

    assert wait_for(lookup_succeeds)


def test_each_test_destination_is_signed_when_it_is_sent(tmp_path: Path) -> None:
    """Slow destinations do not push later signatures out of the receivers' tolerance."""
    harness = Harness(tmp_path)
    timestamps: list[int] = []

    def slow(request: httpx.Request) -> httpx.Response:
        timestamps.append(int(request.headers["webhook-timestamp"]))
        harness.clock.now += 400
        return httpx.Response(204)

    config = webhook_config(urls=(URL, "https://other.example.com/hook"))
    service = BudgetAlertService(
        store=harness.store,
        keys=harness.keys,
        ledger=harness.ledger,
        config=config,
        sender=WebhookSender(config, transport=httpx.MockTransport(slow), resolver=public_resolver),
        clock=harness.clock,
    )
    service.send_test()
    assert timestamps == [int(NOON), int(NOON) + 400]


def test_a_worker_only_claims_deliveries_for_its_own_destinations(tmp_path: Path) -> None:
    """During a rolling update an old worker leaves a newly added URL to the new workers."""
    added = "https://new.example.com/hook"
    harness = Harness(tmp_path, config=webhook_config(urls=(URL, added)))
    key = harness.key(alert_thresholds=[50])
    harness.settle(key, 0.6)
    old_config = webhook_config()
    old_worker = WebhookDispatcher(
        harness.store,
        old_config,
        sender=WebhookSender(
            old_config, transport=harness.receiver.transport, resolver=public_resolver
        ),
        clock=harness.clock,
        background=False,
    )
    old_worker.deliver_due()
    statuses = {
        delivery.destination: delivery.status
        for delivery in harness.store.history(key.key_id)[0][0].deliveries
    }
    assert statuses == {
        "https://hooks.example.com": "delivered",
        "https://new.example.com": "pending",
    }


def test_the_gate_reads_only_the_current_window(tmp_path: Path) -> None:
    """Spend already written in the next window never refuses a request in this one."""
    harness = Harness(tmp_path)
    raw_key, key = harness.keys.create(max_budget_usd=1.0, budget_duration="1d")
    harness.spend(key, 0.6)
    harness.ledger.record(
        request_id="next-window",
        tenant="t",
        provider="openai",
        model="gpt-6.2-sol",
        cost_usd=0.6,
        recorded_at=NOON + DAY,
        api_key_id=key.key_id,
    )
    settings = RouterSettings(_env_file=None, auth_mode="virtual_keys", master_key="m" * 32)  # type: ignore[call-arg]
    gate = KeyGate(
        settings=settings,
        store=harness.keys,
        ledger=harness.ledger,
        catalog=default_model_catalog(),
        rate_limiter=KeyRateLimiter(),
        clock=harness.clock,
    )
    access = gate.admit(f"Bearer {raw_key}", metered=True)
    assert access.limits is not None
    assert access.limits.remaining_budget_usd == pytest.approx(0.4)


def test_a_settlement_is_evaluated_through_its_own_ledger_record(tmp_path: Path) -> None:
    """A queued earlier settlement never claims a crossing that a later one caused."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.spend(key, 0.4)
    harness.ledger.record(
        request_id="later",
        tenant="t",
        provider="openai",
        model="gpt-6.2-sol",
        cost_usd=0.2,
        recorded_at=NOON + 10,
        api_key_id=key.key_id,
    )
    stored = harness.keys.get(key.key_id)
    assert harness.service.evaluate(stored, at=NOON, request_id="earlier") == []
    later = harness.service.evaluate(stored, at=NOON + 10, request_id="later")
    assert [json.loads(candidate.payload)["data"]["request_id"] for candidate in later] == ["later"]


def test_queued_evaluations_use_the_budget_in_force_at_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raising the budget after a settlement does not erase the alert that settlement crossed."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.spend(key, 0.6)
    release = threading.Event()
    run = harness.service._run

    def delayed(evaluation: Any) -> None:  # noqa: ANN401
        release.wait(5.0)
        run(evaluation)

    monkeypatch.setattr(harness.service, "_run", delayed)
    harness.service.key_spend_settled(key.key_id, "req-1")
    harness.keys.update(key.key_id, {"max_budget_usd": 2.0})
    release.set()
    assert wait_for(lambda: harness.store.history(key.key_id)[1] == 1)
    assert harness.store.history(key.key_id)[0][0].max_budget_usd == 1.0


def test_keys_whose_levels_are_all_recorded_skip_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A soft-only lifetime key stops summing its whole history once its alert exists."""
    harness = Harness(tmp_path)
    key = harness.key(max_budget_usd=None, budget_duration=None, soft_budget_usd=1.0)
    assert harness.settle(key, 1.5) == ["soft"]

    def no_scan(*args: object, **kwargs: object) -> tuple[float, int]:
        raise AssertionError("the ledger was scanned")

    monkeypatch.setattr(harness.ledger, "key_spend", no_scan)
    assert harness.service.evaluate(harness.keys.get(key.key_id)) == []


class _BrokenThread:
    """Thread double whose start() fails like an exhausted process thread limit."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def start(self) -> None:
        raise RuntimeError("can't start new thread")

    def is_alive(self) -> bool:
        return False


def test_a_failed_evaluator_start_never_changes_a_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate still answers 402, and the router's settlement call still returns."""
    harness = Harness(tmp_path)
    raw_key, key = harness.keys.create(max_budget_usd=1.0, budget_duration="1d")
    harness.spend(key, 1.0)
    monkeypatch.setattr(budget_alerts.threading, "Thread", _BrokenThread)
    settings = RouterSettings(_env_file=None, auth_mode="virtual_keys", master_key="m" * 32)  # type: ignore[call-arg]
    gate = KeyGate(
        settings=settings,
        store=harness.keys,
        ledger=harness.ledger,
        catalog=default_model_catalog(),
        rate_limiter=KeyRateLimiter(),
        clock=harness.clock,
        alerts=harness.service,
    )
    with pytest.raises(GatewayError) as refused:
        gate.admit(f"Bearer {raw_key}", metered=True)
    assert refused.value.status_code == 402
    harness.service.key_spend_settled(key.key_id, "req-1")


def test_reconciliation_recovers_evaluations_that_never_ran(tmp_path: Path) -> None:
    """Spend whose evaluation was dropped or lost in a crash alerts from the durable ledger."""
    harness = Harness(tmp_path)
    key = harness.key(alert_thresholds=[50])
    harness.spend(key, 0.6)
    harness.clock.now += DAY
    assert harness.service.reconcile() == 1
    alerts = harness.store.history(key.key_id)[0]
    assert [(alert.threshold_percent, alert.window_end) for alert in alerts] == [
        (50, NOON + DAY / 2)
    ]
    assert harness.service.reconcile() == 0
