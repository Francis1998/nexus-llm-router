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
import time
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
# Checked addresses tried per attempt when connecting fails (several A/AAAA records).
MAX_ADDRESSES_PER_ATTEMPT = 3
# DNS lookups and HTTP exchanges that outlived their deadline keep their daemon
# thread until the OS gives up; at most this many may be outstanding at once.
MAX_STALLED_THREADS = 8
_DNS_LOOKUP_SLOTS = threading.BoundedSemaphore(MAX_STALLED_THREADS)
_ATTEMPT_SLOTS = threading.BoundedSemaphore(MAX_STALLED_THREADS)
# RFC 6052 well-known NAT64 prefix: the last 32 bits are the IPv4 destination.
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")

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
    site-local (``fec0::/10``), documentation, unspecified, and multicast
    addresses are refused; IPv4-mapped and NAT64 (``64:ff9b::/96``) IPv6
    addresses are judged by the IPv4 address they carry.

    Args:
        address: IPv4 or IPv6 address text.

    Returns:
        ``True`` when deliveries to it need ``allow_private_targets``.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    # is_global alone accepts IPv6 site-local (fec0::/10) and reserved (4000::/3) space.
    site_local = isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local
    return not ip.is_global or ip.is_multicast or ip.is_reserved or site_local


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
    thread until it returns, but the delivery attempt does not wait for it. At
    most ``MAX_STALLED_THREADS`` lookups may be outstanding; beyond that a
    lookup fails at once (a retryable error) instead of starting a thread.

    Args:
        resolver: Host resolver.
        host: Host name.
        port: Destination port.
        timeout: Seconds to wait, or ``None`` to resolve in the calling thread.

    Returns:
        The resolved addresses.

    Raises:
        TimeoutError: When the lookup takes longer than ``timeout``.
        OSError: When too many earlier lookups are still outstanding.
        Exception: Whatever the resolver raised.
    """
    if timeout is None:
        return resolver(host, port)
    slots = _DNS_LOOKUP_SLOTS
    if not slots.acquire(blocking=False):
        raise OSError(f"{MAX_STALLED_THREADS} DNS lookups are still outstanding; retrying later")
    outcome: list[Sequence[str]] = []
    failure: list[BaseException] = []
    done = threading.Event()

    def resolve() -> None:
        try:
            outcome.append(resolver(host, port))
        except BaseException as error:  # handed to the waiting caller
            failure.append(error)
        finally:
            slots.release()
            done.set()

    try:
        threading.Thread(target=resolve, name="nexus-budget-alert-dns", daemon=True).start()
    except BaseException:
        slots.release()
        raise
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
    also the name the certificate is verified against) keep the original host
    in its ASCII (IDNA) form, so a DNS answer that changes after the check
    cannot redirect the attempt.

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
    name = _ascii_host(parts.hostname or "")
    host_header = name if parts.port is None else f"{name}:{parts.port}"
    extensions: dict[str, object] = (
        {"sni_hostname": name} if parts.scheme == "https" and name else {}
    )
    return target, {"host": host_header}, extensions


def _ascii_host(host: str) -> str:
    """Return a host name in its ASCII (IDNA) form; IP literals are bracketed for IPv6."""
    if _is_ip_literal(host):
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        return f"[{ip}]" if isinstance(ip, ipaddress.IPv6Address) else str(ip)
    return host.encode("idna").decode("ascii")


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

        The host is resolved within the timeout and every address checked;
        the attempt then connects to a checked address (the next one, up to
        ``MAX_ADDRESSES_PER_ATTEMPT``, when connecting fails) and gives up on
        an answer that has not arrived within twice the timeout.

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
        headers = webhook_headers(self._config.secret, message_id, timestamp, payload)
        # Connecting and the response together get twice the timeout, across addresses.
        deadline = time.monotonic() + 2 * self._config.timeout_seconds
        candidates: list[Sequence[str]] = (
            [[address] for address in addresses[:MAX_ADDRESSES_PER_ATTEMPT]] if addresses else [[]]
        )
        result = DeliveryResult(False, error="no address could be tried before the deadline")
        for pinned in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            result, connected = self._exchange(url, pinned, headers, payload, remaining)
            if connected:
                return result
        return result

    def _exchange(
        self,
        url: str,
        addresses: Sequence[str],
        headers: dict[str, str],
        payload: bytes,
        deadline_seconds: float,
    ) -> tuple[DeliveryResult, bool]:
        """POST to one address under an overall deadline.

        httpx's timeouts bound each read, not the whole response, so the
        exchange runs in a daemon thread that is abandoned at the deadline (at
        most ``MAX_STALLED_THREADS`` may be outstanding).

        Returns:
            The outcome, and whether the address answered or could not be
            abandoned for another one (``False`` only when connecting failed).
        """
        slots = _ATTEMPT_SLOTS
        if not slots.acquire(blocking=False):
            message = f"{MAX_STALLED_THREADS} stalled webhook attempts are still outstanding"
            return DeliveryResult(False, error=message), True
        outcome: list[tuple[DeliveryResult, bool]] = []
        done = threading.Event()

        def exchange() -> None:
            try:
                outcome.append(self._post(url, addresses, headers, payload))
            except Exception as error:  # reported to the waiting dispatcher
                message = f"unexpected error: {type(error).__name__}"
                outcome.append((DeliveryResult(False, error=message), True))
            finally:
                slots.release()
                done.set()

        try:
            threading.Thread(target=exchange, name="nexus-budget-alert-post", daemon=True).start()
        except BaseException:
            slots.release()
            raise
        if not done.wait(deadline_seconds):
            message = f"no answer within the attempt deadline ({deadline_seconds:.3g} s)"
            return DeliveryResult(False, error=message), True
        return outcome[0]

    def _post(
        self, url: str, addresses: Sequence[str], headers: dict[str, str], payload: bytes
    ) -> tuple[DeliveryResult, bool]:
        """Send the request to the pinned address and classify the outcome."""
        target, host_header, extensions = pinned_request(url, addresses)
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
                    "POST",
                    target,
                    content=payload,
                    headers=headers | host_header,
                    extensions=extensions,
                ) as response,
            ):
                status = response.status_code
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            return DeliveryResult(False, error=_http_error(error)), False
        except httpx.HTTPError as error:
            return DeliveryResult(False, error=_http_error(error)), True
        finally:
            _SENDING_WEBHOOK.reset(sending)
        if 200 <= status < 300:
            return DeliveryResult(True, status_code=status), True
        return DeliveryResult(False, status_code=status, error=f"HTTP {status}"), True


def _http_error(error: httpx.HTTPError) -> str:
    message = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    return message[:MAX_ERROR_CHARS]
