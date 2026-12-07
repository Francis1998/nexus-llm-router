"""Budget alerts for virtual keys: soft budgets, threshold alerts, and signed webhooks.

When a request's real cost settles against a virtual key's budget window,
:class:`BudgetAlertService` checks the key's window spend against its alert
thresholds (percentages of ``max_budget_usd``) and its alert-only
``soft_budget_usd``; the first request the key's hard budget refuses in a
window raises ``budget.exhausted``. Each alert is recorded exactly once per
key, budget window, and level in SQLite (a ``UNIQUE`` dedupe key, so restarts,
retries, and concurrent settlements in several processes never duplicate it),
audit-logged, and queued in an outbox that :class:`WebhookDispatcher` delivers
in the background as a Standard Webhooks signed ``POST`` with exponential
backoff. Nothing here can fail or delay a user's request beyond the alert
evaluation itself, whose errors are only logged.
"""

from __future__ import annotations

import json
import math
import queue
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from observability.logging import get_logger
from observability.metrics import budget_alert_deliveries_total, budget_alerts_total
from safety.alert_webhooks import (
    DeliveryResult,
    WebhookConfig,
    WebhookSender,
    destination_id,
    destination_label,
)
from safety.spend_ledger import SpendLedger
from safety.virtual_keys import (
    DEFAULT_ALERT_THRESHOLDS,
    VIRTUAL_KEY_ID_PREFIX,
    VirtualKey,
    VirtualKeyNotFoundError,
    VirtualKeyStore,
    budget_window,
)

THRESHOLD_CROSSED = "budget.threshold_crossed"
SOFT_LIMIT_CROSSED = "budget.soft_limit_crossed"
EXHAUSTED = "budget.exhausted"
TEST_EVENT = "budget.test"
EVENT_TYPES = (THRESHOLD_CROSSED, SOFT_LIMIT_CROSSED, EXHAUSTED)
# A level counts as crossed at (not only above) its amount, up to float rounding.
_REACHED_TOLERANCE = 1e-9
# Dedupe keys this process has already seen; cleared when it grows past the cap.
_KNOWN_DEDUPE_KEYS_CAP = 10_000
# Evaluations waiting for the worker; beyond this they are dropped (and logged): the
# next settlement of the key evaluates its whole window spend again.
_MAX_QUEUED_EVALUATIONS = 10_000
# A pending delivery to a URL this worker does not have is left to the workers that
# do (a rolling configuration change) for this long, then failed as removed.
ORPHAN_GRACE_SECONDS = 3_600.0
# Reconciliation re-evaluates keys from the durable ledger, so an evaluation that was
# dropped (full queue) or lost (crash) is recovered: every interval it looks at keys
# with spend since the previous pass (two days back after a start), skipping spend
# younger than the delay, which its own queued evaluation handles.
RECONCILE_INTERVAL_SECONDS = 60.0
RECONCILE_DELAY_SECONDS = 30.0
RECONCILE_STARTUP_LOOKBACK_SECONDS = 2 * 86_400.0

ExhaustedReason = Literal["budget_reached", "insufficient_budget"]
DeliveryStatus = Literal["pending", "delivered", "failed"]


@dataclass(frozen=True, slots=True)
class AlertLevel:
    """One spend level a key's window spend has reached.

    Attributes:
        event_type: ``budget.threshold_crossed`` or ``budget.soft_limit_crossed``.
        threshold_percent: The percentage for threshold alerts, else ``None``.
        amount_usd: The USD spend the level stands for.
    """

    event_type: str
    threshold_percent: int | None
    amount_usd: float


def _reached(spend_usd: float, amount_usd: float) -> bool:
    return spend_usd >= amount_usd * (1.0 - _REACHED_TOLERANCE)


def crossed_levels(
    spend_usd: float,
    *,
    max_budget_usd: float,
    soft_budget_usd: float | None,
    thresholds: Sequence[int],
) -> list[AlertLevel]:
    """Return every alert level that ``spend_usd`` has reached, lowest amount first.

    Thresholds are percentages of a finite, positive ``max_budget_usd`` (a key
    without a hard budget has no threshold levels); the soft budget is a level
    on its own. One request can reach several levels at once.

    Args:
        spend_usd: The key's spend in its current budget window.
        max_budget_usd: Hard budget (``math.inf`` when the key has none).
        soft_budget_usd: Alert-only budget, if any.
        thresholds: Percentages of the hard budget.

    Returns:
        The reached levels, ordered by amount.
    """
    levels: list[AlertLevel] = []
    if math.isfinite(max_budget_usd) and max_budget_usd > 0:
        for percent in sorted(set(thresholds)):
            amount = max_budget_usd * percent / 100.0
            if _reached(spend_usd, amount):
                levels.append(AlertLevel(THRESHOLD_CROSSED, percent, amount))
    if soft_budget_usd is not None and _reached(spend_usd, soft_budget_usd):
        levels.append(AlertLevel(SOFT_LIMIT_CROSSED, None, soft_budget_usd))
    return sorted(levels, key=lambda level: (level.amount_usd, level.threshold_percent is None))


def next_threshold(
    spend_usd: float, *, max_budget_usd: float, thresholds: Sequence[int]
) -> tuple[int, float] | None:
    """Return the lowest threshold that ``spend_usd`` has not reached yet.

    Args:
        spend_usd: The key's spend in its current budget window.
        max_budget_usd: Hard budget (``math.inf`` when the key has none).
        thresholds: Percentages of the hard budget.

    Returns:
        ``(percent, amount_usd)``, or ``None`` when every threshold is reached
        or the key has no finite, positive hard budget.
    """
    if not math.isfinite(max_budget_usd) or max_budget_usd <= 0:
        return None
    for percent in sorted(set(thresholds)):
        amount = max_budget_usd * percent / 100.0
        if not _reached(spend_usd, amount):
            return percent, amount
    return None


def iso_timestamp(value: float) -> str:
    """Return a Unix timestamp as an ISO 8601 UTC string with a ``Z`` suffix."""
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")


def new_event_id() -> str:
    """Return a fresh event id (also the ``webhook-id``; never contains ``.``)."""
    return "evt_" + secrets.token_hex(12)


