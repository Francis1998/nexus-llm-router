"""Budget alert admin API: a key's alert history and a signed test event.

``GET /v1/keys/{key_id}/alerts`` lists the budget alerts recorded for a key
with each webhook delivery's status; ``POST /v1/alerts/test`` sends one signed
``budget.test`` event to every configured destination. Both are master-key
only and answer with the key API's OpenAI-style errors.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from api.errors import GatewayError
from api.keys import ALERTS_PATH, KEY_PATH
from safety.alert_webhooks import destination_id, destination_label
from safety.budget_alerts import (
    AlertDelivery,
    AlertTestResult,
    BudgetAlert,
    BudgetAlertService,
    BudgetAlertsNotConfiguredError,
    BudgetAlertStore,
)
from safety.virtual_keys import VirtualKeyNotFoundError, VirtualKeyStore

KEY_ALERTS_PATH = KEY_PATH + "/alerts"
ALERTS_TEST_PATH = ALERTS_PATH + "/test"
AlertEventType = Literal[
    "budget.threshold_crossed", "budget.soft_limit_crossed", "budget.exhausted"
]


def _timestamp(value: float | None) -> int | None:
    return None if value is None else int(value)


class AlertDeliveryObject(BaseModel):
    """Delivery state of one alert to one webhook destination (origin only, no path)."""

    destination: str
    destination_id: str
    status: Literal["pending", "delivered", "failed"]
    attempts: int
    next_attempt_at: int | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: int | None
    updated_at: int


class BudgetAlertObject(BaseModel):
    """A recorded budget alert: the webhook body sent plus its delivery state."""

    id: str
    object: Literal["budget_alert"] = "budget_alert"
    type: str
    key_id: str
    threshold_percent: int | None
    spend_usd: float
    max_budget_usd: float | None
    soft_budget_usd: float | None
    window_start: int | None
    window_end: int | None
    created_at: int
    delivery_status: str
    deliveries: list[AlertDeliveryObject]
    payload: dict[str, Any]


class BudgetAlertList(BaseModel):
    """``GET /v1/keys/{key_id}/alerts`` page, newest alert first."""

    object: Literal["list"] = "list"
    data: list[BudgetAlertObject]
    total: int
    limit: int
    offset: int
    has_more: bool


class AlertTestDelivery(BaseModel):
    """Outcome of the test event at one destination."""

    destination: str
    destination_id: str
    delivered: bool
    status_code: int | None
    error: str | None


class AlertTestResponse(BaseModel):
    """``POST /v1/alerts/test`` result."""

    id: str
    object: Literal["budget_alert_test"] = "budget_alert_test"
    type: Literal["budget.test"] = "budget.test"
    payload: dict[str, Any]
    deliveries: list[AlertTestDelivery]


def delivery_object(delivery: AlertDelivery) -> AlertDeliveryObject:
    """Render one delivery (never the full URL, which may carry a token)."""
    return AlertDeliveryObject(
        destination=delivery.destination,
        destination_id=delivery.destination_id,
        status=delivery.status,
        attempts=delivery.attempts,
        next_attempt_at=_timestamp(delivery.next_attempt_at),
        last_status_code=delivery.last_status_code,
        last_error=delivery.last_error,
        delivered_at=_timestamp(delivery.delivered_at),
        updated_at=int(delivery.updated_at),
    )


def alert_object(alert: BudgetAlert) -> BudgetAlertObject:
    """Render one recorded alert with its deliveries.

    Args:
        alert: Stored alert.

    Returns:
        The ``budget_alert`` object.
    """
    return BudgetAlertObject(
        id=alert.event_id,
        type=alert.event_type,
        key_id=alert.key_id,
        threshold_percent=alert.threshold_percent,
        spend_usd=alert.spend_usd,
        max_budget_usd=alert.max_budget_usd,
        soft_budget_usd=alert.soft_budget_usd,
        window_start=_timestamp(alert.window_start),
        window_end=_timestamp(alert.window_end),
        created_at=int(alert.created_at),
        delivery_status=alert.delivery_status,
        deliveries=[delivery_object(delivery) for delivery in alert.deliveries],
        payload=dict(alert.payload),
    )


def render_test_result(result: AlertTestResult) -> AlertTestResponse:
    """Render the outcome of a test event (destinations as origins only)."""
    return AlertTestResponse(
        id=result.event_id,
        payload=dict(result.payload),
        deliveries=[
            AlertTestDelivery(
                destination=destination_label(url),
                destination_id=destination_id(url),
                delivered=outcome.ok,
                status_code=outcome.status_code,
                error=outcome.error,
            )
            for url, outcome in result.results
        ],
    )


class AlertAdmin:
    """Master-key-only budget alert operations (the caller is already authorized)."""

    def __init__(
        self,
        *,
        keys: VirtualKeyStore,
        store: BudgetAlertStore,
        service: BudgetAlertService | None,
    ) -> None:
        """Initialize the admin service.

        Args:
            keys: Virtual key store (unknown key ids are a 404).
            store: Alert store; history stays readable while alerts are off.
            service: Budget alert service, or ``None`` when alerts are off.
        """
        self._keys = keys
        self._store = store
        self._service = service

    def history(
        self,
        key_id: str,
        *,
        limit: int,
        offset: int,
        event_type: str | None = None,
    ) -> BudgetAlertList:
        """Return one page of a key's alerts, newest first.

        Args:
            key_id: Virtual key id (revoked keys included).
            limit: Page size (1-100).
            offset: Alerts to skip.
            event_type: Only alerts of this type.

        Returns:
            The page with ``total`` and ``has_more``.

        Raises:
            GatewayError: 404 for an unknown key id.
        """
        try:
            self._keys.get(key_id)
        except VirtualKeyNotFoundError as error:
            raise GatewayError(404, str(error), code="key_not_found", param="key_id") from error
        alerts, total = self._store.history(
            key_id, limit=limit, offset=offset, event_type=event_type
        )
        return BudgetAlertList(
            data=[alert_object(alert) for alert in alerts],
            total=total,
            limit=limit,
            offset=offset,
            has_more=offset + len(alerts) < total,
        )

    def send_test(self) -> AlertTestResponse:
        """Send a signed ``budget.test`` event to every destination once.

        Returns:
            Each destination's outcome.

        Raises:
            GatewayError: 400 ``budget_alerts_not_configured`` when alerts are
                off or no destination is configured.
        """
        if self._service is None:
            raise _not_configured(
                "Budget alerts are off: set NEXUS_BUDGET_ALERTS_ENABLED=true, "
                "NEXUS_BUDGET_ALERT_WEBHOOK_URLS, and NEXUS_BUDGET_ALERT_WEBHOOK_SECRET."
            )
        try:
            return render_test_result(self._service.send_test())
        except BudgetAlertsNotConfiguredError as error:
            raise _not_configured(str(error)) from error


def _not_configured(message: str) -> GatewayError:
    return GatewayError(400, message, code="budget_alerts_not_configured")
