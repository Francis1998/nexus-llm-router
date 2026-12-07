"""Signed webhook delivery for budget alerts: Standard Webhooks signing and an SSRF guard.

Every delivery is an HTTP ``POST`` of a JSON body with the three
`Standard Webhooks <https://www.standardwebhooks.com/>`_ headers:
``webhook-id`` (the event id, stable across retries), ``webhook-timestamp``
(Unix seconds of this attempt), and ``webhook-signature``
(``v1,<base64 HMAC-SHA256>`` of ``"{id}.{timestamp}.{body}"``, keyed with the
base64-decoded part of a ``whsec_`` secret). Receivers verify it with any
Standard Webhooks library or a few lines of ``hmac``.

Targets must be ``https`` URLs whose host resolves only to public addresses;
plain ``http`` and loopback, private, link-local, or other non-global targets
need explicit opt-ins (for local development). Each attempt connects to the
address that passed the check (the ``Host`` header and TLS SNI keep the host
name), environment proxies are not used, DNS lookups are bounded by the
attempt timeout, redirects are never followed, and response bodies are never
read.
"""

from __future__ import annotations

import base64
import binascii
import contextvars
import hashlib
import hmac
import ipaddress
import logging
import socket
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

import httpx

# The Standard Webhooks prefix of a serialized signing secret (not itself a secret).
WEBHOOK_SECRET_PREFIX = "whsec_"  # noqa: S105  # nosec B105
# Standard Webhooks: symmetric secrets are 24 to 64 random bytes.
MIN_SECRET_BYTES = 24
MAX_SECRET_BYTES = 64
MAX_WEBHOOK_URLS = 5
MAX_URL_CHARS = 2048
SIGNATURE_VERSION = "v1"
USER_AGENT = "nexus-llm-router-budget-alerts/1"
# Error text kept per delivery attempt (the receiver's status, or our own error).
MAX_ERROR_CHARS = 300

Resolver = Callable[[str, int], Sequence[str]]

_PRIVATE_TARGET_MESSAGE = (
    "webhook URL points at a loopback, private, link-local, or otherwise non-public address "
    "(set NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true to allow it for local development)"
)
_LOCAL_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


# Set while a webhook attempt runs: httpx's request log line (method and full URL)
# is dropped in that context only, because webhook paths and queries can carry tokens.
_SENDING_WEBHOOK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nexus_sending_webhook", default=False
)


class _WebhookRequestLogFilter(logging.Filter):
    """Drop httpx log records emitted while a webhook attempt runs in this context."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Return ``False`` for records logged during a webhook attempt."""
        return not _SENDING_WEBHOOK.get()


logging.getLogger("httpx").addFilter(_WebhookRequestLogFilter())


class WebhookTargetError(ValueError):
    """Raised when a webhook URL is malformed or points at a refused address."""


