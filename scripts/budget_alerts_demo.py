"""Watch signed budget alerts arrive at a local webhook receiver while a key spends.

Start nexus in ``virtual_keys`` mode with budget alerts pointed at the
receiver this script runs (``127.0.0.1:8787``) and mock providers::

    export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY=sk-master-demo-0123456789abcdef
    export NEXUS_BUDGET_ALERTS_ENABLED=true
    export NEXUS_BUDGET_ALERT_WEBHOOK_URLS='["http://127.0.0.1:8787/hooks/budget"]'
    export NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_ZGVtby1zaWduaW5nLXNlY3JldC0wMTIzNDU2Nzg5YWI=
    # A local receiver is plain http on loopback: development-only opt-ins.
    export NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true
    PYTHONPATH=src python scripts/serve_mock.py --port 8766 &
    PYTHONPATH=src python scripts/budget_alerts_demo.py --base-url http://127.0.0.1:8766

The receiver verifies every request's Standard Webhooks signature with the
same few lines of ``hmac`` a production receiver would use, then the session
sends a signed test event, issues a key with a tiny daily budget, a soft budget,
and 50 % / 80 % thresholds, spends it until the hard budget refuses a request
(402), and reads the key's alert history and ``GET /v1/key/info``. ``--gif``
renders the printed transcript with the shared demo-GIF helpers. Secrets are
masked in the transcript.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import queue
import sys
import threading
import time
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from create_demo_gif import ACCENT, MUTED, SUCCESS, TEXT, WARN, Line
from feedback_loop_demo import render_gif

DEFAULT_MASTER_KEY = "sk-master-demo-0123456789abcdef"
# Demo-only secret (public): never reuse it outside local demos.
DEFAULT_SECRET = "whsec_ZGVtby1zaWduaW5nLXNlY3JldC0wMTIzNDU2Nzg5YWI="  # noqa: S105
# Mock providers bill a flat $0.001 per 1K tokens: each 8-token answer to these
# prompts costs $0.000018, so five answers spend the whole budget.
BUDGET_USD = 0.00009
KEY_FIELDS = {
    "alias": "search-team",
    "models": ["gpt-6-luna"],
    "max_budget_usd": BUDGET_USD,
    "soft_budget_usd": 0.000085,
    "alert_thresholds": [50, 80],
    "budget_duration": "1d",
}
QUESTIONS = (
    "Summarize the refund policy in one line.",
    "Summarize the shipping policy in one line.",
    "Summarize the privacy policy in one line.",
    "Summarize the returns policy in one line.",
    "Summarize the warranty policy in one line.",
    "Summarize the pricing policy in one line.",
    "Summarize the security policy in one line.",
    "Summarize the support policy in one line.",
)
TOLERANCE_SECONDS = 300
LABELS = {
    "budget.threshold_crossed": "threshold_crossed",
    "budget.soft_limit_crossed": "soft_limit_crossed",
    "budget.exhausted": "exhausted",
    "budget.test": "test",
}


class DemoError(RuntimeError):
    """Raised when the server does not behave like nexus with budget alerts on."""


def verify_webhook(secret: str, headers: dict[str, str], body: bytes) -> dict[str, Any]:
    """Verify a Standard Webhooks request and return its JSON body (receiver side).

    Args:
        secret: The shared ``whsec_`` secret.
        headers: Request headers (lower-case names).
        body: Raw request body, exactly as received.

    Returns:
        The decoded event.

    Raises:
        ValueError: When the signature or timestamp is not valid.
    """
    message_id = headers["webhook-id"]
    timestamp = headers["webhook-timestamp"]
    if abs(time.time() - int(timestamp)) > TOLERANCE_SECONDS:
        raise ValueError("timestamp outside the tolerance")
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{message_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for signature in headers["webhook-signature"].split():
        version, _, value = signature.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            event: dict[str, Any] = json.loads(body)
            return event
    raise ValueError("no valid signature")


class Receiver:
    """Local webhook endpoint that verifies signatures and queues verified events."""

    def __init__(self, port: int, secret: str) -> None:
        """Bind the receiver to ``127.0.0.1:port``.

        Args:
            port: Local port.
            secret: Shared ``whsec_`` secret.
        """
        self.events: queue.Queue[tuple[dict[str, Any], str]] = queue.Queue()
        self.rejected = 0
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's method name
                body = self.rfile.read(int(self.headers.get("content-length", "0")))
                headers = {name.lower(): value for name, value in self.headers.items()}
                try:
                    event = verify_webhook(secret, headers, body)
                except (KeyError, ValueError):
                    receiver.rejected += 1
                    self.send_response(401)
                    self.end_headers()
                    return
                receiver.events.put((event, headers["webhook-id"]))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "Receiver":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    def drain(self, expect: int = 0, timeout: float = 5.0, quiet: float = 0.5) -> list[Any]:
        """Wait for ``expect`` verified events, then collect any more until ``quiet`` seconds pass.

        Args:
            expect: Events to wait for (up to ``timeout`` seconds).
            timeout: Longest wait for the expected events.
            quiet: Silence that ends the collection.

        Returns:
            The verified events, in arrival order.
        """
        events: list[Any] = []
        deadline = time.monotonic() + timeout
        while len(events) < expect and time.monotonic() < deadline:
            try:
                events.append(self.events.get(timeout=max(deadline - time.monotonic(), 0.01))[0])
            except queue.Empty:
                break
        while True:
            try:
                events.append(self.events.get(timeout=quiet)[0])
            except queue.Empty:
                return events


class Session:
    """HTTP client for the demo plus the transcript it prints."""

    def __init__(self, base_url: str) -> None:
        """Open the client.

        Args:
            base_url: Server root, for example ``http://127.0.0.1:8766``.
        """
        self.client = httpx.Client(base_url=base_url, timeout=30.0)
        self.steps: list[list[Line]] = []
        self._questions = iter(QUESTIONS)

    def question(self) -> str:
        """Return the next distinct prompt (identical ones would hit the response cache)."""
        return next(self._questions)

    def step(self, title: str) -> None:
        """Start a transcript section."""
        self.steps.append([])
        self.say(f"# {title}", MUTED)

    def say(self, text: str, color: tuple[int, int, int] = TEXT) -> None:
        """Print one transcript line and keep it for the GIF."""
        print(text)
        self.steps[-1].append((text, color))


def _expect(response: httpx.Response, status: int) -> dict[str, Any]:
    if response.status_code != status:
        raise DemoError(f"expected HTTP {status}, got {response.status_code}: {response.text}")
    body: dict[str, Any] = response.json()
    return body


def _mask(secret: str) -> str:
    return secret[:13] + "..."


def _describe(event: dict[str, Any]) -> str:
    data = event["data"]
    kind = LABELS.get(event["type"], event["type"])
    if event["type"] == "budget.test":
        return f"  receiver: budget.test  webhook-id={event['id']}  webhook-signature v1 verified"
    if event["type"] == "budget.threshold_crossed":
        level = f"{data['threshold_percent']}%"
    elif event["type"] == "budget.soft_limit_crossed":
        level = f"soft ${data['soft_budget_usd']:.6f}"
    else:
        level = data.get("reason", "")
    return (
        f"  receiver: {kind} {level}  spend=${data['spend_usd']:.6f}"
        f" of ${data['max_budget_usd']:.6f}  key={data['key']['key_prefix']}  verified"
    )


def run(session: Session, receiver: Receiver, master_key: str) -> None:
    """Run the budget-alert session and record its transcript.

    Args:
        session: Demo HTTP session.
        receiver: Running local webhook receiver.
        master_key: The gateway's ``NEXUS_MASTER_KEY``.
    """
    admin = {"Authorization": f"Bearer {master_key}"}
    session.step("1) the admin checks the webhook: a signed budget.test event")
    test = _expect(session.client.post("/v1/alerts/test", headers=admin), 200)
    delivered = sum(delivery["delivered"] for delivery in test["deliveries"])
    session.say(
        f"POST /v1/alerts/test  -> 200  delivered={delivered}/{len(test['deliveries'])}"
        f"  destination={test['deliveries'][0]['destination']}",
        ACCENT,
    )
    for event in receiver.drain(expect=1):
        session.say(_describe(event), SUCCESS)

    session.step("2) a key with a $0.00009/day budget, a $0.000085 soft budget, alerts at 50/80 %")
    created = _expect(session.client.post("/v1/keys", json=KEY_FIELDS, headers=admin), 200)
    secret, key_id = created["key"], created["id"]
    session.say(f"POST /v1/keys  -> 200  id={key_id}  key={_mask(secret)} (shown once)", ACCENT)
    session.say(
        f"  soft_budget_usd=${created['soft_budget_usd']:.6f}"
        f"  alert_thresholds={created['alert_thresholds']}"
        f"  next_alert_threshold_percent={created['spend']['next_alert_threshold_percent']}"
    )
    caller = {"Authorization": f"Bearer {secret}"}

    session.step("3) the team spends; signed alerts reach the receiver as levels are crossed")
    for _ in range(len(QUESTIONS)):
        body = {
            "messages": [{"role": "user", "content": session.question()}],
            "max_tokens": 8,
        }
        response = session.client.post("/v1/chat/completions", json=body, headers=caller)
        if response.status_code == 402:
            session.say(f"chat  -> 402  {_expect(response, 402)['detail']}", WARN)
            for event in receiver.drain(expect=1):
                session.say(_describe(event), WARN)
            break
        _expect(response, 200)
        spend = _expect(session.client.get("/v1/key/info", headers=caller), 200)["spend"]
        session.say(
            f"chat  -> 200  spent=${spend['spend_usd']:.6f}"
            f" ({spend['spend_usd'] / BUDGET_USD:.0%} of the budget)",
            SUCCESS,
        )
        for event in receiver.drain():
            session.say(_describe(event), ACCENT)
    else:
        raise DemoError("the budget never refused a request")

    session.step("4) GET /v1/keys/{id}/alerts: each alert once, with its delivery status")
    page = _expect(session.client.get(f"/v1/keys/{key_id}/alerts", headers=admin), 200)
    for alert in reversed(page["data"]):
        delivery = alert["deliveries"][0]
        level = alert["threshold_percent"]
        session.say(
            f"{LABELS[alert['type']]}\t{'' if level is None else f'{level}%'}"
            f"\t{alert['delivery_status']}\tattempts={delivery['attempts']}"
            f"\tHTTP {delivery['last_status_code']}\t{alert['id']}"
        )
    session.say(f"total={page['total']}  receiver rejected={receiver.rejected}", MUTED)

    session.step("5) GET /v1/key/info: the key sees its soft budget and next threshold")
    info = _expect(session.client.get("/v1/key/info", headers=caller), 200)
    spend = info["spend"]
    session.say(
        f"soft_budget_usd=${info['soft_budget_usd']:.6f}"
        f"  alert_thresholds={info['alert_thresholds']}"
        f"  next_alert_threshold_percent={spend['next_alert_threshold_percent']}"
        f"  remaining=${spend['remaining_usd']:.6f}"
    )


def main_cli(argv: Sequence[str] | None = None) -> int:
    """Parse flags, run the receiver and the session, and optionally render the GIF."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--receiver-port", type=int, default=8787)
    parser.add_argument("--gif", type=Path, help="write the transcript as a GIF to this path")
    args = parser.parse_args(argv)
    master_key = os.environ.get("NEXUS_MASTER_KEY", DEFAULT_MASTER_KEY)
    secret = os.environ.get("NEXUS_BUDGET_ALERT_WEBHOOK_SECRET", DEFAULT_SECRET)
    session = Session(args.base_url)
    try:
        with Receiver(args.receiver_port, secret) as receiver:
            run(session, receiver, master_key)
    except (DemoError, httpx.HTTPError, KeyError, OSError) as error:
        print(f"demo failed: {error}", file=sys.stderr)
        return 1
    if args.gif is not None:
        flags = " ".join(sys.argv[1:] if argv is None else argv)
        command = f"PYTHONPATH=src python scripts/budget_alerts_demo.py {flags}"
        render_gif(args.gif, command, args.base_url, session.steps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
