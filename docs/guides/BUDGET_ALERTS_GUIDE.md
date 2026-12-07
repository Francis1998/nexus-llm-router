# Budget Alerts Guide (soft budgets, threshold alerts, signed webhooks)

![nexus-llm-router: a signed test event, then a key spends a tiny daily budget while a local receiver verifies the 50 %, 80 %, soft-budget, and budget-exhausted webhooks; the alert history shows each alert delivered once](../../assets/demo/budget-alerts.gif)

*A real session against `scripts/serve_mock.py` with mock providers: a local
receiver verifies a signed `budget.test` event, a key with a $0.00009 daily
budget crosses 50 %, 80 %, and its $0.000085 soft budget, the next request is
refused (402) and `budget.exhausted` arrives, and the alert history shows each
alert recorded and delivered once ([how it was recorded](#how-the-demo-was-recorded)).*

[Virtual keys](VIRTUAL_KEYS_GUIDE.md) give every team its own USD budget per
UTC window. Without alerts that budget is a cliff: spend climbs silently until
the key starts answering **402 `budget_exceeded`**, and the first person to
notice is the user whose request failed. **Budget alerts** warn before the
cliff and report when a key goes over it:

1. Each key can carry **`alert_thresholds`** (percentages of its hard budget;
   default **50, 80, 95**) and an alert-only **`soft_budget_usd`**.
2. When a request's real cost settles in the spend ledger, nexus checks the
   key's window spend and records **`budget.threshold_crossed`** and
   **`budget.soft_limit_crossed`**; the first request the hard budget refuses
   in a window (per refusal reason) records **`budget.exhausted`**.
3. Every alert is recorded **exactly once per key, budget window, and level**
   in SQLite next to the key store, audit-logged, counted in Prometheus, and
   delivered to your **webhooks** as a **Standard Webhooks signed POST** with
   exponential-backoff retries, without ever blocking or failing the request
   that triggered it.
4. The master key reads a key's **alert history with delivery status**
   (`GET /v1/keys/{key_id}/alerts`) and can send a **signed test event**
   (`POST /v1/alerts/test`); `GET /v1/key/info` shows a key its soft budget
   and next alert threshold.

**Who it is for:** platform teams that hand out virtual keys and want the
owning team (or an on-call channel, a billing system, an automation that
raises a budget) to hear about spend before requests start failing.

## Contents

- [Why](#why)
- [How nexus compares](#how-nexus-compares)
- [Prerequisites](#prerequisites)
- [Quickstart with a local receiver](#quickstart-with-a-local-receiver)
- [Event reference](#event-reference)
- [Verifying signatures](#verifying-signatures)
- [Delivery semantics](#delivery-semantics)
- [API reference](#api-reference)
- [Configuration](#configuration)
- [How it interacts with existing features](#how-it-interacts-with-existing-features)
- [Safety](#safety)
- [Observability](#observability)
- [Limitations and roadmap](#limitations-and-roadmap)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [How the demo was recorded](#how-the-demo-was-recorded)
- [Python API](#python-api)
- [Tests](#tests)

## Why

Before this feature the virtual keys guide listed it as a limitation: "Budget
alerts (soft limits, webhooks) are not sent." A key's owner could poll
`GET /v1/key/info`, but nothing told anyone that a key had used 80 % of its
monthly budget, or that it had just started refusing traffic. Every popular
gateway alerts before the hard stop, because the hard stop is an outage for
whoever holds the key.

## How nexus compares

| Capability | [LiteLLM proxy alerting](https://docs.litellm.ai/docs/proxy/alerting) | [Portkey budget limits](https://portkey.ai/docs/product/ai-gateway/virtual-keys/budget-limits) | [Helicone alerts](https://docs.helicone.ai/features/alerts) | [OpenRouter key limits](https://openrouter.ai/docs/guides/overview/auth/management-api-keys) | nexus (this guide) |
| --- | --- | --- | --- | --- | --- |
| Soft (alert-only) budget | `soft_budget` per key | - | - | - | `soft_budget_usd` per key, below the hard budget |
| Threshold alerts | `threshold_crossed` at fixed 85 % / 95 % | Alert threshold per budget (USD or tokens) | Cost / error-rate thresholds over a time window | - (poll `limit_remaining`) | `alert_thresholds`: 1-10 percentages per key (default 50/80/95) |
| Hard-stop alert | `budget_crossed` | Key expires at the limit | - | - | `budget.exhausted` on the first 402 per window |
| Channels | Slack, Discord, Teams, generic webhook | Email | Email, Slack | - | Generic webhooks (up to 5 URLs) |
| Webhook signatures | No signing scheme documented | n/a | n/a | n/a | [Standard Webhooks](https://www.standardwebhooks.com/) `v1` HMAC-SHA256 |
| Duplicate suppression | In-memory/Redis TTL (`budget_alert_ttl`, 24 h) | Hosted | Hosted | n/a | Durable: once per key, window, and level (SQLite `UNIQUE`), across restarts and workers |
| Retries and delivery log | - | Hosted | Hosted | n/a | Outbox with exponential backoff, final `failed` status, per-key history API |
| Window resets | Per `budget_duration` | Weekly / monthly | Alert window | Daily / weekly / monthly | Per key `budget_duration`, fixed UTC windows; a new window re-arms every alert |
| Test event | `GET /health/services?service=webhook` | - | - | - | `POST /v1/alerts/test` (signed, reports each destination) |
| SSRF protection for targets | - | n/a | n/a | n/a | https only, public addresses only (DNS-time check), no redirects |

What nexus adds: alerts are durable facts rather than cache entries (a restart
or a second worker never repeats one), each webhook is signed so a receiver
can trust it, and the same evaluation runs for every API (Chat Completions,
Responses, Anthropic Messages, streamed or not) because it hooks the point
where spend settles in the ledger.

## Prerequisites

- nexus in `virtual_keys` mode ([Virtual keys guide](VIRTUAL_KEYS_GUIDE.md)):
  `NEXUS_AUTH_MODE=virtual_keys` and a `NEXUS_MASTER_KEY`.
- An HTTPS endpoint that accepts `POST` requests (for local development, the
  receiver below plus two development opt-ins).
- A signing secret in Standard Webhooks format, `whsec_` plus the base64 of 24
  to 64 random bytes:

```bash
python -c "import base64, secrets; print('whsec_' + base64.b64encode(secrets.token_bytes(32)).decode())"
```

## Quickstart with a local receiver

**1. Run a receiver** that verifies each signature (save as `receiver.py`;
standard library only):

```python
import base64, hashlib, hmac, json, os, time
from http.server import BaseHTTPRequestHandler, HTTPServer

SECRET = os.environ["NEXUS_BUDGET_ALERT_WEBHOOK_SECRET"]
KEY = base64.b64decode(SECRET.removeprefix("whsec_"))


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        msg_id, stamp = self.headers["webhook-id"], self.headers["webhook-timestamp"]
        signed = f"{msg_id}.{stamp}.".encode() + body
        expected = base64.b64encode(hmac.new(KEY, signed, hashlib.sha256).digest()).decode()
        valid = any(
            sig.startswith("v1,") and hmac.compare_digest(sig[3:], expected)
            for sig in self.headers["webhook-signature"].split()
        )
        if not valid or abs(time.time() - int(stamp)) > 300:
            self.send_response(401)
            self.end_headers()
            return
        event = json.loads(body)
        print(event["type"], json.dumps(event["data"]))
        self.send_response(204)
        self.end_headers()


HTTPServer(("127.0.0.1", 8787), Receiver).serve_forever()
```

```bash
export NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_...   # from Prerequisites
python receiver.py
```

**2. Start nexus** with alerts on (mock providers, no provider keys needed).
A receiver on `http://127.0.0.1` needs the two development opt-ins; never set
them in production:

```bash
export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY=$(openssl rand -hex 32)
export NEXUS_BUDGET_ALERTS_ENABLED=true
export NEXUS_BUDGET_ALERT_WEBHOOK_URLS='["http://127.0.0.1:8787/hooks/budget"]'
export NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_...   # the receiver's secret
export NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true
PYTHONPATH=src python scripts/serve_mock.py --port 8000
```

**3. Send a signed test event** (the receiver prints `budget.test`):

```bash
curl -s -X POST http://localhost:8000/v1/alerts/test \
  -H "Authorization: Bearer $NEXUS_MASTER_KEY"
```

```json
{"id": "evt_6c341da89a0e8ee5869e05ba", "object": "budget_alert_test", "type": "budget.test",
 "payload": {"id": "evt_6c341da89a0e8ee5869e05ba", "type": "budget.test",
             "timestamp": "2026-12-07T01:21:54.980529Z",
             "data": {"message": "Test event: nexus budget alert webhooks are configured."}},
 "deliveries": [{"destination": "http://127.0.0.1:8787", "destination_id": "dst_df90f278cf8a",
                 "delivered": true, "status_code": 204, "error": null}]}
```

**4. Issue a key** with a soft budget and thresholds, then spend it:

```bash
curl -s http://localhost:8000/v1/keys -H "Authorization: Bearer $NEXUS_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"alias": "search-team", "models": ["gpt-6-luna"], "max_budget_usd": 0.00009,
       "budget_duration": "1d", "soft_budget_usd": 0.000085, "alert_thresholds": [50, 80]}'

for topic in refund shipping privacy returns warranty pricing; do
  curl -s http://localhost:8000/v1/chat/completions -H "Authorization: Bearer <key>" \
    -H "Content-Type: application/json" \
    -d "{\"messages\": [{\"role\": \"user\", \"content\": \"Summarize the $topic policy in one line.\"}], \"max_tokens\": 8}" \
    -o /dev/null -w "%{http_code}\n"
done
```

Each mock answer costs $0.000018, so the third request crosses 50 %, the
fourth 80 %, the fifth the soft budget, and the sixth is a 402 that raises
`budget.exhausted`. The curl loop prints `200` five times and then `402`; the
receiver prints four verified events (abridged):

```text
budget.test {"message": "Test event: nexus budget alert webhooks are configured."}
budget.threshold_crossed {"key": {"id": "vk_4b3935f5c3f06c904ce43990", "alias": "search-team", "key_prefix": "sk-nexus-ZVqJ", ...}, "spend_usd": 5.4e-05, "max_budget_usd": 9e-05, "threshold_percent": 50, ...}
budget.threshold_crossed {..., "spend_usd": 7.2e-05, "max_budget_usd": 9e-05, "threshold_percent": 80, ...}
budget.soft_limit_crossed {..., "spend_usd": 9e-05, "soft_budget_usd": 8.5e-05, "threshold_usd": 8.5e-05, ...}
budget.exhausted {..., "spend_usd": 9e-05, "remaining_usd": 0.0, "reason": "budget_reached"}
```

**5. Read the key's alert history** (newest first):

```bash
curl -s "http://localhost:8000/v1/keys/<key_id>/alerts" -H "Authorization: Bearer $NEXUS_MASTER_KEY"
```

```json
{"object": "list", "total": 4, "limit": 1, "offset": 0, "has_more": true,
 "data": [{"id": "evt_3a614ddad05cd2a1bcf69a5b", "object": "budget_alert",
           "type": "budget.exhausted", "key_id": "vk_4b3935f5c3f06c904ce43990",
           "threshold_percent": null, "spend_usd": 9e-05, "max_budget_usd": 9e-05,
           "soft_budget_usd": 8.5e-05, "window_start": 1796601600, "window_end": 1796688000,
           "created_at": 1796606515, "delivery_status": "delivered",
           "deliveries": [{"destination": "http://127.0.0.1:8787",
                           "destination_id": "dst_df90f278cf8a", "status": "delivered",
                           "attempts": 1, "next_attempt_at": null, "last_status_code": 204,
                           "last_error": null, "delivered_at": 1796606515,
                           "updated_at": 1796606515}],
           "payload": {"id": "evt_3a614ddad05cd2a1bcf69a5b", "type": "budget.exhausted", "...": "..."}}]}
```

`GET /v1/key/info` (with the key itself) now shows the soft budget and, once
every threshold is reached, `next_alert_threshold_percent: null`:

```json
{"soft_budget_usd": 8.5e-05, "alert_thresholds": [50, 80],
 "spend": {"window_start": 1796601600, "resets_at": 1796688000, "spend_usd": 9e-05,
           "remaining_usd": 0.0, "total_spend_usd": 9e-05, "request_count": 5,
           "next_alert_threshold_percent": null, "next_alert_threshold_usd": null}}
```

## Event reference

Every webhook is a `POST` with a compact JSON body following the Standard
Webhooks payload shape (`type`, `timestamp`, `data`) plus the event `id`:

| `type` | When it is recorded | `data.threshold_percent` | `data.threshold_usd` |
| --- | --- | --- | --- |
| `budget.threshold_crossed` | A settled request brings the key's window spend to or above `threshold_percent` of `max_budget_usd` (one event per threshold; one request can cross several) | The percentage | `max_budget_usd * percent / 100` |
| `budget.soft_limit_crossed` | A settled request brings window spend to or above `soft_budget_usd` | `null` | The soft budget |
| `budget.exhausted` | The first request in a window that the key's hard budget refuses with 402, once per `reason`: window spend reached the budget (`budget_reached`, at the key gate), or no allowed model's estimate fits what is left (`insufficient_budget`, in the router; one request with a large `max_tokens` can cause it while `remaining_usd` is still well above zero) | `null` | `max_budget_usd` |
| `budget.test` | `POST /v1/alerts/test` (never recorded) | - | - |

`data` fields of the three budget events:

| Field | Meaning |
| --- | --- |
| `key.id`, `key.alias`, `key.key_prefix`, `key.tenant` | The key's id, alias, non-secret display prefix (`sk-nexus-` plus 4 characters), and tenant. The secret is never included. |
| `window.duration`, `window.start`, `window.end` | The budget window (`null` for lifetime budgets) in ISO 8601 UTC. |
| `spend_usd` | The key's window spend when the alert was recorded. |
| `max_budget_usd`, `remaining_usd` | The hard budget and what is left (never negative). |
| `soft_budget_usd` | The key's soft budget, if any. |
| `threshold_percent`, `threshold_usd` | The level that was crossed (see the table above). |
| `request_id` | The request whose settled cost crossed the level, or that the router refused; `null` when the key gate refused the request before it got an id. |
| `reason` | `budget.exhausted` only: `budget_reached` or `insufficient_budget`. |

A real `budget.threshold_crossed` delivery from the quickstart, headers and
body exactly as sent:

```http
POST /hooks/budget HTTP/1.1
content-type: application/json
user-agent: nexus-llm-router-budget-alerts/1
webhook-id: evt_312cb6babefd70c1c709476d
webhook-timestamp: 1796606515
webhook-signature: v1,X1gsR3stl/3yD8LHha0xeHQsKrU2459vk6/Mzpn5c6Y=

{"id":"evt_312cb6babefd70c1c709476d","type":"budget.threshold_crossed","timestamp":"2026-12-07T01:21:55.085784Z","data":{"key":{"id":"vk_4b3935f5c3f06c904ce43990","alias":"search-team","key_prefix":"sk-nexus-ZVqJ","tenant":null},"window":{"duration":"1d","start":"2026-12-07T00:00:00Z","end":"2026-12-08T00:00:00Z"},"spend_usd":5.4e-05,"max_budget_usd":9e-05,"remaining_usd":3.6e-05,"soft_budget_usd":8.5e-05,"threshold_percent":50,"threshold_usd":4.5e-05,"request_id":"a2f16cf1b55b48a59486350ad9b279ef"}}
```

The `budget.exhausted` body from the same session (pretty-printed here):

```json
{
  "id": "evt_3a614ddad05cd2a1bcf69a5b",
  "type": "budget.exhausted",
  "timestamp": "2026-12-07T01:21:55.116390Z",
  "data": {
    "key": {"id": "vk_4b3935f5c3f06c904ce43990", "alias": "search-team", "key_prefix": "sk-nexus-ZVqJ", "tenant": null},
    "window": {"duration": "1d", "start": "2026-12-07T00:00:00Z", "end": "2026-12-08T00:00:00Z"},
    "spend_usd": 9e-05,
    "max_budget_usd": 9e-05,
    "remaining_usd": 0.0,
    "soft_budget_usd": 8.5e-05,
    "threshold_percent": null,
    "threshold_usd": 9e-05,
    "request_id": null,
    "reason": "budget_reached"
  }
}
```

USD amounts are rounded to 12 decimal places, so float noise such as
`3.600000000000001e-05` never reaches a receiver.

## Verifying signatures

nexus signs every attempt the [Standard Webhooks](https://www.standardwebhooks.com/)
way:

- `webhook-id`: the event id (`evt_...`), the same on every retry: use it to
  de-duplicate.
- `webhook-timestamp`: Unix seconds of *this attempt* (a retry gets a new one).
- `webhook-signature`: `v1,` plus the base64 HMAC-SHA256 of
  `"{webhook-id}.{webhook-timestamp}.{raw body}"`, keyed with the base64-decoded
  part of your `whsec_` secret.

Any Standard Webhooks library verifies it (for example the `standardwebhooks`
packages for Python, JavaScript, Go, Java, Ruby, PHP, Rust, and C#), or a few
lines of standard-library Python:

```python
import base64, hashlib, hmac, json, time


def verify(secret: str, headers: dict[str, str], body: bytes, tolerance: int = 300) -> dict:
    """Return the event if the request was signed with `secret`, else raise ValueError."""
    msg_id, stamp = headers["webhook-id"], headers["webhook-timestamp"]
    if abs(time.time() - int(stamp)) > tolerance:
        raise ValueError("stale or future timestamp")
    key = base64.b64decode(secret.removeprefix("whsec_"))
    expected = base64.b64encode(
        hmac.new(key, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    for signature in headers["webhook-signature"].split():
        version, _, value = signature.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return json.loads(body)
    raise ValueError("invalid signature")
```

Rules that matter: verify the **raw body bytes** (re-serializing parsed JSON
changes them), compare in constant time, reject timestamps outside a few
minutes (replay protection), and de-duplicate by `webhook-id`. The signer
matches the reference vector of the Standard Webhooks libraries
(`tests/test_budget_alerts.py::test_signatures_match_the_standard_webhooks_reference_vector`).

## Delivery semantics

- **Recorded exactly once.** Each alert has a dedupe key made of the key id,
  the budget window (start and end), the event type, the level (threshold
  percentage, `soft`, or `exhausted` plus its reason), and the revision of the
  budget it is measured against. It is `UNIQUE` in SQLite, and recording an alert and queueing its deliveries is
  one immediate transaction, so concurrent requests, several uvicorn workers
  sharing `NEXUS_VIRTUAL_KEYS_PATH`, and restarts never record an alert twice
  or lose one that was recorded.
- **Cumulative, so nothing is skipped.** Evaluation compares the key's window
  spend with every level, so a request that crosses 50 % and 80 % at once
  records both, and a level missed because of a crash, a full evaluation
  queue, or a deferred ledger write is recorded by the key's next settled
  request or, without one, by **reconciliation**: every minute (and two days
  back after a start) the evaluator re-evaluates keys with recent spend from
  the durable ledger, at their last settlement and at the end of a window that
  has just closed. Such alerts carry `request_id: null`. A refusal is not in
  the ledger, so a lost `budget.exhausted` is raised by the key's next refusal.
- **Re-armed by a new window or a new budget.** The next budget window starts
  every level from zero, and so does a new window length (`1h` to `1d`).
  Every change of `max_budget_usd` (or `soft_budget_usd`) bumps that budget's
  revision and re-arms the levels measured against it, even a change back to
  an earlier amount, so a top-up of a lifetime budget alerts again at the new
  amounts; changing metadata, models, or limits does not.
- **Off the request path.** A settled request (or a 402) only reads the key
  (one primary-key lookup, so the budget, thresholds, and revisions in force
  at that moment apply) and queues an evaluation stamped with the ledger row's
  own timestamp; a worker thread evaluates it against the spend from the
  window start through that row, so a window reset in between, spend from a
  later window, or a later settlement's crossing never lands on the wrong
  window or request, and SQLite lock waits or audit writes never delay a
  request. Keys that cannot cross any level, and keys whose possible alerts
  for the window are all recorded, skip the ledger read. Errors (including a
  queue or thread that is unavailable) are logged
  (`budget_alert_evaluation_failed`, `budget_alert_queue_full`,
  `budget_alert_queue_unavailable`), never raised.
- **Delivered at least once, in the background.** New alerts go to an outbox
  table (one row per alert and destination) that a background thread in each
  gateway process drains.
- **Leases.** A dispatcher leases each delivery right before its attempt, so
  two processes never send the same attempt; the lease (`3 x timeout + 30 s`)
  carries a token, and only its holder can record the outcome. An attempt
  spends at most the timeout on DNS and twice the timeout on connecting and
  the answer (a receiver that trickles its response is abandoned at that
  deadline), so it ends before its lease. If a process dies mid-attempt, the
  lease expires, another process retries, and a late result is ignored.
  Receivers should therefore de-duplicate by `webhook-id`.
- **Own destinations only.** A dispatcher claims only deliveries to the URLs
  it is configured with. During a rolling change of
  `NEXUS_BUDGET_ALERT_WEBHOOK_URLS`, workers that already have a new URL
  deliver to it; a delivery to a URL no worker has any more is failed as
  removed once it has been idle for an hour.
- **Retries with exponential backoff.** A non-2xx answer (redirects
  included), a timeout, or a connection or DNS error schedules the next attempt
  `NEXUS_BUDGET_ALERT_RETRY_BASE_SECONDS * 2^(attempt-1)` later, capped at
  `NEXUS_BUDGET_ALERT_RETRY_MAX_SECONDS`. With the defaults (5 s base, 8
  attempts) the waits are 5, 10, 20, 40, 80, 160, and 320 s: about 10.5 minutes
  from the first attempt to the last. After `NEXUS_BUDGET_ALERT_MAX_ATTEMPTS`
  attempts the delivery is **`failed`** for good and keeps its last status code
  and error in the history.
- **Failures that are never retried:** a target refused by the SSRF guard
  (for example a host that now resolves to a private address) and a host
  name that cannot be encoded for DNS are marked `failed` without a request,
  and so is a delivery whose URL was removed from
  `NEXUS_BUDGET_ALERT_WEBHOOK_URLS` (also when no URL is left), after the
  one-hour grace above. An unexpected error in one attempt is a retryable
  failure and never blocks the other deliveries. When connecting to one
  checked address fails, the attempt tries the next one (up to three).
- **Restarts.** Pending deliveries survive in SQLite; the dispatcher starts
  with the app and sends what is due. Stopping the app stops the dispatcher;
  nothing is lost.
- **Order.** Deliveries go out in the order they became due, so a receiver
  normally sees 50 % before 80 %, but retries can reorder events: use
  `data.spend_usd` and `timestamp`, not arrival order.
- **Alert status.** The history's `delivery_status` is `failed` if any
  destination failed, else `pending` while any is pending, `delivered` when
  all are delivered, and `not_sent` when no destination was configured.

## API reference

All endpoints below except `GET /v1/key/info` need the **master key**
(`Authorization: Bearer <NEXUS_MASTER_KEY>` or `x-api-key`) and answer errors
in the OpenAI envelope used by `/v1/keys`: 401 `invalid_api_key` without a
valid key, 403 `permission_denied` for a virtual key, 400 for invalid values
(`param` names the field).

### Key fields (`POST /v1/keys`, `PATCH /v1/keys/{key_id}`)

| Field | Type | Default | Rules |
| --- | --- | --- | --- |
| `soft_budget_usd` | number or `null` | `null` (none) | `> 0` and below `max_budget_usd` when the key has one (400 `soft_budget_usd` otherwise, also when a `PATCH` lowers `max_budget_usd` under it). Alert-only: never refuses a request. Allowed without a hard budget. |
| `alert_thresholds` | list of integers or `null` | `null`: the gateway default (`NEXUS_BUDGET_ALERT_DEFAULT_THRESHOLDS`, 50/80/95) | 0-10 unique whole percentages from 1 to 100, stored sorted; `[]` turns threshold alerts off for the key; `PATCH` with `null` restores the default. Thresholds need a finite, positive `max_budget_usd`. |

Key objects (`/v1/keys`, `/v1/key/info`) show `soft_budget_usd`, the
*effective* `alert_thresholds`, and in `spend`:

| Field | Meaning |
| --- | --- |
| `next_alert_threshold_percent` | The lowest threshold the window spend has not reached yet; `null` without a hard budget or once all are reached. |
| `next_alert_threshold_usd` | Its USD amount. |

Existing key stores gain the two nullable columns on start-up (`ALTER TABLE`);
keys created before keep `null` (no soft budget, default thresholds).

### `GET /v1/keys/{key_id}/alerts`

Lists a key's recorded alerts, newest first, with each destination's delivery
state. Works for revoked keys and while alerts are switched off (the history
stays readable).

| Query parameter | Default | Rules |
| --- | --- | --- |
| `limit` | 20 | 1-100 |
| `offset` | 0 | `>= 0` |
| `type` | all | `budget.threshold_crossed`, `budget.soft_limit_crossed`, or `budget.exhausted` |

Each `budget_alert` object has `id`, `type`, `key_id`, `threshold_percent`,
`spend_usd`, `max_budget_usd`, `soft_budget_usd`, `window_start`,
`window_end`, `created_at` (Unix seconds), `delivery_status`, `payload` (the
exact webhook body), and `deliveries[]` with `destination` (the URL's origin
only: paths can carry tokens), `destination_id` (`dst_` plus 12 hex
characters of the URL's SHA-256, to tell destinations on one host apart),
`status` (`pending`, `delivered`, `failed`), `attempts`, `next_attempt_at`,
`last_status_code`, `last_error`, `delivered_at`, and `updated_at`.

Errors: 404 `key_not_found` for an unknown key id; 400 for an invalid `limit`,
`offset`, or `type`.

### `POST /v1/alerts/test`

Sends one signed `budget.test` event to every configured destination, right
now, once (no retries, nothing recorded), and returns each outcome:
`deliveries[]` with `destination`, `destination_id`, `delivered`,
`status_code`, and `error`. Use it to check a receiver before real alerts
depend on it. Errors: 400 `budget_alerts_not_configured` when alerts are off
or no webhook URL is configured.

### Error codes

| Status | `code` | When |
| --- | --- | --- |
| 400 | `invalid_value` (`param`: `soft_budget_usd` or `alert_thresholds`) | Invalid key fields |
| 400 | `budget_alerts_not_configured` | `POST /v1/alerts/test` without alerts or destinations |
| 401 | `invalid_api_key` | Missing or unknown credential |
| 403 | `permission_denied` | A virtual key calling an admin endpoint |
| 404 | `key_not_found` | Unknown `key_id` |

## Configuration

Alerts are **off by default**: with the defaults nexus evaluates, records, and
sends nothing, and every request behaves as before.

| Variable | Default | Meaning |
| --- | --- | --- |
| `NEXUS_BUDGET_ALERTS_ENABLED` | `false` | Evaluate and record budget alerts (and deliver them when URLs are set). |
| `NEXUS_BUDGET_ALERT_WEBHOOK_URLS` | `[]` | JSON list of up to 5 destination URLs. Empty: alerts are recorded (history, audit log, metrics) but not sent. |
| `NEXUS_BUDGET_ALERT_WEBHOOK_SECRET` | unset | `whsec_` plus the base64 of 24-64 random bytes. Required when a URL is set; never logged or returned. |
| `NEXUS_BUDGET_ALERT_DEFAULT_THRESHOLDS` | `[50,80,95]` | Thresholds of keys without their own `alert_thresholds`. |
| `NEXUS_BUDGET_ALERT_TIMEOUT_SECONDS` | `5` | Per-attempt timeout (0-60): the DNS lookup gets at most this, connecting and the answer together twice this. |
| `NEXUS_BUDGET_ALERT_MAX_ATTEMPTS` | `8` | Attempts per destination before `failed` (1-20). |
| `NEXUS_BUDGET_ALERT_RETRY_BASE_SECONDS` | `5` | Wait after the first failed attempt; doubles after each further failure. |
| `NEXUS_BUDGET_ALERT_RETRY_MAX_SECONDS` | `3600` | Longest wait between attempts (at least the base). |
| `NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP` | `false` | Development only: accept `http://` URLs. |
| `NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS` | `false` | Development only: accept loopback, private, link-local, and other non-public targets. |

Invalid values stop nexus at start-up with a message that never contains the
secret: a URL without a secret, a malformed secret, a non-https or non-public
URL without the opt-ins, a repeated URL, invalid default thresholds, or a
maximum retry delay below the base. Alerts are recorded in the virtual-key
database (`NEXUS_VIRTUAL_KEYS_PATH`), so every worker that shares it shares
the history and the outbox. Setting URLs while `NEXUS_BUDGET_ALERTS_ENABLED`
is false logs `budget_alert_webhooks_unused` at start-up.

## How it interacts with existing features

- **Budgets and windows:** thresholds are percentages of `max_budget_usd`
  over the key's `budget_duration` window (fixed UTC windows: `1d` starts at
  00:00 UTC, `1mo` on the 1st); lifetime budgets have one window. See
  [Budgets and windows](VIRTUAL_KEYS_GUIDE.md#budgets-and-windows).
- **The 402s:** `budget.exhausted` covers both key-budget refusals: the key
  gate's (window spend already reached the budget) and the router's (no
  allowed model's estimate fits what is left). A 402 from the global
  `NEXUS_BUDGET_CAP_USD` guardrail alone is not a key alert.
- **Spend ledger:** evaluation reads the same ledger rows `/v1/key/info`
  shows. A ledger write that failed (and is retried by the key gate) is
  counted by the next evaluation after it lands.
- **Every API and streaming:** Chat Completions, Responses, and Anthropic
  Messages requests, streamed or not, settle through the router, so all of
  them raise alerts. Response-cache hits cost nothing and raise none.
- **Master key:** requests made with the master key have no key budget and
  raise no alerts.
- **Revoked or blocked keys** keep their history; they cannot spend, so they
  raise no new alerts.
- **Audit log:** each recorded alert appends one line with
  `"record_type": "budget_alert"` to `NEXUS_AUDIT_LOG_PATH` (event id, type,
  key id, tenant, level, spend, budgets, window, request id, number of
  destinations). Routing records have no `record_type`.

## Safety

- **Secret handling:** the signing secret is a `SecretStr`: it is never
  logged, never returned by an endpoint, never part of an error message or of
  the `WebhookConfig` repr, and is only used as an HMAC key; receivers compare signatures in constant time
  (`hmac.compare_digest`). Use one secret per gateway and store it like any
  credential. To rotate it, let receivers accept both the old and the new
  secret, change `NEXUS_BUDGET_ALERT_WEBHOOK_SECRET`, and restart: every
  attempt, retries included, is signed with the secret configured when it is
  sent.
- **No key secrets in alerts:** payloads, history, logs, and audit lines carry
  the key id, alias, tenant, and the non-secret `sk-nexus-XXXX` prefix only.
- **SSRF guard:** webhook URLs must be `https`, must not carry credentials,
  and must not name loopback, private (RFC 1918 / unique-local), link-local
  (including `169.254.169.254` cloud metadata), shared, reserved, or multicast
  addresses (IPv6 site-local and reserved space included; IPv4-mapped and
  NAT64 `64:ff9b::/96` addresses are judged by the IPv4 address they carry)
  or `localhost`, and host names must be valid DNS names. Before
  every attempt the host is resolved (within the attempt timeout) and refused
  if *any* address is non-public; the attempt then connects to the checked
  address itself, with the `Host` header and TLS SNI (the name the certificate
  is verified against, in its ASCII IDNA form) kept, so a DNS answer that
  changes after the check cannot redirect it. At most eight DNS lookups or
  abandoned attempts may be outstanding; beyond that an attempt fails at once
  and is retried later. Environment proxies (`HTTPS_PROXY`, ...) are ignored,
  because a proxy would resolve and connect on its own, and redirects are
  never followed. The two development opt-ins lift these checks (and the
  address pinning) and must stay off in production.
- **URLs are stored:** the outbox keeps each destination URL in the key
  database (the API and logs show only its origin, and httpx's request log
  line, which prints full URLs, is dropped for webhook attempts). Prefer URLs without
  embedded tokens: the signature already authenticates nexus.
- **Response bodies are never read**, so a hostile receiver cannot push data
  into the gateway; error text kept per attempt is at most 300 characters.

## Observability

- Prometheus: `budget_alerts_total{type}` (alerts recorded) and
  `budget_alert_deliveries_total{outcome}` (`delivered`, `retry_scheduled`,
  `failed`) on `GET /metrics`. Key ids are deliberately not labels.
- Structured logs: `budget_alert_emitted`, `budget_alert_delivery` (origin,
  attempt, status, status code, error), `budget_alert_test_sent`,
  `budget_alert_evaluation_failed`, `budget_alert_queue_full`,
  `budget_alert_queue_unavailable`, `budget_alert_reconciled`,
  `budget_alert_reconcile_failed`, `budget_alert_dispatch_failed`,
  `budget_alert_delivery_lease_lost`, `budget_alerts_without_virtual_keys`,
  and `budget_alert_webhooks_unused`.
- Alert on `budget_alert_deliveries_total{outcome="failed"}`: a receiver has
  been down for the whole retry schedule.

## Limitations and roadmap

- **`budget.projected_exhaustion`** (LiteLLM's `projected_limit_exceeded`) is
  not sent: nexus forecasts per-request cost, not a key's spend rate.
- **Destinations are gateway-wide:** every key's alerts go to every URL;
  per-key or per-tenant routing and Slack / Teams / email formatting are not
  built in (point a URL at a small relay for those).
- **One signing secret** for all destinations, and no asymmetric (`v2a`,
  ed25519) signatures yet.
- **`Retry-After` is not honoured**; the backoff schedule applies.
- **At-least-once delivery:** a lease that expires mid-attempt, or an
  abandoned attempt that still reaches the receiver, can send an event twice;
  de-duplicate by `webhook-id`.
- **Durability of queued evaluations:** settlements are recovered from the
  ledger by reconciliation, but refusals are not in the ledger: a
  `budget.exhausted` whose evaluation is lost in a crash or a full queue is
  raised by the key's next refusal, not by reconciliation. Reconciliation
  looks two days back after a start.
- **Token budgets** and alerts on other signals (error rates, latency) are out
  of scope.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| nexus exits at start-up with `NEXUS_BUDGET_ALERT_WEBHOOK_SECRET is required ...` | A URL is set without a secret; generate one (see [Prerequisites](#prerequisites)). |
| Start-up error `webhook URLs must use https` or `... non-public address` | A local receiver needs `NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true` and `NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true` (development only). |
| No alerts at all | `NEXUS_BUDGET_ALERTS_ENABLED` is not `true` (look for `budget_alert_webhooks_unused`), the key has no `max_budget_usd` (thresholds need one), or its `alert_thresholds` is `[]`. |
| Alerts in the history but `delivery_status: pending` | The receiver fails; read `deliveries[].last_status_code` / `last_error`, fix it, and wait for the next attempt (`next_attempt_at`). |
| `failed` with `... non-public address` | The host resolved to a private address at delivery time (SSRF guard). |
| `failed` with `destination is no longer in NEXUS_BUDGET_ALERT_WEBHOOK_URLS` | The URL was removed from the settings while the alert was queued. |
| The receiver rejects every signature | It re-serialized the JSON body, uses the wrong secret, or did not base64-decode the part after `whsec_`. Verify the raw bytes. |
| Duplicate events at the receiver | A retry after a timeout or an expired lease: de-duplicate by `webhook-id`. |
| An alert I expected after raising the budget mid-window | Alerts re-arm for the new budget only when the spend reaches the new levels. |

## FAQ

**Does an alert ever block or slow a request?** No. The request only queues an
evaluation; a worker thread evaluates it and another thread delivers the
webhooks. If either fails, the request has already succeeded and
`budget_alert_evaluation_failed` or a delivery warning is logged.

**Can a key see its own alerts?** It sees its soft budget, thresholds, and
next threshold in `GET /v1/key/info`; the alert history is master-key only.

**Why is 100 % not a default threshold?** `budget.exhausted` reports the hard
stop, and the router's per-request estimate usually refuses the last request
before window spend reaches exactly 100 %. Add `100` to a key's
`alert_thresholds` if you want it.

**What if two workers settle the same key at the same instant?** Both evaluate;
the `UNIQUE` dedupe key lets exactly one record each alert.

**Why can a window have two `budget.exhausted` alerts?** It is recorded once
per reason. A single request whose estimate does not fit what is left (for
example a large `max_tokens`) is refused with `insufficient_budget` while the
key may still have budget; if the key later spends the rest, the first refusal
with `budget_reached` is still reported. Check `reason` and `remaining_usd`.

**Can I replay a failed delivery?** Not through the API yet; the history keeps
the exact payload, so a receiver can reconcile from `GET /v1/keys/{key_id}/alerts`.

## How the demo was recorded

The GIF is the printed transcript of a real session, rendered with the shared
helpers in `scripts/create_demo_gif.py` (the key secret is masked; the
webhook secret below is a public, demo-only value):

```bash
export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY=sk-master-demo-0123456789abcdef
export NEXUS_KEY_HASH_PEPPER=demo-pepper-0123456789abcdef
export NEXUS_BUDGET_ALERTS_ENABLED=true
export NEXUS_BUDGET_ALERT_WEBHOOK_URLS='["http://127.0.0.1:18787/hooks/budget"]'
export NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_ZGVtby1zaWduaW5nLXNlY3JldC0wMTIzNDU2Nzg5YWI=
export NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true
PYTHONPATH=src python scripts/serve_mock.py --port 18766 &
PYTHONPATH=src python scripts/budget_alerts_demo.py --base-url http://127.0.0.1:18766 --receiver-port 18787 --gif assets/demo/budget-alerts.gif
```

```text
# 1) the admin checks the webhook: a signed budget.test event
POST /v1/alerts/test  -> 200  delivered=1/1  destination=http://127.0.0.1:18787
  receiver: budget.test  webhook-id=evt_74eb358e819bd93de83a3060  webhook-signature v1 verified
# 2) a key with a $0.00009/day budget, a $0.000085 soft budget, alerts at 50/80 %
POST /v1/keys  -> 200  id=vk_4cbbf8189947bf2cc435a04e  key=sk-nexus-r1bh... (shown once)
  soft_budget_usd=$0.000085  alert_thresholds=[50, 80]  next_alert_threshold_percent=50
# 3) the team spends; signed alerts reach the receiver as levels are crossed
chat  -> 200  spent=$0.000018 (20% of the budget)
chat  -> 200  spent=$0.000036 (40% of the budget)
chat  -> 200  spent=$0.000054 (60% of the budget)
  receiver: threshold_crossed 50%  spend=$0.000054 of $0.000090  key=sk-nexus-r1bh  verified
chat  -> 200  spent=$0.000072 (80% of the budget)
  receiver: threshold_crossed 80%  spend=$0.000072 of $0.000090  key=sk-nexus-r1bh  verified
chat  -> 200  spent=$0.000090 (100% of the budget)
  receiver: soft_limit_crossed soft $0.000085  spend=$0.000090 of $0.000090  key=sk-nexus-r1bh  verified
chat  -> 402  API key budget exhausted: $0.000090 of $0.000090 spent in the budget window that resets at 2026-12-08T00:00:00Z.
  receiver: exhausted budget_reached  spend=$0.000090 of $0.000090  key=sk-nexus-r1bh  verified
# 4) GET /v1/keys/{id}/alerts: each alert once, with its delivery status
threshold_crossed   50%  delivered  attempts=1  HTTP 204  evt_1b4ec9a5d0712ef65f0570cf
threshold_crossed   80%  delivered  attempts=1  HTTP 204  evt_955ad7abf2a05f397484d480
soft_limit_crossed       delivered  attempts=1  HTTP 204  evt_fbefcb2d09ea80bbf6c3ae50
exhausted                delivered  attempts=1  HTTP 204  evt_00b935253d39ab64ce7ac625
total=4  receiver rejected=0
# 5) GET /v1/key/info: the key sees its soft budget and next threshold
soft_budget_usd=$0.000085  alert_thresholds=[50, 80]  next_alert_threshold_percent=None  remaining=$0.000000
```

## Python API

```python
from safety.alert_webhooks import WebhookConfig, parse_webhook_secret
from safety.budget_alerts import BudgetAlertService, BudgetAlertStore, WebhookDispatcher
from safety.spend_ledger import SpendLedger
from safety.virtual_keys import VirtualKeyStore

keys = VirtualKeyStore("migrations/virtual-keys.sqlite3")
store = BudgetAlertStore("migrations/virtual-keys.sqlite3")  # same database as the keys
config = WebhookConfig(
    urls=("https://alerts.example.com/nexus",),
    secret=parse_webhook_secret("whsec_..."),
)
service = BudgetAlertService(
    store=store,
    keys=keys,
    ledger=SpendLedger("migrations/spend-ledger.sqlite3"),
    config=config,
    dispatcher=WebhookDispatcher(store, config),
)
_, key = keys.create(max_budget_usd=50.0, budget_duration="1mo",
                     soft_budget_usd=40.0, alert_thresholds=[50, 90])
service.start()                               # evaluator and dispatcher threads
service.key_spend_settled(key.key_id, "req")  # what the router calls; returns at once
service.flush()                               # wait for queued evaluations
recorded = service.evaluate(key)              # or evaluate synchronously
alerts, total = service.history(key.key_id)   # newest first, with deliveries
service.close()
```

`NexusRouter(..., key_spend_listener=service)` wires the service into routing
(`api.main` does this when `NEXUS_BUDGET_ALERTS_ENABLED` is true, and starts and
closes it with the app), and `KeyGate(..., alerts=service)` reports the gate's
402s.

## Tests

- `tests/test_budget_alerts.py`: threshold math (several levels in one
  request, float rounding, soft-only keys), key-field validation, exactly-once
  recording per window (including a new window, lifetime budgets, budget
  changes, a store re-open, and eight concurrent gateways), payloads without
  secrets, the Standard Webhooks reference vector and an independent verifier,
  retries with exponential backoff to a final `failed`, transport errors,
  redirects, removed destinations, leases, the SSRF guard (URL and DNS time),
  settings validation, and the background thread.
- Review-round regression tests (`tests/test_budget_alerts.py`, "Review
  findings"): settlement never waits for evaluation, connections go to the
  checked address and ignore environment proxies, malformed hosts and resolver
  encoding errors, one failing delivery never blocks others, stale attempts
  cannot overwrite newer results, per-delivery leases, strict default
  thresholds, bounded DNS lookups, queued deliveries after every URL is
  removed, refusals and spend attributed to the right window, keys that cannot
  alert skip the ledger, and window-length and budget changes re-arm alerts.
- Post-merge regression tests (`tests/test_budget_alerts.py`, "Post-merge
  review findings", and `test_the_router_reports_the_ledger_record_time`):
  site-local, reserved, and NAT64-wrapped private IPv6 targets, IDNA Host and
  SNI, the next address after a connection failure, the overall attempt
  deadline, bounded DNS lookups, per-destination test-event timestamps,
  destination ownership during rolling updates, the gate's window bounds,
  evaluation through the settling ledger row with the key in force then,
  skipping the ledger once every alert is recorded, a failed evaluator start,
  and reconciliation.
- `tests/test_budget_alerts_api.py`: off by default, the key fields through
  `/v1/keys` and `/v1/key/info`, 400s naming the parameter, settlement on
  streamed and non-streamed requests, both 402 paths, the master key and
  unbudgeted keys, a failing alert store that never fails a request, admin
  auth (401 / 403 / 404), history paging and filtering, and the signed test
  event.