def parse_webhook_secret(secret: str) -> bytes:
    """Decode a Standard Webhooks signing secret (``whsec_`` plus base64).

    Args:
        secret: Secret such as ``whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw``.

    Returns:
        The raw HMAC key bytes.

    Raises:
        ValueError: When the secret is not ``whsec_`` followed by the base64 of
            24 to 64 bytes (the message never contains the secret).
    """
    if not secret.startswith(WEBHOOK_SECRET_PREFIX):
        raise ValueError("the webhook secret must start with whsec_")
    try:
        key = base64.b64decode(secret[len(WEBHOOK_SECRET_PREFIX) :], validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("the webhook secret must be whsec_ followed by base64") from error
    if not MIN_SECRET_BYTES <= len(key) <= MAX_SECRET_BYTES:
        raise ValueError(
            f"the webhook secret must encode {MIN_SECRET_BYTES} to {MAX_SECRET_BYTES} bytes"
        )
    return key


def sign_payload(key: bytes, message_id: str, timestamp: int, payload: bytes) -> str:
    """Return the ``webhook-signature`` value for one delivery attempt.

    Args:
        key: Raw signing key (:func:`parse_webhook_secret`).
        message_id: ``webhook-id`` (must not contain ``.``).
        timestamp: ``webhook-timestamp`` in Unix seconds.
        payload: Exact request body bytes.

    Returns:
        ``v1,<base64 HMAC-SHA256 of "{id}.{timestamp}.{body}">``.
    """
    if "." in message_id:
        raise ValueError("webhook ids must not contain '.'")
    signed = message_id.encode("utf-8") + b"." + str(timestamp).encode("ascii") + b"." + payload
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return f"{SIGNATURE_VERSION},{base64.b64encode(digest).decode('ascii')}"


def webhook_headers(key: bytes, message_id: str, timestamp: int, payload: bytes) -> dict[str, str]:
    """Return the Standard Webhooks headers plus the content type for one attempt.

    Args:
        key: Raw signing key.
        message_id: Event id, the same on every retry.
        timestamp: Unix seconds of this attempt.
        payload: Exact request body bytes.

    Returns:
        Request headers.
    """
    return {
        "content-type": "application/json",
        "user-agent": USER_AGENT,
        "webhook-id": message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sign_payload(key, message_id, timestamp, payload),
    }


def is_refused_address(address: str) -> bool:
    """Return whether an IP address is not a public, unicast internet address.

    Loopback, private (RFC 1918, unique-local), link-local (including the
    169.254.169.254 cloud metadata service), shared (CGNAT), reserved,
    documentation, unspecified, and multicast addresses are refused;
    IPv4-mapped IPv6 addresses are judged by their IPv4 address.

    Args:
        address: IPv4 or IPv6 address text.

    Returns:
        ``True`` when deliveries to it need ``allow_private_targets``.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


def destination_label(url: str) -> str:
    """Return a URL's origin (``scheme://host[:port]``): paths may carry tokens.

    Args:
        url: Webhook URL.

    Returns:
        The origin shown in alert history and logs.
    """
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"


def destination_id(url: str) -> str:
    """Return a short, stable, non-reversible id that tells destinations apart.

    Args:
        url: Webhook URL.

    Returns:
        ``dst_`` plus 12 hex characters of the URL's SHA-256.
    """
    return "dst_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]


def check_webhook_url(
    url: str, *, allow_insecure_http: bool = False, allow_private_targets: bool = False
) -> str:
    """Validate a webhook URL before it is used (no DNS lookup).

    Args:
        url: Candidate URL.
        allow_insecure_http: Accept ``http://`` URLs (local development only).
        allow_private_targets: Accept literal loopback, private, and link-local IPs.

    Returns:
        The URL with surrounding whitespace removed.

    Raises:
        WebhookTargetError: When the URL is malformed or refused.
    """
    candidate = url.strip()
    if not candidate or len(candidate) > MAX_URL_CHARS or not candidate.isprintable():
        raise WebhookTargetError(f"webhook URLs must be 1-{MAX_URL_CHARS} printable characters")
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError as error:
        raise WebhookTargetError("webhook URL is malformed") from error
    allowed_schemes = ("https", "http") if allow_insecure_http else ("https",)
    if parts.scheme not in allowed_schemes:
        raise WebhookTargetError(
            "webhook URLs must use https (set NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true "
            "to allow http for local development)"
        )
    if not parts.hostname:
        raise WebhookTargetError("webhook URL has no host")
    if parts.username is not None or parts.password is not None:
        raise WebhookTargetError("webhook URLs must not contain credentials")
    if port == 0:
        raise WebhookTargetError("webhook URL port must be 1-65535")
    _check_host_name(parts.hostname)
    host = parts.hostname.lower().rstrip(".")
    refused = host in _LOCAL_HOSTNAMES or (_is_ip_literal(host) and is_refused_address(host))
    if refused and not allow_private_targets:
        raise WebhookTargetError(_PRIVATE_TARGET_MESSAGE)
    return candidate


def _check_host_name(host: str) -> None:
    """Refuse a host that is not an IP literal or a valid DNS name (empty or long labels)."""
    if _is_ip_literal(host):
        return
    try:
        encoded = host.encode("idna").decode("ascii")
    except UnicodeError as error:
        raise WebhookTargetError("webhook URL host is not a valid DNS name") from error
    labels = encoded.rstrip(".").split(".")
    if len(encoded) > 253 or any(not label or len(label) > 63 for label in labels):
        raise WebhookTargetError("webhook URL host is not a valid DNS name")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return True


def system_resolver(host: str, port: int) -> list[str]:
    """Resolve ``host`` to every address the system would connect to.

    Args:
        host: Host name or IP literal.
        port: Destination port.

    Returns:
        Address strings.
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def resolve_with_deadline(
    resolver: Resolver, host: str, port: int, timeout: float | None
) -> Sequence[str]:
    """Run ``resolver`` in a daemon thread and give up after ``timeout`` seconds.

    ``getaddrinfo`` cannot be cancelled, so a hung lookup keeps its daemon
    thread until it returns, but the delivery attempt does not wait for it.

    Args:
        resolver: Host resolver.
        host: Host name.
        port: Destination port.
        timeout: Seconds to wait, or ``None`` to resolve in the calling thread.

    Returns:
        The resolved addresses.

    Raises:
        TimeoutError: When the lookup takes longer than ``timeout``.
        Exception: Whatever the resolver raised.
    """
    if timeout is None:
        return resolver(host, port)
    outcome: list[Sequence[str]] = []
    failure: list[BaseException] = []
    done = threading.Event()

    def resolve() -> None:
        try:
            outcome.append(resolver(host, port))
        except BaseException as error:  # handed to the waiting caller
            failure.append(error)
        finally:
            done.set()

    threading.Thread(target=resolve, name="nexus-budget-alert-dns", daemon=True).start()
    if not done.wait(timeout):
        raise TimeoutError(f"DNS lookup of {host} timed out after {timeout:g} s")
    if failure:
        raise failure[0]
    return outcome[0]


def check_resolved_target(
    url: str,
    *,
    allow_private_targets: bool,
    resolver: Resolver,
    timeout: float | None = None,
) -> list[str]:
    """Resolve a URL's host and refuse it if any address is non-public (DNS-time SSRF guard).

    Args:
        url: Validated webhook URL.
        allow_private_targets: Skip the check (local development).
        resolver: Host resolver (``system_resolver`` in production).
        timeout: Longest time the lookup may take.

    Returns:
        The checked addresses, IPv4 first (empty when the check is skipped).

    Raises:
        WebhookTargetError: When an address is refused.
        OSError: When the host cannot be resolved in time (a retryable failure).
        UnicodeError: When the host cannot be encoded for DNS.
    """
    if allow_private_targets:
        return []
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    addresses = [str(address) for address in resolve_with_deadline(resolver, host, port, timeout)]
    if not addresses:
        raise OSError(f"{host} did not resolve")
    if any(is_refused_address(address) for address in addresses):
        raise WebhookTargetError(_PRIVATE_TARGET_MESSAGE)
    return sorted(dict.fromkeys(addresses), key=lambda address: ":" in address)


def pinned_request(
    url: str, addresses: Sequence[str]
) -> tuple[str, dict[str, str], dict[str, object]]:
    """Return the URL, extra headers, and extensions that connect to a checked address.

    The URL names the IP, while the ``Host`` header and the TLS SNI (which is
    also the name the certificate is verified against) keep the original host,
    so a DNS answer that changes after the check cannot redirect the attempt.

    Args:
        url: Validated webhook URL.
        addresses: Checked addresses (none: connect by name).

    Returns:
        ``(url, headers, extensions)`` for the httpx request.
    """
    if not addresses:
        return url, {}, {}
    parts = urlsplit(url)
    ip = ipaddress.ip_address(addresses[0].split("%", 1)[0])
    host = f"[{ip}]" if isinstance(ip, ipaddress.IPv6Address) else str(ip)
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    target = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    extensions: dict[str, object] = (
        {"sni_hostname": parts.hostname} if parts.scheme == "https" and parts.hostname else {}
    )
    return target, {"host": parts.netloc.rsplit("@", 1)[-1]}, extensions


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    """Where and how budget alerts are delivered.

    Attributes:
        urls: Validated destination URLs (empty: alerts are only recorded).
        secret: Raw signing key, or ``None`` when no URL is configured.
        timeout_seconds: Per-attempt connect/read timeout.
        max_attempts: Attempts per destination before the delivery is ``failed``.
        retry_base_seconds: Delay after the first failed attempt; it doubles
            after every further failure.
        retry_max_seconds: Upper bound of a retry delay.
        allow_insecure_http: Accept ``http`` URLs.
        allow_private_targets: Accept non-public targets.
    """

    urls: tuple[str, ...] = ()
    # Never part of the repr: it would print the key that signs every alert.
    secret: bytes | None = field(default=None, repr=False)
    timeout_seconds: float = 5.0
    max_attempts: int = 8
    retry_base_seconds: float = 5.0
    retry_max_seconds: float = 3600.0
    allow_insecure_http: bool = False
    allow_private_targets: bool = False

    def retry_delay(self, attempts: int) -> float:
        """Return the delay before the next attempt after ``attempts`` failures.

        Args:
            attempts: Failed attempts so far (at least 1).

        Returns:
            ``min(retry_max_seconds, retry_base_seconds * 2 ** (attempts - 1))``.
        """
        exponent = min(max(attempts, 1) - 1, 32)
        return float(min(self.retry_max_seconds, self.retry_base_seconds * 2**exponent))


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """Outcome of one delivery attempt."""

    ok: bool
    status_code: int | None = None
    error: str | None = None
    retryable: bool = True


class WebhookSender:
    """Send one signed webhook attempt; never raises for network or HTTP failures."""

    def __init__(
        self,
        config: WebhookConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ) -> None:
        """Initialize the sender.

        Args:
            config: Delivery configuration (its ``secret`` signs every attempt).
            transport: Optional httpx transport (tests inject a mock transport).
            resolver: Host resolver for the DNS-time SSRF check.
        """
        self._config = config
        self._transport = transport
        self._resolver = resolver

    def send(self, url: str, message_id: str, payload: bytes, timestamp: int) -> DeliveryResult:
        """POST one signed attempt and report the outcome.

        Args:
            url: Destination URL.
            message_id: Event id (``webhook-id``).
            payload: Exact JSON body.
            timestamp: Unix seconds of this attempt (``webhook-timestamp``).

        Returns:
            ``ok`` for a 2xx answer; otherwise the status or error, and whether
            a retry may succeed (a refused target never does).
        """
        if self._config.secret is None:
            return DeliveryResult(False, error="no webhook secret configured", retryable=False)
        try:
            check_webhook_url(
                url,
                allow_insecure_http=self._config.allow_insecure_http,
                allow_private_targets=self._config.allow_private_targets,
            )
            addresses = check_resolved_target(
                url,
                allow_private_targets=self._config.allow_private_targets,
                resolver=self._resolver,
                timeout=self._config.timeout_seconds,
            )
        except WebhookTargetError as error:
            return DeliveryResult(False, error=str(error)[:MAX_ERROR_CHARS], retryable=False)
        except OSError as error:
            return DeliveryResult(False, error=f"DNS lookup failed: {error}"[:MAX_ERROR_CHARS])
        except ValueError as error:  # UnicodeError: the host cannot be encoded for DNS
            message = f"webhook host cannot be resolved: {error}"
            return DeliveryResult(False, error=message[:MAX_ERROR_CHARS], retryable=False)
        target, host_header, extensions = pinned_request(url, addresses)
        headers = webhook_headers(self._config.secret, message_id, timestamp, payload)
        headers.update(host_header)
        sending = _SENDING_WEBHOOK.set(True)
        try:
            # trust_env=False: a proxy from the environment would resolve and
            # connect to the host itself, around the address check.
            with (
                httpx.Client(
                    transport=self._transport,
                    timeout=self._config.timeout_seconds,
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
                client.stream(
                    "POST", target, content=payload, headers=headers, extensions=extensions
                ) as response,
            ):
                status = response.status_code
        except httpx.HTTPError as error:
            message = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
            return DeliveryResult(False, error=message[:MAX_ERROR_CHARS])
        finally:
            _SENDING_WEBHOOK.reset(sending)
        if 200 <= status < 300:
            return DeliveryResult(True, status_code=status)
        return DeliveryResult(False, status_code=status, error=f"HTTP {status}")