@dataclass(frozen=True, slots=True)
class AlertCandidate:
    """An alert to record unless an identical one exists (same ``dedupe_key``)."""

    event_id: str
    dedupe_key: str
    key_id: str
    event_type: str
    threshold_percent: int | None
    window_start: float | None
    window_end: float | None
    spend_usd: float
    max_budget_usd: float | None
    soft_budget_usd: float | None
    created_at: float
    payload: bytes


@dataclass(frozen=True, slots=True)
class AlertDelivery:
    """Delivery state of one alert to one destination."""

    destination: str
    destination_id: str
    status: DeliveryStatus
    attempts: int
    next_attempt_at: float | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: float | None
    updated_at: float


@dataclass(frozen=True, slots=True)
class BudgetAlert:
    """A recorded budget alert and the delivery state of each of its destinations."""

    event_id: str
    key_id: str
    event_type: str
    threshold_percent: int | None
    window_start: float | None
    window_end: float | None
    spend_usd: float
    max_budget_usd: float | None
    soft_budget_usd: float | None
    created_at: float
    payload: Mapping[str, object]
    deliveries: tuple[AlertDelivery, ...] = ()

    @property
    def delivery_status(self) -> str:
        """Return ``failed``, ``pending``, ``delivered``, or ``not_sent`` (no destination)."""
        statuses = {delivery.status for delivery in self.deliveries}
        if not statuses:
            return "not_sent"
        for status in ("failed", "pending"):
            if status in statuses:
                return status
        return "delivered"


@dataclass(frozen=True, slots=True)
class ClaimedDelivery:
    """An outbox row leased to one dispatcher for one attempt.

    ``lease_token`` proves the lease: an attempt whose lease expired and was
    taken over cannot record its outcome.
    """

    delivery_id: int
    event_id: str
    url: str
    attempts: int
    payload: bytes
    lease_token: str


_CREATE_EVENTS = """
CREATE TABLE IF NOT EXISTS budget_alert_events (
    event_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    key_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    threshold_percent INTEGER,
    window_start REAL,
    window_end REAL,
    spend_usd REAL NOT NULL,
    max_budget_usd REAL,
    soft_budget_usd REAL,
    created_at REAL NOT NULL,
    payload TEXT NOT NULL
)
"""
_CREATE_DELIVERIES = """
CREATE TABLE IF NOT EXISTS budget_alert_deliveries (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES budget_alert_events(event_id),
    url TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    lease_until REAL,
    lease_token TEXT,
    last_status_code INTEGER,
    last_error TEXT,
    delivered_at REAL,
    updated_at REAL NOT NULL,
    UNIQUE (event_id, url)
)
"""


