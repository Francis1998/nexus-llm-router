# Failover-Priority Routing Guide

Use `failover-priority` when you want to pick the primary by preference rather
than cost or quality. If Claude answers a request you expected GPT to serve,
the [offline failover drill](#offline-failover-drill) shows how to tell whether
GPT failed on this request or the router already knew to skip it.

## Quick start

```bash
export NEXUS_DEFAULT_STRATEGY=failover-priority
export NEXUS_FAILOVER_PRIORITY='["gpt-6.3-astra","claude-opus-5-5","gemini-4-carbon","kimi-k3.1-pro"]'
```

Or per request:

```http
X-Router-Strategy: failover-priority
```

The header selects the strategy, not the list. When building the strategy, the
router resolves [former catalog IDs](../../CONFIGURATION.md#former-catalog-models)
and removes duplicates. It ignores unknown IDs, but rejects an empty list or
one with no catalog matches.

**Priority controls selection, not every retry.** The strategy picks the first
model whose provider circuit permits a call. It takes up to three other models
in list order, including ones on open circuits. The engine can reorder these
backups using the [fallback scoreboard](FALLBACK_SCOREBOARD_GUIDE.md#engine-wiring)
and checks each circuit before dispatch. If all circuits are open, the decision
still names the first model, but that does not authorize a call.

## Offline failover drill

Run from the repository root in a Bash shell with the
[development environment](../../CONTRIBUTING.md#development-setup) active
(Python 3.11+). This runs the non-streaming router with four mock adapters,
no server or API keys. The command ignores your shell's routing settings and
`.env`, and keeps audit and spend data in a temporary directory. It advances
the circuit breaker's clock without waiting a minute.

```bash
env -i PATH="$PATH" PYTHONPATH="$PWD/src" NEXUS_DEFAULT_STRATEGY=failover-priority python - <<'PY'
import asyncio
from contextlib import chdir
from tempfile import TemporaryDirectory
from unittest.mock import patch

from structlog.testing import capture_logs

from adapters.base import ProviderError
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from router.config import RouterSettings
from router.engine import NexusRouter
from router.schemas import ChatMessage, RouterRequest


def send(phase: str) -> None:
    request = RouterRequest(request_id=phase, messages=[ChatMessage(content="ping")])
    with capture_logs() as events:
        reply = asyncio.run(router.complete(request))
    selected = next(e["model"] for e in events if e["event"] == "routing_decision")
    print(phase, selected, reply.model_used, router.provider_routable("openai"))


with TemporaryDirectory() as tmp, chdir(tmp), patch("safety.circuit_breaker.time") as clock:
    clock.monotonic.return_value = 0
    providers = ("openai", "anthropic", "google", "moonshot")
    adapters = {p: MockProviderAdapter(p) for p in providers}
    router = NexusRouter(RouterSettings(), AdapterRegistry(adapters))
    print("phase selected served openai_routable_after")
    send("baseline")
    outage = ProviderError("simulated outage", status_code=503)
    with patch.object(adapters["openai"], "complete", side_effect=outage):
        for n in range(1, 4):
            send(f"fault-{n}")
    for seconds in (59, 60):
        clock.monotonic.return_value = seconds
        send(f"+{seconds}s")
PY
```

Expected output with the built-in list:

```text
phase selected served openai_routable_after
baseline gpt-6.3-astra gpt-6.3-astra True
fault-1 gpt-6.3-astra claude-opus-5-5 True
fault-2 gpt-6.3-astra claude-opus-5-5 True
fault-3 gpt-6.3-astra claude-opus-5-5 False
+59s claude-opus-5-5 claude-opus-5-5 False
+60s gpt-6.3-astra gpt-6.3-astra True
```

The third consecutive failure opens the OpenAI circuit. The mock is healthy
again at **+59s**, but Claude is now the primary, not a retry. At **+60s** the
next request can try OpenAI again. Look for the successful GPT response, not
just `True`: eligibility alone does not prove recovery.

## Troubleshooting a deployment

- **Unexpected primary:** Compare the effective list with the IDs in
  [`GET /v1/models`](MODELS_API_GUIDE.md). Restore the last working list and
  restart with it if an intended backup was dropped. Two models on one provider
  share a circuit; switching models there does not isolate an outage.
- **No fallback:** A provider rejection of the request itself (400, 413 or
  422) stops the chain without opening the circuit. Correct the payload rather
  than retrying it on another provider.
- **All circuits open:** Non-streaming chat returns 503 if every candidate is
  skipped for an open circuit. Match `routing_decision` to `provider_attempt_skipped`
  by `request_id`, then look for earlier `provider_attempt_failed` events for
  that provider on the same router instance. Address the underlying error and
  allow the 60-second window to elapse before trying again.

## Model availability

As of 2026-12-19, the [default list](../../src/router/config.py) uses
[GPT-6.3 Astra](https://developers.openai.com/api/docs/models),
[Claude Opus 5.5](https://platform.claude.com/docs/en/models/overview),
[Gemini 4 Carbon](https://ai.google.dev/gemini-api/docs/models) and
[Kimi K3.1 Pro](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md).
[Gemini 4 Neon](https://aistudio.google.com/docs/models/gemini-4-neon) is in the
catalog but not in that list. The [Anthropic adapter](../../src/adapters/anthropic.py)
prices Claude Fable 5.2 (`claude-fable-5-2`), but it needs a custom catalog
entry before it can serve as a backup. This drill does not verify provider access.

## Demo

![Failover-priority routing demo](../../assets/failover-priority.gif)
