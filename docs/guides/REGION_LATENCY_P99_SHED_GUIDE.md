# Region-Latency-P99-Shed Routing Guide

![Region latency p99 shed flow](../../assets/region-latency-p99-shed.gif)

Use the `region-latency-p99-shed` strategy when regional providers with hot
tail latency should be shed before quality ranking concentrates traffic on
them.

## When to use it

- GPT-6 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro traffic needs
  region affinity plus a soft p99 tail-latency gate.
- You already record provider latency in shared `LatencyStats`.
- Operators want a threshold
  (`NEXUS_REGION_LATENCY_P99_MS`, default `3000`) that is stricter on the
  tail than p95 SLO shedding alone.

## How it works

1. Filter to domain-eligible catalog candidates.
2. Prefer candidates whose `supported_regions` include the request region
   (default `global`); if none match, keep the full eligible set.
3. Compute provider p99 via `LatencyStats.p99(provider)`. Providers with no
   observations are treated as 0ms for cold starts.
4. Among providers under the p99 threshold, select the highest-quality model.
5. If every regional provider is over threshold, select the lowest p99, then
   highest quality.

## Quick start

```bash
export NEXUS_DEFAULT_STRATEGY=region-latency-p99-shed
export NEXUS_REGION_LATENCY_P99_MS=3000
```

Or per request:

```http
X-Router-Strategy: region-latency-p99-shed
```

Optional request region:

```json
{ "region": "eu" }
```

> **HTTP note:** the request region is `RouterRequest.region`. `POST /v1/chat/completions`,
> `/v1/responses`, and `/v1/messages` do not accept or forward a `region` yet, so over
> HTTP this strategy routes for `global`. Set `region` on `RouterRequest` when embedding
> `NexusRouter`, as the demo does (`scripts/render_strategy_demos.py`).

## Tuning notes

- Lower the threshold (for example `1500`) when regional SLOs are tight.
- Raise the threshold (for example `5000`) when transient tail spikes are
  common and preserving regional residency matters more.
- Pair with `latency-slo-shed` for p95 shedding, or `multi-region-latency-hedge`
  when secondary-region hedging is preferred.

## Suggested repo metadata

- **Description:** Multi-provider LLM router with pluggable strategies, safety
  guardrails, and GPT-6 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro catalog.
- **Topics:** `llm-router`, `litellm`, `openai`, `anthropic`, `gemini`, `routing`, `python`