class BudgetAlertStore:
    """SQLite record of budget alerts plus the webhook outbox.

    It normally shares the virtual-key store's database file
    (``NEXUS_VIRTUAL_KEYS_PATH``). ``dedupe_key`` is ``UNIQUE``: recording an
    alert and queueing its deliveries is one immediate transaction, so each
    alert exists once however many processes settle spend concurrently.
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        """Initialize the store and ensure its tables exist.

        Args:
            db_path: SQLite path (usually the virtual-key store's), or ``":memory:"``.
        """
        self._memory = str(db_path) == ":memory:"
        self._db_path: Path | str = ":memory:" if self._memory else Path(db_path)
        if not self._memory:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._connection = self._open() if self._memory else None
        with self._session(write=True) as connection:
            connection.execute(_CREATE_EVENTS)
            connection.execute(_CREATE_DELIVERIES)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_budget_alert_events_key "
                "ON budget_alert_events(key_id, created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_budget_alert_deliveries_due "
                "ON budget_alert_deliveries(status, next_attempt_at)"
            )

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._db_path, check_same_thread=False, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _session(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a connection; ``write`` wraps the block in one immediate transaction."""
        with self._lock:
            connection = self._connection or self._open()
            try:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                except BaseException:
                    if write:
                        connection.execute("ROLLBACK")
                    raise
                if write:
                    connection.execute("COMMIT")
            finally:
                if self._connection is None:
                    connection.close()

    def existing_dedupe_keys(self, dedupe_keys: Sequence[str]) -> set[str]:
        """Return which of ``dedupe_keys`` are already recorded.

        Args:
            dedupe_keys: Candidate dedupe keys.

        Returns:
            The recorded subset.
        """
        if not dedupe_keys:
            return set()
        marks = ", ".join("?" for _ in dedupe_keys)
        query = f"SELECT dedupe_key FROM budget_alert_events WHERE dedupe_key IN ({marks})"  # noqa: S608  # nosec B608
        with self._session() as connection:
            rows = connection.execute(query, list(dedupe_keys)).fetchall()
        return {str(row["dedupe_key"]) for row in rows}

    def record(
        self, candidates: Sequence[AlertCandidate], urls: Sequence[str]
    ) -> list[AlertCandidate]:
        """Record new alerts and queue one delivery per URL, exactly once.

        Args:
            candidates: Alerts to record; those whose ``dedupe_key`` exists are skipped.
            urls: Destinations to queue each newly recorded alert for.

        Returns:
            The candidates recorded by this call (in the given order).
        """
        recorded: list[AlertCandidate] = []
        with self._session(write=True) as connection:
            for candidate in candidates:
                cursor = connection.execute(
                    """
                    INSERT INTO budget_alert_events (
                        event_id, dedupe_key, key_id, event_type, threshold_percent,
                        window_start, window_end, spend_usd, max_budget_usd,
                        soft_budget_usd, created_at, payload
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedupe_key) DO NOTHING
                    """,
                    (
                        candidate.event_id,
                        candidate.dedupe_key,
                        candidate.key_id,
                        candidate.event_type,
                        candidate.threshold_percent,
                        candidate.window_start,
                        candidate.window_end,
                        candidate.spend_usd,
                        candidate.max_budget_usd,
                        candidate.soft_budget_usd,
                        candidate.created_at,
                        candidate.payload.decode("utf-8"),
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                recorded.append(candidate)
                connection.executemany(
                    """
                    INSERT INTO budget_alert_deliveries (
                        event_id, url, status, attempts, next_attempt_at, updated_at
                    ) VALUES (?, ?, 'pending', 0, ?, ?)
                    """,
                    [
                        (candidate.event_id, url, candidate.created_at, candidate.created_at)
                        for url in urls
                    ],
                )
        return recorded

    def history(
        self,
        key_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        event_type: str | None = None,
    ) -> tuple[list[BudgetAlert], int]:
        """Return one page of a key's alerts, newest first, and the matching total.

        Args:
            key_id: Virtual key id.
            limit: Page size (at least 1).
            offset: Alerts to skip.
            event_type: Only alerts of this type.

        Returns:
            ``(alerts, total)``; each alert carries its deliveries.
        """
        where = "WHERE key_id = ?" + (" AND event_type = ?" if event_type else "")
        params: list[object] = [key_id, event_type] if event_type else [key_id]
        with self._session() as connection:
            total = int(
                connection.execute(
                    "SELECT COUNT(*) FROM budget_alert_events " + where,  # noqa: S608  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = connection.execute(
                "SELECT * FROM budget_alert_events "  # noqa: S608  # nosec B608
                + where
                + " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                [*params, max(1, limit), max(0, offset)],
            ).fetchall()
            deliveries: dict[str, list[AlertDelivery]] = {}
            if rows:
                ids = [str(row["event_id"]) for row in rows]
                marks = ", ".join("?" for _ in ids)
                for delivery in connection.execute(
                    "SELECT * FROM budget_alert_deliveries "  # noqa: S608  # nosec B608
                    f"WHERE event_id IN ({marks}) ORDER BY delivery_id",
                    ids,
                ).fetchall():
                    deliveries.setdefault(str(delivery["event_id"]), []).append(
                        _row_to_delivery(delivery)
                    )
        alerts = [
            _row_to_alert(row, tuple(deliveries.get(str(row["event_id"]), ()))) for row in rows
        ]
        return alerts, total

    def claim_due(
        self,
        now: float,
        *,
        limit: int,
        lease_seconds: float,
        urls: Sequence[str] | None = None,
    ) -> list[ClaimedDelivery]:
        """Lease pending deliveries that are due, so no other dispatcher sends them.

        Each lease gets a fresh token; :meth:`record_attempt` only accepts the
        outcome of the attempt that holds the current one.

        Args:
            now: Unix timestamp.
            limit: Most deliveries to lease.
            lease_seconds: How long the lease lasts (longer than one attempt).
            urls: Only deliveries to these destinations (the caller's own);
                ``None`` claims any destination.

        Returns:
            The leased deliveries, oldest due first.
        """
        if urls is not None and not urls:
            return []
        owned, owned_params = _url_filter("d.url", urls)
        with self._session(write=True) as connection:
            rows = connection.execute(
                "SELECT d.delivery_id, d.event_id, d.url, d.attempts, e.payload "  # noqa: S608  # nosec B608
                "FROM budget_alert_deliveries AS d "
                "JOIN budget_alert_events AS e ON e.event_id = d.event_id "
                "WHERE d.status = 'pending' AND d.next_attempt_at <= ? "
                "AND (d.lease_until IS NULL OR d.lease_until <= ?)"
                + owned
                + " ORDER BY d.next_attempt_at, d.delivery_id LIMIT ?",
                (now, now, *owned_params, max(1, limit)),
            ).fetchall()
            claims = [
                ClaimedDelivery(
                    delivery_id=int(row["delivery_id"]),
                    event_id=str(row["event_id"]),
                    url=str(row["url"]),
                    attempts=int(row["attempts"]),
                    payload=str(row["payload"]).encode("utf-8"),
                    lease_token=secrets.token_hex(8),
                )
                for row in rows
            ]
            connection.executemany(
                "UPDATE budget_alert_deliveries SET lease_until = ?, lease_token = ? "
                "WHERE delivery_id = ?",
                [(now + lease_seconds, claim.lease_token, claim.delivery_id) for claim in claims],
            )
        return claims

    def record_attempt(
        self,
        claim: ClaimedDelivery,
        result: DeliveryResult,
        now: float,
        config: WebhookConfig,
    ) -> DeliveryStatus | None:
        """Store an attempt's outcome and schedule a retry or settle the delivery.

        Args:
            claim: The lease the attempt was made under.
            result: The attempt's outcome.
            now: Unix timestamp after the attempt.
            config: Retry policy.

        Returns:
            The delivery's new status: ``delivered``, ``pending`` (a retry is
            scheduled with exponential backoff), or ``failed`` (final); ``None``
            when the lease was taken over meanwhile, so the outcome is ignored.
        """
        with self._session(write=True) as connection:
            row = connection.execute(
                "SELECT attempts FROM budget_alert_deliveries "
                "WHERE delivery_id = ? AND lease_token = ? AND status = 'pending'",
                (claim.delivery_id, claim.lease_token),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            status: DeliveryStatus
            if result.ok:
                status, next_attempt = "delivered", None
            elif not result.retryable or attempts >= config.max_attempts:
                status, next_attempt = "failed", None
            else:
                status, next_attempt = "pending", now + config.retry_delay(attempts)
            connection.execute(
                """
                UPDATE budget_alert_deliveries
                SET status = ?, attempts = ?, next_attempt_at = ?, lease_until = NULL,
                    lease_token = NULL, last_status_code = ?, last_error = ?, updated_at = ?,
                    delivered_at = CASE WHEN ? THEN ? ELSE delivered_at END
                WHERE delivery_id = ? AND lease_token = ?
                """,
                (
                    status,
                    attempts,
                    next_attempt,
                    result.status_code,
                    None if result.ok else result.error,
                    now,
                    int(result.ok),
                    now,
                    claim.delivery_id,
                    claim.lease_token,
                ),
            )
        return status

    def next_due(self, urls: Sequence[str] | None = None) -> float | None:
        """Return when the earliest pending delivery is due, or ``None``.

        Args:
            urls: Only deliveries to these destinations; ``None`` means all.
        """
        if urls is not None and not urls:
            return None
        owned, owned_params = _url_filter("url", urls)
        with self._session() as connection:
            # A delivery leased by another dispatcher is not due before its lease ends.
            row = connection.execute(
                "SELECT MIN(MAX(next_attempt_at, COALESCE(lease_until, next_attempt_at))) "  # noqa: S608  # nosec B608
                "FROM budget_alert_deliveries WHERE status = 'pending'" + owned,
                owned_params,
            ).fetchone()
        return None if row is None or row[0] is None else float(row[0])

    def fail_orphans(self, now: float, urls: Sequence[str], *, grace_seconds: float) -> list[str]:
        """Fail pending deliveries to destinations outside ``urls`` idle for ``grace_seconds``.

        During a rolling configuration change another worker may own such a
        destination, so it gets the grace period to deliver first.

        Args:
            now: Unix timestamp.
            urls: The caller's destinations.
            grace_seconds: How long a delivery must have been idle.

        Returns:
            The ids of the events whose delivery was failed.
        """
        foreign, foreign_params = _url_filter("url", urls, negate=True)
        cutoff = now - grace_seconds
        with self._session(write=True) as connection:
            rows = connection.execute(
                "SELECT delivery_id, event_id FROM budget_alert_deliveries "  # noqa: S608  # nosec B608
                "WHERE status = 'pending' AND updated_at <= ? "
                "AND (lease_until IS NULL OR lease_until <= ?)" + foreign,
                (cutoff, now, *foreign_params),
            ).fetchall()
            connection.executemany(
                "UPDATE budget_alert_deliveries SET status = 'failed', next_attempt_at = NULL, "
                "lease_until = NULL, lease_token = NULL, last_error = ?, updated_at = ? "
                "WHERE delivery_id = ? AND status = 'pending'",
                [(_ORPHAN_ERROR, now, int(row["delivery_id"])) for row in rows],
            )
        return [str(row["event_id"]) for row in rows]


_ORPHAN_ERROR = "destination is no longer in NEXUS_BUDGET_ALERT_WEBHOOK_URLS"


def _url_filter(
    column: str, urls: Sequence[str] | None, *, negate: bool = False
) -> tuple[str, tuple[str, ...]]:
    """Return an ``AND column [NOT] IN (...)`` clause (only a fixed column name is formatted)."""
    if urls is None:
        return "", ()
    if not urls:
        return (" AND 1 = 1", ()) if negate else (" AND 1 = 0", ())
    marks = ", ".join("?" for _ in urls)
    return f" AND {column} {'NOT IN' if negate else 'IN'} ({marks})", tuple(urls)


def _row_to_delivery(row: sqlite3.Row) -> AlertDelivery:
    url = str(row["url"])
    return AlertDelivery(
        destination=destination_label(url),
        destination_id=destination_id(url),
        status=_delivery_status(str(row["status"])),
        attempts=int(row["attempts"]),
        next_attempt_at=_optional_float(row["next_attempt_at"]),
        last_status_code=None if row["last_status_code"] is None else int(row["last_status_code"]),
        last_error=None if row["last_error"] is None else str(row["last_error"]),
        delivered_at=_optional_float(row["delivered_at"]),
        updated_at=float(row["updated_at"]),
    )


def _delivery_status(value: str) -> DeliveryStatus:
    if value == "delivered":
        return "delivered"
    if value == "failed":
        return "failed"
    return "pending"


def _optional_float(value: float | None) -> float | None:
    return None if value is None else float(value)


def _row_to_alert(row: sqlite3.Row, deliveries: tuple[AlertDelivery, ...]) -> BudgetAlert:
    payload = json.loads(str(row["payload"]))
    return BudgetAlert(
        event_id=str(row["event_id"]),
        key_id=str(row["key_id"]),
        event_type=str(row["event_type"]),
        threshold_percent=(
            None if row["threshold_percent"] is None else int(row["threshold_percent"])
        ),
        window_start=_optional_float(row["window_start"]),
        window_end=_optional_float(row["window_end"]),
        spend_usd=float(row["spend_usd"]),
        max_budget_usd=_optional_float(row["max_budget_usd"]),
        soft_budget_usd=_optional_float(row["soft_budget_usd"]),
        created_at=float(row["created_at"]),
        payload=payload if isinstance(payload, dict) else {},
        deliveries=deliveries,
    )


def dedupe_key(
    key: VirtualKey,
    window: tuple[float, float] | None,
    event_type: str,
    level_id: str,
) -> str:
    """Return an alert's identity: key, window (both bounds), type, level, budget revision.

    Args:
        key: Virtual key.
        window: Budget window, or ``None`` for a lifetime budget.
        event_type: Alert type.
        level_id: Threshold percentage, ``soft``, or ``exhausted:<reason>``.

    Returns:
        The ``UNIQUE`` dedupe key of the alert.
    """
    revision = key.soft_budget_revision if level_id == "soft" else key.budget_revision
    # Both bounds: 1h and 1d windows can start at the same instant.
    window_id = "lifetime" if window is None else f"{window[0]!r}-{window[1]!r}"
    # The budget's revision is part of the identity: every change re-arms its alerts.
    return f"{key.key_id}|{window_id}|{event_type}|{level_id}|r{revision}"


def encode_payload(payload: Mapping[str, object]) -> bytes:
    """Serialize a webhook body: compact JSON, the exact bytes that are signed and sent."""
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")


class WebhookDispatcher:
    """Deliver queued alerts from the outbox, in a background thread in production.

    Each delivery is leased right before its attempt (one at a time, so a
    slow attempt never lets the lease of a later one expire), and only the
    current lease holder can record the outcome, so several gateway
    processes sharing the store never send the same attempt twice or undo
    each other's results. A failed attempt is
    retried after ``retry_base_seconds * 2 ** (attempts - 1)`` (capped at
    ``retry_max_seconds``) until ``max_attempts``, then the delivery is
    ``failed``. A dispatcher only claims deliveries to its own destinations;
    one to a URL it does not have is left to the workers that do (a rolling
    configuration change) and failed without a request once it has been idle
    for ``ORPHAN_GRACE_SECONDS``. The receiver de-duplicates by ``webhook-id``
    if a lease expires mid-attempt (at-least-once delivery).
    """

    def __init__(
        self,
        store: BudgetAlertStore,
        config: WebhookConfig,
        *,
        sender: WebhookSender | None = None,
        clock: Callable[[], float] = time.time,
        batch_size: int = 20,
        idle_seconds: float = 30.0,
        background: bool = True,
    ) -> None:
        """Initialize the dispatcher.

        Args:
            store: Alert store holding the outbox.
            config: Destinations, signing key, timeout, and retry policy.
            sender: Webhook sender (tests inject one over a mock transport).
            clock: Unix-time source.
            batch_size: Deliveries leased per pass.
            idle_seconds: Longest sleep between passes (picks up other processes' rows).
            background: Start a daemon thread on :meth:`notify`; ``False`` leaves
                delivery to explicit :meth:`deliver_due` calls (tests).
        """
        self._store = store
        self._config = config
        self._sender = sender or WebhookSender(config)
        self._clock = clock
        self._batch_size = batch_size
        self._idle_seconds = idle_seconds
        self._background = background
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._logger = get_logger(__name__)

    def deliver_due(self) -> int:
        """Send every delivery that is due now (one attempt each).

        Returns:
            The number of deliveries attempted.
        """
        # An attempt spends at most the timeout on DNS, then on connecting and on the
        # response; the lease outlasts all three.
        lease = self._config.timeout_seconds * 3 + 30.0
        urls = self._config.urls
        for event_id in self._store.fail_orphans(
            self._clock(), urls, grace_seconds=ORPHAN_GRACE_SECONDS
        ):
            budget_alert_deliveries_total.labels("failed").inc()
            self._logger.warning(
                "budget_alert_delivery", event_id=event_id, status="failed", error=_ORPHAN_ERROR
            )
        attempted = 0
        while attempted < self._batch_size:
            claimed = self._store.claim_due(self._clock(), limit=1, lease_seconds=lease, urls=urls)
            if not claimed:
                break
            delivery = claimed[0]
            attempted += 1
            result = self._attempt(delivery)
            status = self._store.record_attempt(delivery, result, self._clock(), self._config)
            if status is None:
                self._logger.warning(
                    "budget_alert_delivery_lease_lost",
                    event_id=delivery.event_id,
                    destination=destination_label(delivery.url),
                )
                continue
            outcome = "retry_scheduled" if status == "pending" else status
            budget_alert_deliveries_total.labels(outcome).inc()
            log = self._logger.info if status == "delivered" else self._logger.warning
            log(
                "budget_alert_delivery",
                event_id=delivery.event_id,
                destination=destination_label(delivery.url),
                attempt=delivery.attempts + 1,
                status=status,
                status_code=result.status_code,
                error=result.error,
            )
        return attempted

    def _attempt(self, delivery: ClaimedDelivery) -> DeliveryResult:
        """Send one leased delivery; an unexpected error is a retryable failure."""
        if delivery.url not in self._config.urls:
            return DeliveryResult(False, error=_ORPHAN_ERROR, retryable=False)
        try:
            return self._sender.send(
                delivery.url, delivery.event_id, delivery.payload, int(self._clock())
            )
        except Exception as error:  # one broken attempt never blocks the outbox
            return DeliveryResult(False, error=f"unexpected error: {type(error).__name__}")

    def notify(self) -> None:
        """Wake the background thread (starting it on first use) to deliver new alerts."""
        if not self._background or not self._config.urls:
            return
        self.start()
        self._wake.set()

    def start(self) -> None:
        """Start the background delivery thread if it is not running.

        It also starts without destinations, so deliveries an earlier process
        queued for URLs that were removed since are settled as ``failed``.
        """
        if not self._background:
            return
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(
                target=self._run, name="nexus-budget-alerts", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the background thread; queued deliveries stay in the outbox.

        Args:
            timeout: Seconds to wait for an attempt in flight.
        """
        with self._thread_lock:
            thread, self._thread = self._thread, None
        self._stopping.set()
        self._wake.set()
        if thread is not None:
            thread.join(timeout)

    def _run(self) -> None:
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                processed = self.deliver_due()
                delay = 0.0 if processed >= self._batch_size else self._idle_delay()
            except Exception as error:  # the thread must survive a broken store
                self._logger.warning("budget_alert_dispatch_failed", error=str(error))
                delay = min(self._idle_seconds, max(self._config.retry_base_seconds, 1.0))
            if delay > 0:
                self._wake.wait(delay)

    def _idle_delay(self) -> float:
        due = self._store.next_due(self._config.urls)
        if due is None:
            return self._idle_seconds
        return min(self._idle_seconds, max(due - self._clock(), 0.1))


@dataclass(frozen=True, slots=True)
class AlertTestResult:
    """Result of ``POST /v1/alerts/test``: one signed attempt per destination."""

    event_id: str
    payload: Mapping[str, object]
    results: tuple[tuple[str, DeliveryResult], ...]


class BudgetAlertsNotConfiguredError(RuntimeError):
    """Raised when a test event is requested but no webhook URL is configured."""


@dataclass(frozen=True, slots=True)
class _Evaluation:
    """One queued evaluation: a settlement or a refusal at ``at``."""

    api_key_id: str
    request_id: str | None
    at: float
    refused: ExhaustedReason | None = None
    key: VirtualKey | None = None
    spend_usd: float | None = None


class BudgetAlertService:
    """Evaluate, record, audit, and queue budget alerts for virtual keys.

    The router calls :meth:`key_spend_settled` after a virtual key's spend is
    written to the ledger and :meth:`key_budget_refused` when the key's
    remaining budget refused every candidate (HTTP 402); the key gate calls
    :meth:`key_budget_reached` when the window spend already reached the hard
    budget. These calls only queue an evaluation stamped with the moment it
    happened: a worker thread evaluates it in that moment's budget window, so
    no SQLite lock or audit write ever runs on a request's path. Evaluation
    errors are logged, never raised.
    """

    def __init__(
        self,
        *,
        store: BudgetAlertStore,
        keys: VirtualKeyStore,
        ledger: SpendLedger,
        config: WebhookConfig,
        default_thresholds: Sequence[int] = DEFAULT_ALERT_THRESHOLDS,
        dispatcher: WebhookDispatcher | None = None,
        sender: WebhookSender | None = None,
        audit: Callable[[Mapping[str, object]], None] | None = None,
        clock: Callable[[], float] = time.time,
        background: bool = True,
    ) -> None:
        """Initialize the service.

        Args:
            store: Alert store (usually in the virtual-key database).
            keys: Virtual key store.
            ledger: Spend ledger the router settles spend in.
            config: Webhook destinations and delivery policy.
            default_thresholds: Thresholds of keys without their own.
            dispatcher: Background deliverer woken after new alerts.
            sender: Sender for test events (defaults to one over ``config``).
            audit: Appends one audit record per recorded alert.
            clock: Unix-time source.
            background: Evaluate queued settlements in a worker thread;
                ``False`` evaluates them in the calling thread (tests).
        """
        self._store = store
        self._keys = keys
        self._ledger = ledger
        self._config = config
        self._default_thresholds = tuple(sorted(set(default_thresholds)))
        self._dispatcher = dispatcher
        self._sender = sender or WebhookSender(config)
        self._audit = audit
        self._clock = clock
        self._known: set[str] = set()
        self._known_lock = threading.Lock()
        self._background = background
        self._evaluations: queue.Queue[_Evaluation | None] = queue.Queue(
            maxsize=_MAX_QUEUED_EVALUATIONS
        )
        self._worker: threading.Thread | None = None
        self._worker_lock = threading.Lock()
        self._reconciled_until: float | None = None
        self._logger = get_logger(__name__)

    @property
    def store(self) -> BudgetAlertStore:
        """Return the alert store."""
        return self._store

    @property
    def config(self) -> WebhookConfig:
        """Return the webhook configuration."""
        return self._config

    @property
    def dispatcher(self) -> WebhookDispatcher | None:
        """Return the background dispatcher, if any."""
        return self._dispatcher

    def thresholds_for(self, key: VirtualKey) -> tuple[int, ...]:
        """Return a key's effective thresholds: its own, else the gateway default."""
        return (
            key.alert_thresholds if key.alert_thresholds is not None else self._default_thresholds
        )

    def key_spend_settled(
        self, api_key_id: str, request_id: str, settled_at: float | None = None
    ) -> None:
        """Queue an evaluation of a key whose request's real cost was just written.

        The key is read now (one primary-key lookup), so the budget in force at
        settlement applies even if it changes before the worker runs.

        Args:
            api_key_id: Virtual key id of the request.
            request_id: Request whose spend settled.
            settled_at: The ledger record's timestamp (default: now).
        """
        at = self._clock() if settled_at is None else settled_at
        key = self._snapshot(api_key_id)
        if key is not None:
            self._submit(_Evaluation(api_key_id, request_id, at, key=key))

    def key_budget_refused(
        self, api_key_id: str, request_id: str, refused_at: float | None = None
    ) -> None:
        """Queue ``budget.exhausted`` for a request no allowed model's estimate fit.

        Args:
            api_key_id: Virtual key id of the request.
            request_id: The refused request.
            refused_at: When the router refused it (default: now).
        """
        at = self._clock() if refused_at is None else refused_at
        key = self._snapshot(api_key_id)
        if key is not None:
            self._submit(
                _Evaluation(api_key_id, request_id, at, refused="insufficient_budget", key=key)
            )

    def _snapshot(self, api_key_id: str) -> VirtualKey | None:
        """Return the key's current record, or ``None`` (logged) when it cannot be read."""
        try:
            return self._keys.get(api_key_id)
        except VirtualKeyNotFoundError:
            return None
        except Exception as error:  # alerting never fails a request
            self._logger.warning(
                "budget_alert_evaluation_failed", api_key_id=api_key_id, error=str(error)
            )
            return None

    def key_budget_reached(self, key: VirtualKey, *, spend_usd: float, at: float) -> None:
        """Queue ``budget.exhausted`` for a request refused because spend reached the budget.

        Args:
            key: The refused key.
            spend_usd: Its window spend when it was refused.
            at: When it was refused (its budget window is the one at ``at``).
        """
        self._submit(
            _Evaluation(
                key.key_id, None, at, refused="budget_reached", key=key, spend_usd=spend_usd
            )
        )

    def _submit(self, evaluation: _Evaluation) -> None:
        """Queue an evaluation; failures are logged and recovered by reconciliation."""
        if not self._background:
            self._run(evaluation)
            return
        try:
            self._ensure_worker()
            self._evaluations.put_nowait(evaluation)
        except queue.Full:
            self._logger.warning("budget_alert_queue_full", api_key_id=evaluation.api_key_id)
        except Exception as error:  # e.g. no thread could start: never fail the caller
            self._logger.warning(
                "budget_alert_queue_unavailable",
                api_key_id=evaluation.api_key_id,
                error=str(error),
            )

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._work, name="nexus-budget-alert-evaluator", daemon=True
            )
            self._worker.start()

    def _work(self) -> None:
        next_reconcile = time.monotonic()
        while True:
            if time.monotonic() >= next_reconcile:
                self._reconcile_safely()
                next_reconcile = time.monotonic() + RECONCILE_INTERVAL_SECONDS
            try:
                evaluation = self._evaluations.get(
                    timeout=max(next_reconcile - time.monotonic(), 0.01)
                )
            except queue.Empty:
                continue
            try:
                if evaluation is None:
                    return
                self._run(evaluation)
            finally:
                self._evaluations.task_done()

    def reconcile(self, now: float | None = None) -> int:
        """Re-evaluate keys with recent spend from the durable ledger.

        Recovers evaluations that were dropped (a full queue) or lost (a crash
        before the worker ran them), including in windows that have ended:
        each key with spend since the previous pass is evaluated at its last
        settlement, and at the end of its previous window when that ended
        since the previous pass. Spend younger than ``RECONCILE_DELAY_SECONDS``
        is left to its own queued evaluation. Refusals are not in the ledger,
        so a lost ``budget.exhausted`` waits for the key's next refusal.

        Args:
            now: Unix timestamp (default: the clock).

        Returns:
            The number of alerts recorded.
        """
        now = self._clock() if now is None else now
        since = (
            now - RECONCILE_STARTUP_LOOKBACK_SECONDS
            if self._reconciled_until is None
            else self._reconciled_until - RECONCILE_DELAY_SECONDS
        )
        until = now - RECONCILE_DELAY_SECONDS
        recorded = 0
        for api_key_id, last_at in self._ledger.key_activity(since=since, until=until):
            if not api_key_id.startswith(VIRTUAL_KEY_ID_PREFIX):
                continue  # key fingerprints (open mode) and the master key have no budget
            try:
                key = self._keys.get(api_key_id)
            except VirtualKeyNotFoundError:
                continue
            moments = [last_at]
            window = budget_window(key.budget_duration, last_at)
            if window is not None and window[0] > since:
                moments.insert(0, math.nextafter(window[0], -math.inf))
            for moment in moments:
                recorded += len(self.evaluate_safely(key, at=moment))
        self._reconciled_until = until
        return recorded

    def _reconcile_safely(self) -> None:
        try:
            recorded = self.reconcile()
        except Exception as error:  # the worker must survive a broken store
            self._logger.warning("budget_alert_reconcile_failed", error=str(error))
            return
        if recorded:
            self._logger.info("budget_alert_reconciled", alerts=recorded)

    def _run(self, evaluation: _Evaluation) -> None:
        key = evaluation.key
        if key is None:
            try:
                key = self._keys.get(evaluation.api_key_id)
            except VirtualKeyNotFoundError:
                return
            except Exception as error:  # alerting never fails a request
                self._logger.warning(
                    "budget_alert_evaluation_failed",
                    api_key_id=evaluation.api_key_id,
                    error=str(error),
                )
                return
        self.evaluate_safely(
            key,
            spend_usd=evaluation.spend_usd,
            at=evaluation.at,
            request_id=evaluation.request_id,
            refused=evaluation.refused,
        )

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued evaluation has run.

        Args:
            timeout: Longest wait in seconds.

        Returns:
            ``True`` when the queue drained in time.
        """
        deadline = time.monotonic() + timeout
        while self._evaluations.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def start(self) -> None:
        """Start the evaluation worker and the webhook dispatcher (app start-up)."""
        if self._background:
            self._ensure_worker()
        if self._dispatcher is not None:
            self._dispatcher.start()

    def close(self, timeout: float = 5.0) -> None:
        """Finish queued evaluations, then stop the worker and the dispatcher (shutdown).

        Args:
            timeout: Longest wait for each of them.
        """
        with self._worker_lock:
            worker, self._worker = self._worker, None
        if worker is not None and worker.is_alive():
            with suppress(queue.Full):
                self._evaluations.put(None, timeout=timeout)
            worker.join(timeout)
        if self._dispatcher is not None:
            self._dispatcher.stop(timeout)

    def evaluate_safely(
        self,
        key: VirtualKey,
        *,
        spend_usd: float | None = None,
        at: float | None = None,
        request_id: str | None = None,
        refused: ExhaustedReason | None = None,
    ) -> list[AlertCandidate]:
        """Run :meth:`evaluate`, logging instead of raising any error.

        Returns:
            The alerts recorded by this call (empty after an error).
        """
        try:
            return self.evaluate(
                key, spend_usd=spend_usd, at=at, request_id=request_id, refused=refused
            )
        except Exception as error:  # alerting never fails a request
            self._logger.warning(
                "budget_alert_evaluation_failed", api_key_id=key.key_id, error=str(error)
            )
            return []

    def evaluate(
        self,
        key: VirtualKey,
        *,
        spend_usd: float | None = None,
        at: float | None = None,
        request_id: str | None = None,
        refused: ExhaustedReason | None = None,
    ) -> list[AlertCandidate]:
        """Record every alert the key's window spend has newly reached.

        Args:
            key: Virtual key as it was when the spend settled or the request was
                refused (its budget, thresholds, and revisions apply).
            spend_usd: Window spend if the caller already read it from the ledger.
            at: When the spend settled or the request was refused (default: now);
                the alert belongs to the budget window containing it, and only
                spend recorded up to ``at`` counts, so a later settlement's
                crossing is never attributed to this one.
            request_id: Request that settled spend or was refused.
            refused: Set when the key's hard budget refused a request; adds
                ``budget.exhausted``.

        Returns:
            The alerts recorded by this call; alerts recorded before (by any
            process) are not repeated.
        """
        now = self._clock() if at is None else at
        window = budget_window(key.budget_duration, now)
        thresholds = self.thresholds_for(key)
        possible = self._possible_levels(key, window, thresholds, refused)
        if not possible or self._all_recorded(possible):
            return []
        if spend_usd is None:
            through = math.nextafter(now, math.inf)
            spend_usd = self._ledger.key_spend(
                key.key_id,
                since=window[0] if window else None,
                until=min(window[1], through) if window else through,
            )[0]
        levels = crossed_levels(
            spend_usd,
            max_budget_usd=key.max_budget_usd,
            soft_budget_usd=key.soft_budget_usd,
            thresholds=thresholds,
        )
        candidates = [
            self._candidate(key, level.event_type, now, window, spend_usd, request_id, level)
            for level in levels
        ]
        if refused is not None and key.has_budget:
            candidates.append(
                self._candidate(key, EXHAUSTED, now, window, spend_usd, request_id, None, refused)
            )
        with self._known_lock:
            fresh = [
                candidate for candidate in candidates if candidate.dedupe_key not in self._known
            ]
        if not fresh:
            return []
        existing = self._store.existing_dedupe_keys([candidate.dedupe_key for candidate in fresh])
        new = [candidate for candidate in fresh if candidate.dedupe_key not in existing]
        recorded = self._store.record(new, self._config.urls) if new else []
        with self._known_lock:
            if len(self._known) > _KNOWN_DEDUPE_KEYS_CAP:
                self._known.clear()
            self._known.update(candidate.dedupe_key for candidate in fresh)
        for candidate in recorded:
            self._announce(candidate, key, request_id)
        if recorded and self._dispatcher is not None:
            self._dispatcher.notify()
        return recorded

    def _possible_levels(
        self,
        key: VirtualKey,
        window: tuple[float, float] | None,
        thresholds: Sequence[int],
        refused: ExhaustedReason | None,
    ) -> list[str]:
        """Return the dedupe keys of every alert this evaluation could record."""
        possible: list[str] = []
        if key.has_budget and key.max_budget_usd > 0:
            possible += [
                dedupe_key(key, window, THRESHOLD_CROSSED, str(percent))
                for percent in sorted(set(thresholds))
            ]
        if key.soft_budget_usd is not None:
            possible.append(dedupe_key(key, window, SOFT_LIMIT_CROSSED, "soft"))
        if refused is not None and key.has_budget:
            possible.append(dedupe_key(key, window, EXHAUSTED, f"exhausted:{refused}"))
        return possible

    def _all_recorded(self, possible: Sequence[str]) -> bool:
        """Return whether every possible alert is recorded already (no ledger read needed)."""
        with self._known_lock:
            unknown = [identity for identity in possible if identity not in self._known]
        if not unknown:
            return True
        existing = self._store.existing_dedupe_keys(unknown)
        with self._known_lock:
            if len(self._known) > _KNOWN_DEDUPE_KEYS_CAP:
                self._known.clear()
            self._known.update(existing)
        return len(existing) == len(unknown)

    def _candidate(
        self,
        key: VirtualKey,
        event_type: str,
        now: float,
        window: tuple[float, float] | None,
        spend_usd: float,
        request_id: str | None,
        level: AlertLevel | None,
        reason: ExhaustedReason | None = None,
    ) -> AlertCandidate:
        budget = key.max_budget_usd if key.has_budget else None
        if level is None:
            # Once per reason: an early refusal of one oversized request
            # (insufficient_budget) must not hide the budget running out later.
            level_id, amount = f"exhausted:{reason}", budget
        elif level.threshold_percent is not None:
            level_id, amount = str(level.threshold_percent), level.amount_usd
        else:
            level_id, amount = "soft", level.amount_usd
        identity = dedupe_key(key, window, event_type, level_id)
        event_id = new_event_id()
        data: dict[str, object] = {
            "key": {
                "id": key.key_id,
                "alias": key.alias,
                "key_prefix": key.key_prefix,
                "tenant": key.tenant or None,
            },
            "window": {
                "duration": key.budget_duration,
                "start": iso_timestamp(window[0]) if window else None,
                "end": iso_timestamp(window[1]) if window else None,
            },
            "spend_usd": _usd(spend_usd),
            "max_budget_usd": budget,
            "remaining_usd": None if budget is None else _usd(max(budget - spend_usd, 0.0)),
            "soft_budget_usd": key.soft_budget_usd,
            "threshold_percent": None if level is None else level.threshold_percent,
            "threshold_usd": None if amount is None else _usd(amount),
            "request_id": request_id,
        }
        if reason is not None:
            data["reason"] = reason
        payload = {
            "id": event_id,
            "type": event_type,
            "timestamp": iso_timestamp(now),
            "data": data,
        }
        return AlertCandidate(
            event_id=event_id,
            dedupe_key=identity,
            key_id=key.key_id,
            event_type=event_type,
            threshold_percent=None if level is None else level.threshold_percent,
            window_start=window[0] if window else None,
            window_end=window[1] if window else None,
            spend_usd=spend_usd,
            max_budget_usd=budget,
            soft_budget_usd=key.soft_budget_usd,
            created_at=now,
            payload=encode_payload(payload),
        )

    def _announce(self, candidate: AlertCandidate, key: VirtualKey, request_id: str | None) -> None:
        """Count, log, and audit one newly recorded alert (never its key's secret)."""
        budget_alerts_total.labels(candidate.event_type).inc()
        self._logger.info(
            "budget_alert_emitted",
            event_id=candidate.event_id,
            type=candidate.event_type,
            api_key_id=key.key_id,
            threshold_percent=candidate.threshold_percent,
            spend_usd=candidate.spend_usd,
            max_budget_usd=candidate.max_budget_usd,
            destinations=len(self._config.urls),
        )
        if self._audit is None:
            return
        record: dict[str, object] = {
            "record_type": "budget_alert",
            "event_id": candidate.event_id,
            "type": candidate.event_type,
            "api_key_id": key.key_id,
            "tenant_id": key.tenant or None,
            "threshold_percent": candidate.threshold_percent,
            "spend_usd": candidate.spend_usd,
            "max_budget_usd": candidate.max_budget_usd,
            "soft_budget_usd": candidate.soft_budget_usd,
            "window_start": _iso_or_none(candidate.window_start),
            "window_end": _iso_or_none(candidate.window_end),
            "request_id": request_id,
            "destinations": len(self._config.urls),
            "created_at": iso_timestamp(candidate.created_at),
        }
        try:
            self._audit(record)
        except OSError as error:
            self._logger.warning(
                "audit_log_write_failed", event_id=candidate.event_id, error=str(error)
            )

    def history(
        self, key_id: str, *, limit: int = 20, offset: int = 0, event_type: str | None = None
    ) -> tuple[list[BudgetAlert], int]:
        """Return one page of a key's alerts (newest first) and the matching total."""
        return self._store.history(key_id, limit=limit, offset=offset, event_type=event_type)

    def send_test(self) -> AlertTestResult:
        """Send one signed ``budget.test`` event to every destination, once, right now.

        Returns:
            The event and each destination's outcome (no retries; nothing is recorded).

        Raises:
            BudgetAlertsNotConfiguredError: When no webhook URL is configured.
        """
        if not self._config.urls:
            raise BudgetAlertsNotConfiguredError(
                "No budget alert webhook is configured: set NEXUS_BUDGET_ALERT_WEBHOOK_URLS "
                "and NEXUS_BUDGET_ALERT_WEBHOOK_SECRET."
            )
        now = self._clock()
        event_id = new_event_id()
        payload: dict[str, object] = {
            "id": event_id,
            "type": TEST_EVENT,
            "timestamp": iso_timestamp(now),
            "data": {"message": "Test event: nexus budget alert webhooks are configured."},
        }
        body = encode_payload(payload)
        # Each destination is signed when it is sent: slow ones before it must not
        # push its webhook-timestamp out of the receiver's tolerance.
        results = tuple(
            (url, self._sender.send(url, event_id, body, int(self._clock())))
            for url in self._config.urls
        )
        for url, result in results:
            self._logger.info(
                "budget_alert_test_sent",
                event_id=event_id,
                destination=destination_label(url),
                ok=result.ok,
                status_code=result.status_code,
                error=result.error,
            )
        return AlertTestResult(event_id=event_id, payload=payload, results=results)


def _usd(value: float) -> float:
    """Round away float noise (``3.600000000000001e-05``) from USD amounts in payloads."""
    return round(value, 12)


def _iso_or_none(value: float | None) -> str | None:
    return None if value is None else iso_timestamp(value)
