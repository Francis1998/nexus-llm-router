# Configuration

Nexus uses `pydantic-settings`. Application settings use the `NEXUS_` prefix. Provider settings use provider-native environment names.

No configuration is needed for the [support desk demo](docs/guides/SUPPORT_DESK_DEMO.md).
It uses a new directory for its stores, its own `$0.00105` per-user budget, and
mock adapters for every provider. Normal `uvicorn api.main:app` startup loads the
live adapters instead; an empty key in `.env.example` means **not configured**,
not "use a mock". `/health` checks key presence, not upstream connectivity.

## Core Settings

```dotenv
NEXUS_ENVIRONMENT=development
NEXUS_DEFAULT_STRATEGY=rule-based
NEXUS_AUDIT_LOG_PATH=migrations/audit-log.jsonl
NEXUS_SPEND_LEDGER_PATH=migrations/spend-ledger.sqlite3
NEXUS_BUDGET_CAP_USD=25.0
NEXUS_RATE_LIMIT_CAPACITY=120
NEXUS_RATE_LIMIT_REFILL_PER_SECOND=2.0
NEXUS_ENABLE_PII_SCRUBBING=false
NEXUS_QUALITY_FLOOR=0.72
NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS=512
NEXUS_CONCURRENCY_CAP=8
NEXUS_TOKEN_BUCKET_CAPACITY=10
NEXUS_TOKEN_BUCKET_REFILL_PER_SEC=1.0
NEXUS_TIER_FRONTIER_RPM=30
NEXUS_TIER_MID_RPM=60
NEXUS_TIER_ECONOMY_RPM=120
NEXUS_TOKEN_RPM_CEILING=100000
NEXUS_TENANT_BUDGET_CASCADE_SOFT=10.0
NEXUS_TENANT_BUDGET_CASCADE_HARD=12.5
```

`POST /v1/chat/completions` accepts `max_completion_tokens` or legacy
`max_tokens` (default **512**, minimum **1**). Send only one; sending both
returns HTTP 422. The same limit is used for the routing estimate, budget
check, adapter call and response-cache key. The Responses API calls its limit
`max_output_tokens`; Anthropic Messages requires `max_tokens`.

## Provider Credentials

```dotenv
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
GOOGLE_API_KEY=
MOONSHOT_API_KEY=
MOONSHOT_BASE_URL=https://api.moonshot.ai/v1
REQUEST_TIMEOUT_SECONDS=30
```

## A/B Routing Settings

The `ab` strategy assigns a stable bucket from the request ID and compares two configured model arms without changing application code.

```dotenv
NEXUS_AB_MODEL_A=gpt-6-luna
NEXUS_AB_MODEL_B=claude-haiku-5-5
NEXUS_AB_MODEL_A_WEIGHT=0.5
```

Use `gpt-6.3-astra`, `claude-opus-5-5`, `gemini-4-carbon`, or `kimi-k3.1-pro` for higher-quality evaluation arms when the experiment budget allows it.

## Weighted-Blend Routing Settings

The `weighted-blend` strategy selects the model that maximizes a tunable
composite of normalized quality, cost, and rolling p95 latency (cost and latency
are min-max inverted, so cheaper and faster candidates score higher). Weights are
normalized to sum to one, so only their ratios matter; all-zero weights fall back
to pure quality.

```dotenv
NEXUS_BLEND_QUALITY_WEIGHT=0.5
NEXUS_BLEND_COST_WEIGHT=0.3
NEXUS_BLEND_LATENCY_WEIGHT=0.2
```

## Budget-Aware Routing Settings

The `budget-aware` strategy is the dual of `cost-optimal`: instead of minimizing
cost subject to a quality floor, it maximizes quality subject to a hard
per-request cost ceiling. It selects the highest-quality domain-eligible model
whose estimated request cost stays within `NEXUS_REQUEST_COST_CEILING_USD`, and
falls back to the cheapest eligible model when nothing fits the ceiling.

```dotenv
NEXUS_REQUEST_COST_CEILING_USD=0.05
```

## Provider-Family Cost-Ceiling Routing Settings

The `provider-family-cost-ceiling` strategy applies OpenRouter/LiteLLM-style
spend ceilings per provider family (`openai`, `anthropic`, `google`,
`moonshot`). It selects the highest-quality domain-eligible model whose
estimated request cost stays within that family's ceiling (default from
`NEXUS_PROVIDER_FAMILY_COST_CEILING_USD` for every family), covering GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 catalog priors. When no family has an
affordable eligible model it falls back across families to the cheapest
eligible candidate. Constructor-level `family_ceilings_usd` overrides can
tighten or relax one family without changing the default.

```dotenv
NEXUS_PROVIDER_FAMILY_COST_CEILING_USD=0.05
```

See
[docs/guides/PROVIDER_FAMILY_COST_CEILING_GUIDE.md](docs/guides/PROVIDER_FAMILY_COST_CEILING_GUIDE.md).

## Soft-Family-Budget Routing Settings

The `soft-family-budget` strategy tracks **observed** rolling spend per provider
family and deprioritizes families that have crossed a soft budget. Among families
still under budget it selects the highest-quality domain-eligible model; when
every family is hot it falls back to the cheapest eligible model from another
family. Spend is recorded by the engine after successful completions into shared
`FamilySpendWindow`.

```dotenv
NEXUS_SOFT_FAMILY_BUDGET_USD=5.0
NEXUS_SOFT_FAMILY_BUDGET_WINDOW_SECONDS=3600
```

`NEXUS_SOFT_FAMILY_BUDGET_USD` is the soft rolling spend ceiling per provider
family in USD (non-negative). `NEXUS_SOFT_FAMILY_BUDGET_WINDOW_SECONDS` is the
rolling window length in seconds (positive; default one hour).

See
[docs/guides/SOFT_FAMILY_BUDGET_GUIDE.md](docs/guides/SOFT_FAMILY_BUDGET_GUIDE.md).

## Sticky-Session Routing

The `sticky-session` strategy pins every request that shares a `session_id` to a
single model via consistent hashing over the domain-eligible candidates. This
keeps multi-turn conversations on one model (stable context handling and
provider prompt-cache affinity) while spreading distinct sessions roughly
uniformly across the eligible pool for session-level load balancing. It requires
no additional configuration; the pin is derived from the request's `session_id`.

## Value Routing

The `value` strategy selects the domain-eligible model with the highest
quality-per-dollar ratio (`quality_score` divided by estimated request cost).
Unlike `cost-optimal` (minimize cost subject to a quality *floor*) and
`budget-aware` (maximize quality subject to a cost *ceiling*), it needs no
threshold to tune: it maximizes spend *efficiency* directly, favouring models
whose quality justifies their price while still choosing a premium model when
nothing cheaper is close in quality. It requires no additional configuration.

## Canary Routing

The `canary` strategy supports progressive delivery: it routes a configurable
fraction of traffic to a new *canary* model while the rest stays on a proven
*stable* model, so a regression is caught on a slice of requests before a full
cutover. Bucketing is a stable hash of `request_id`, so a given request always
lands on the same arm. Unlike the symmetric `ab` strategy, canary routing is
**health-gated**: whenever the canary provider's circuit breaker is open, all
traffic is routed to the stable model so a failing canary cannot keep drawing
its share of live traffic.

```dotenv
NEXUS_CANARY_STABLE_MODEL=gpt-6-luna
NEXUS_CANARY_MODEL=gpt-6.3-astra
NEXUS_CANARY_WEIGHT=0.1
```

`NEXUS_CANARY_WEIGHT` is the fraction of traffic (within `[0.0, 1.0]`) sent to
the canary model; both model names must exist in the catalog.

## Canary-Tier-Blend Routing

The `canary-tier-blend` strategy combines progressive canary delivery with
complexity-tier affinity. On the canary slice it prefers the canary when it
matches the inferred frontier/mid/economy tier, otherwise still routes to the
canary when healthy. Off the canary slice, or when the canary provider circuit
is open, it prefers the highest-quality domain-eligible model in the target
tier and falls back to top quality when no tier match exists. It reuses the
same `NEXUS_CANARY_*` settings as `canary`.

```dotenv
NEXUS_CANARY_STABLE_MODEL=gpt-6-luna
NEXUS_CANARY_MODEL=gpt-6.3-astra
NEXUS_CANARY_WEIGHT=0.1
```

See
[docs/guides/CANARY_TIER_BLEND_GUIDE.md](docs/guides/CANARY_TIER_BLEND_GUIDE.md).

## Shadow-Traffic-Mirror Routing

The `shadow-traffic-mirror` strategy selects a **primary** model like
`cost-optimal` (minimum estimated cost subject to `NEXUS_QUALITY_FLOOR`), then
on a deterministic `request_id` hash slice annotates the rationale with a
**shadow mirror** candidate: the highest-quality feasible model from a
different provider than the primary. The decide phase still returns one primary
model; audit trails capture the mirror for dual-run telemetry hooks.

```dotenv
NEXUS_SHADOW_TRAFFIC_PERCENT=5.0
NEXUS_QUALITY_FLOOR=0.72
```

`NEXUS_SHADOW_TRAFFIC_PERCENT` is the percentage of traffic (within
`[0.0, 100.0]`) whose rationale names a shadow mirror model.

See
[docs/guides/SHADOW_TRAFFIC_MIRROR_GUIDE.md](docs/guides/SHADOW_TRAFFIC_MIRROR_GUIDE.md).

## Latency-Budget Routing

The `latency-budget` strategy is the latency-domain dual of `budget-aware`:
instead of maximizing quality subject to a cost ceiling, it maximizes quality
subject to a hard *latency* ceiling. It selects the highest-quality
domain-eligible model whose provider rolling p95 latency stays within
`NEXUS_LATENCY_SLA_MS`, so a request only trades quality for speed when the SLA
requires it (unlike `latency-aware`, which always minimizes latency). Providers
with no recorded latency yet are treated as within the SLA so a cold start still
routes to the best model; when no provider meets the SLA it falls back to the
lowest-p95 eligible model.

```dotenv
NEXUS_LATENCY_SLA_MS=750.0
```

`NEXUS_LATENCY_SLA_MS` is the maximum acceptable provider p95 latency per
request, in milliseconds (non-negative).

## Latency-SLO-Shed Routing

The `latency-slo-shed` strategy enforces a softer latency service-level
objective than `latency-budget`. When at least one domain-eligible provider's
rolling p95 fits under `NEXUS_LATENCY_SLO_MS`, candidates above the SLO are
**shed** (excluded) and the highest-quality under-SLO model wins. When every
provider exceeds the SLO it falls back to the lowest-p95 eligible model.
Providers with no observations yet are treated as within the SLO.

```dotenv
NEXUS_LATENCY_SLO_MS=2000.0
```

`NEXUS_LATENCY_SLO_MS` is the maximum acceptable provider p95 latency per
request, in milliseconds (non-negative; default `2000`).

See
[docs/guides/LATENCY_SLO_SHED_GUIDE.md](docs/guides/LATENCY_SLO_SHED_GUIDE.md).


## Prompt-Length-Tier-Shed Routing

The `prompt-length-tier-shed` strategy sheds frontier-tier models when
`prompt_tokens_estimate` exceeds `NEXUS_PROMPT_LENGTH_TIER_TOKENS`. Long prompts
prefer the highest-quality mid/economy candidate; short prompts keep pure
quality ranking so frontier GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
models remain available for compact hard tasks.

```dotenv
NEXUS_PROMPT_LENGTH_TIER_TOKENS=8000
```

`NEXUS_PROMPT_LENGTH_TIER_TOKENS` is the prompt-token threshold that triggers
frontier shedding (integer >= 1; default `8000`).

See
[docs/guides/PROMPT_LENGTH_TIER_SHED_GUIDE.md](docs/guides/PROMPT_LENGTH_TIER_SHED_GUIDE.md).


## Retry-Budget-Aware-Failover Routing

The `retry-budget-aware-failover` strategy reads `metadata.retry_remaining`
(falling back to `NEXUS_RETRY_BUDGET_DEFAULT`) and prefers highest-quality
healthy models while budget remains. On the last attempt (`<= 1`) it failovers
to the lowest rolling-p95 healthy model so GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic still has a fast final try.

```dotenv
NEXUS_RETRY_BUDGET_DEFAULT=3
```

`NEXUS_RETRY_BUDGET_DEFAULT` is the default remaining retry count when metadata
omits `retry_remaining` (integer >= 0; default `3`).

See
[docs/guides/RETRY_BUDGET_AWARE_FAILOVER_GUIDE.md](docs/guides/RETRY_BUDGET_AWARE_FAILOVER_GUIDE.md).


## Cache-Hit-Sticky-Warm-Pool Routing

The `cache-hit-sticky-warm-pool` strategy pins identical long prompt prefixes
onto one domain-eligible model so provider prompt caches stay warm for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. Short prefixes fall back to
`session_id`. Unhealthy sticky primaries failover along a deterministic ring.

```dotenv
NEXUS_CACHE_HIT_STICKY_MIN_CHARS=64
```

`NEXUS_CACHE_HIT_STICKY_MIN_CHARS` is the minimum prefix length before sticky
hashing activates (integer >= 1; default `64`).

See
[docs/guides/CACHE_HIT_STICKY_WARM_POOL_GUIDE.md](docs/guides/CACHE_HIT_STICKY_WARM_POOL_GUIDE.md).

## Embedding-Cache-Key-Namespace Routing

The `embedding-cache-key-namespace` strategy pins sticky/cache routing under a
tenant-isolated namespace so embedding-cache keys do not collide across tenants
for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_EMBEDDING_CACHE_NAMESPACE_PREFIX=embed
```

`NEXUS_EMBEDDING_CACHE_NAMESPACE_PREFIX` is prepended to the tenant/session
scope before sticky hashing (non-empty string; default `embed`).

See
[docs/guides/EMBEDDING_CACHE_KEY_NAMESPACE_GUIDE.md](docs/guides/EMBEDDING_CACHE_KEY_NAMESPACE_GUIDE.md).


## Circuit-Breaker-Half-Open-Probe Routing

The `circuit-breaker-half-open-probe` strategy prefers healthy closed providers
and allows only limited concurrent probes into half-open/recovering providers
for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_CIRCUIT_HALF_OPEN_PROBE_BUDGET=2
```

`NEXUS_CIRCUIT_HALF_OPEN_PROBE_BUDGET` is the maximum concurrent in-flight
attempts across half-open providers before probes are deferred (integer >= 1;
default `2`).

See
[docs/guides/CIRCUIT_BREAKER_HALF_OPEN_PROBE_GUIDE.md](docs/guides/CIRCUIT_BREAKER_HALF_OPEN_PROBE_GUIDE.md).


## Tenant-Concurrency-Lease Routing

The `tenant-concurrency-lease` strategy prefers providers with remaining
per-tenant in-flight headroom so one noisy tenant cannot saturate GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 backends for everyone else.

```dotenv
NEXUS_TENANT_CONCURRENCY_LEASE=8
```

`NEXUS_TENANT_CONCURRENCY_LEASE` is the maximum concurrent in-flight attempts
per tenant/provider pair before that provider is skipped for the tenant
(integer >= 1; default `8`).

See
[docs/guides/TENANT_CONCURRENCY_LEASE_GUIDE.md](docs/guides/TENANT_CONCURRENCY_LEASE_GUIDE.md).

## Provider-Error-Budget-Shed Routing

The `provider-error-budget-shed` strategy prefers healthy domain-eligible
providers whose rolling provider error rate stays within budget. Error rate is
derived from shared `SuccessStats` as `1 - success_rate(provider)`, so providers
with no observations start at 0% error and remain eligible for cold-start
traffic across GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 backends.

```dotenv
NEXUS_PROVIDER_ERROR_BUDGET_RATE=0.15
```

`NEXUS_PROVIDER_ERROR_BUDGET_RATE` is the maximum rolling provider error rate
accepted for primary selection (float in `[0.0, 1.0]`; default `0.15`). Among
under-budget candidates the strategy selects highest quality; when every
eligible provider is over budget it falls back to lowest error rate, then
highest quality.

See
[docs/guides/PROVIDER_ERROR_BUDGET_SHED_GUIDE.md](docs/guides/PROVIDER_ERROR_BUDGET_SHED_GUIDE.md).

## Region-Latency-P99-Shed Routing

The `region-latency-p99-shed` strategy prefers domain-eligible models that match
the request region and whose rolling provider p99 latency stays under threshold.
Providers above `NEXUS_REGION_LATENCY_P99_MS` are shed when faster regional
alternatives exist, so GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
traffic avoids hot regional tails.

```dotenv
NEXUS_REGION_LATENCY_P99_MS=3000.0
```

`NEXUS_REGION_LATENCY_P99_MS` is the maximum rolling provider p99 latency
accepted for primary selection (float >= 0; default `3000`). Among under-
threshold regional candidates the strategy selects highest quality; when every
regional provider is over threshold it falls back to lowest p99, then highest
quality.

See
[docs/guides/REGION_LATENCY_P99_SHED_GUIDE.md](docs/guides/REGION_LATENCY_P99_SHED_GUIDE.md).

## Sticky-Canary-Cost Routing

The `sticky-canary-cost` strategy pins tenants to a primary model via consistent
hashing, then blends a deterministic explore slice toward cheaper healthy
models. Off-slice GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
keeps sticky affinity with healthy ring failover.

```dotenv
NEXUS_STICKY_CANARY_COST_PERCENT=10.0
```

`NEXUS_STICKY_CANARY_COST_PERCENT` is the percentage of traffic (within
`[0.0, 100.0]`; default `10`) that explores a strictly cheaper healthy model
than the sticky primary. When no cheaper healthy option exists the explore
slice still returns the sticky primary.

See
[docs/guides/STICKY_CANARY_COST_GUIDE.md](docs/guides/STICKY_CANARY_COST_GUIDE.md).



## Queue-Depth-Fairness Routing

The `queue-depth-fairness` strategy prefers domain-eligible providers whose live
`InflightStats` queue depth stays under a soft fairness cap. Providers at or
above the cap are shed when shallower alternatives exist, so GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic shares capacity fairly instead
of concentrating on one deep queue.

```dotenv
NEXUS_QUEUE_DEPTH_SOFT_CAP=4
```

`NEXUS_QUEUE_DEPTH_SOFT_CAP` is the soft maximum in-flight depth per provider
accepted for primary selection (integer >= 1; default `4`). Among under-cap
candidates the strategy selects highest quality; when every eligible provider is
at or above the cap it falls back to lowest depth, then highest quality.

See
[docs/guides/QUEUE_DEPTH_FAIRNESS_GUIDE.md](docs/guides/QUEUE_DEPTH_FAIRNESS_GUIDE.md).


## Provider-Quota-Fair-Share Routing
- `token-bucket-tenant`

The `provider-quota-fair-share` strategy keeps a bounded local window of recent
provider selections and computes equal share across providers eligible for the
current request domain. Providers at or above equal share are shed whenever an
under-share alternative exists; quality and estimated cost break ties within the
preferred pool for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_PROVIDER_QUOTA_LOOKBACK=100
```

`NEXUS_PROVIDER_QUOTA_LOOKBACK` is the number of recent routing decisions
retained by each router process (integer >= 1; default `100`). Lower values react
faster; higher values smooth bursts. See
[docs/guides/PROVIDER_QUOTA_FAIR_SHARE_GUIDE.md](docs/guides/PROVIDER_QUOTA_FAIR_SHARE_GUIDE.md).


## Epsilon-Greedy Routing

The `epsilon-greedy` strategy is a classic bandit policy over the model catalog:
with probability `NEXUS_EPSILON` it *explores* by picking uniformly among
domain-eligible candidates (via a second stable hash of `request_id`), and
otherwise *exploits* by selecting the highest-`quality_score` eligible model.
Bucketing matches canary/A/B (`sha256(request_id)[:8] / 0xFFFFFFFF`), so a given
request always resolves to the same arm for replay and auditability while
distinct requests still explore at the configured rate. Useful when quality
priors are mostly trusted but you still want a small live sample across
GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1.

```dotenv
NEXUS_EPSILON=0.1
```

`NEXUS_EPSILON` is the explore probability within `[0.0, 1.0]` (default `0.1`).
See [docs/guides/EPSILON_GREEDY_GUIDE.md](docs/guides/EPSILON_GREEDY_GUIDE.md).

## Adaptive-Exploration Routing

The `adaptive-exploration` strategy is a decaying epsilon-greedy bandit over the
model catalog. It starts at `NEXUS_ADAPTIVE_EXPLORATION_BASE` explore probability
while `SuccessStats` are empty, then decays toward
`NEXUS_ADAPTIVE_EXPLORATION_MIN` as total provider successes grow:

`epsilon = min + (base - min) / (1 + total_successes)`.

Explore/exploit bucketing matches canary/A/B/`epsilon-greedy`, so a given
request stays replayable while early traffic still samples GPT-6, Claude Opus
5.5, Gemini 4, and Kimi K3.1 more broadly than a fixed epsilon.

```dotenv
NEXUS_ADAPTIVE_EXPLORATION_BASE=0.2
NEXUS_ADAPTIVE_EXPLORATION_MIN=0.02
```

Both values are explore probabilities within `[0.0, 1.0]`; `min` must be `<=`
`base`. Defaults are `0.2` → `0.02`. See
[docs/guides/ADAPTIVE_EXPLORATION_GUIDE.md](docs/guides/ADAPTIVE_EXPLORATION_GUIDE.md).

## Sticky-Region-Failover Routing

The `sticky-region-failover` strategy combines geo-region preference with
session stickiness and ordered failover. It walks an ordered region list (request
`region` first, then `NEXUS_STICKY_REGION_FAILOVER_PREFERENCES`), selects the
first region with at least one healthy domain-eligible model, and pins
`session_id` to one model in that pool via consistent hashing. When the
preferred region has no healthy providers it advances to the next region while
keeping sticky affinity inside the active pool.

```dotenv
NEXUS_STICKY_REGION_FAILOVER_PREFERENCES=["eu","us","cn","global"]
```

`NEXUS_STICKY_REGION_FAILOVER_PREFERENCES` is the ordered failover list used
when a request omits `region`. Request `region` is always tried first.

See
[docs/guides/STICKY_REGION_FAILOVER_GUIDE.md](docs/guides/STICKY_REGION_FAILOVER_GUIDE.md).

## Sticky-Tenant-Hash Routing

The `sticky-tenant-hash` strategy pins each tenant to a primary model using
consistent hashing on `metadata.tenant_id` (then `metadata.user_id`,
`metadata.sticky_key`, top-level `user_id`, and finally `session_id`). Unlike
`sticky-session`, which hashes only `session_id` for multi-turn conversational
affinity, this strategy keeps GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
traffic stable per customer across sessions. When the sticky primary provider is
unhealthy the strategy walks a deterministic ring to the next healthy candidate.

No additional `NEXUS_*` environment variables are required. Select the strategy
via `NEXUS_DEFAULT_STRATEGY=sticky-tenant-hash` or the `X-Router-Strategy`
header and pass `metadata.tenant_id` on each request.

See
[docs/guides/STICKY_TENANT_HASH_GUIDE.md](docs/guides/STICKY_TENANT_HASH_GUIDE.md).

## Multi-Region-Latency-Hedge Routing

The `multi-region-latency-hedge` strategy keeps GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic on the highest-quality model in the request's
primary region (`request.region`, default `global`). When that model's provider
rolling **p50** exceeds `NEXUS_LATENCY_HEDGE_MS`, and at least one
secondary-region candidate exists, it hedges to the lowest-p50 secondary model.
Otherwise it stays on the primary quality preference. Providers with no
observations yet report `0.0` p50 and keep primary routing.

```dotenv
NEXUS_LATENCY_HEDGE_MS=500.0
```

`NEXUS_LATENCY_HEDGE_MS` is the primary-region provider p50 threshold in
milliseconds that triggers hedging (non-negative; default `500`).

See
[docs/guides/MULTI_REGION_LATENCY_HEDGE_GUIDE.md](docs/guides/MULTI_REGION_LATENCY_HEDGE_GUIDE.md).

## Token-Budget Routing

The `token-budget` strategy maximizes quality subject to a hard token ceiling: it
selects the highest-quality domain-eligible model whose
`min(context_window, request.token_budget)` can hold
`prompt_tokens_estimate + max_tokens` and whose maximum input (GPT-6: 922,000
tokens) holds the prompt. Useful for long RAG contexts across
GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1 without risking provider
context overflows. Fallback chains only contain other fitting models. When no
model fits it falls back to the eligible candidate with the most prompt room
after reserving `max_tokens`. Requires no additional env vars; set `token_budget` on the
request (default `4096`). See
[docs/guides/TOKEN_BUDGET_GUIDE.md](docs/guides/TOKEN_BUDGET_GUIDE.md).

## SLO-Aware Routing

The `slo-aware` strategy maximizes quality subject to a rolling availability SLO:
it selects the highest-quality domain-eligible model whose provider success rate
meets `NEXUS_AVAILABILITY_SLO` (default `0.99`). Useful when soft degradation
would otherwise keep routing to GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi
K3.1 providers that are burning error budget. Providers with no observations yet
are treated as healthy; when nothing meets the SLO it falls back to the highest
success-rate eligible model. See
[docs/guides/SLO_AWARE_GUIDE.md](docs/guides/SLO_AWARE_GUIDE.md).

```dotenv
NEXUS_AVAILABILITY_SLO=0.99
```

## Adaptive-Timeout Routing

The `adaptive-timeout` strategy combines the latency-budget and SLO-aware signal
stores: it derives a timeout budget from the request latency requirement,
provider rolling p95 latency, and recent success/error signals. Realtime
requests use `NEXUS_LATENCY_SLA_MS` as the base budget, batch requests receive a
wider budget, and provider failures inflate the effective latency. Useful when
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic should prefer faster
models during provider latency spikes but keep higher-quality slower models when
the budget is comfortable. See
[docs/guides/ADAPTIVE_TIMEOUT_GUIDE.md](docs/guides/ADAPTIVE_TIMEOUT_GUIDE.md).

```dotenv
NEXUS_DEFAULT_STRATEGY=adaptive-timeout
NEXUS_LATENCY_SLA_MS=750
```

## Adaptive-Timeout-Hedge Routing

The `adaptive-timeout-hedge` strategy starts from the highest-quality
domain-eligible model, then compares its rolling provider p95 with an adaptive
threshold derived from the fastest positive p95 in shared `LatencyStats`.
When the quality leader exceeds
`fastest_p95 * NEXUS_ADAPTIVE_TIMEOUT_HEDGE_RATIO`, Nexus hedges to the fastest
observed provider alternative. Unknown (`0.0ms`) latency is excluded from hedge
targets.

```dotenv
NEXUS_DEFAULT_STRATEGY=adaptive-timeout-hedge
NEXUS_ADAPTIVE_TIMEOUT_HEDGE_RATIO=1.5
```

`NEXUS_ADAPTIVE_TIMEOUT_HEDGE_RATIO` must be at least `1.0` (default `1.5`).
This strategy is distinct from `adaptive-timeout`'s urgency/error-risk budget
and `multi-region-latency-hedge`'s fixed p50 regional threshold. See
[docs/guides/ADAPTIVE_TIMEOUT_HEDGE_GUIDE.md](docs/guides/ADAPTIVE_TIMEOUT_HEDGE_GUIDE.md).

## Token-Bucket-Tenant Routing

The `token-bucket-tenant` strategy maintains an independent local request-token
bucket for each `metadata.tenant_id` (with metadata user/sticky, top-level user,
and session fallbacks). Each routing decision consumes one quota token.
In-budget requests select the highest-quality domain-eligible model; over-budget
requests remain available but shed to the cheapest eligible GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 model.

```dotenv
NEXUS_DEFAULT_STRATEGY=token-bucket-tenant
NEXUS_TOKEN_BUCKET_TENANT_RATE=5.0
```

`NEXUS_TOKEN_BUCKET_TENANT_RATE` is the positive quota-token refill rate per
tenant per second (default `5.0`). Capacity equals one second of refill, with a
minimum one-request burst. This is distinct from `token-bucket-burst`, whose
buckets represent provider capacity. See
[docs/guides/TOKEN_BUCKET_TENANT_GUIDE.md](docs/guides/TOKEN_BUCKET_TENANT_GUIDE.md).



## Region-Carbon-Blend Routing

The `region-carbon-blend` strategy blends inverse-normalized carbon intensity
with rolling provider p95 latency. Intensity comes from
`carbon_intensity:<provider>` metadata or regional heuristics (`eu`/`us`/`cn`/
`global`). `NEXUS_REGION_CARBON_BLEND_WEIGHT` defaults to `0.5` (`0` = latency
only, `1` = carbon only) for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=region-carbon-blend
NEXUS_REGION_CARBON_BLEND_WEIGHT=0.5
```

See
[docs/guides/REGION_CARBON_BLEND_GUIDE.md](docs/guides/REGION_CARBON_BLEND_GUIDE.md).


## Provider-Weight-Decay Routing

The `provider-weight-decay` strategy multiplies each provider's selection weight
by model quality. Failures multiply weight by
`NEXUS_PROVIDER_WEIGHT_DECAY_FACTOR` (default `0.5`); successes add
`NEXUS_PROVIDER_WEIGHT_RECOVER` (default `0.1`, capped at `1.0`). Cold-start
weights are `1.0`. Targets GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-weight-decay
NEXUS_PROVIDER_WEIGHT_DECAY_FACTOR=0.5
NEXUS_PROVIDER_WEIGHT_RECOVER=0.1
```

See
[docs/guides/PROVIDER_WEIGHT_DECAY_GUIDE.md](docs/guides/PROVIDER_WEIGHT_DECAY_GUIDE.md).


## Retry-After-Respect Routing

The `retry-after-respect` strategy skips providers still inside a Retry-After
cooldown window and prefers the highest-quality healthy ready provider. When
every healthy provider is cooling it falls back to the next healthy provider
with the soonest remaining wait. The engine records cooldowns on rate-limit
failures using the response `Retry-After` value when present, otherwise
`NEXUS_RETRY_AFTER_DEFAULT_SECONDS` (default `30`) for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=retry-after-respect
NEXUS_RETRY_AFTER_DEFAULT_SECONDS=30
```

See
[docs/guides/RETRY_AFTER_RESPECT_GUIDE.md](docs/guides/RETRY_AFTER_RESPECT_GUIDE.md).


## Latency-Slope-Shed Routing

The `latency-slope-shed` strategy tracks a short per-provider latency sample
window (`NEXUS_LATENCY_SLOPE_WINDOW`, default `10`) and computes an EWMA slope
in ms per sample step. When the quality leader's slope exceeds
`NEXUS_LATENCY_SLOPE_THRESHOLD_MS` (default `25`), traffic sheds to a
lower-latency / cheaper healthy alternative for GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1.

```dotenv
NEXUS_DEFAULT_STRATEGY=latency-slope-shed
NEXUS_LATENCY_SLOPE_WINDOW=10
NEXUS_LATENCY_SLOPE_THRESHOLD_MS=25.0
```

See
[docs/guides/LATENCY_SLOPE_SHED_GUIDE.md](docs/guides/LATENCY_SLOPE_SHED_GUIDE.md).

## Provider-Hourly-Cost-Ceiling Routing

The `provider-hourly-cost-ceiling` strategy tracks rolling hourly estimated
spend per provider and hard-skips providers already over
`NEXUS_PROVIDER_HOURLY_COST_CEILING_USD` (default `5.0`). Distinct from
`provider-family-cost-ceiling` (per-request family ceilings). Among
under-ceiling providers it selects highest quality for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1; when every provider is over it
falls back to the cheapest eligible model.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-hourly-cost-ceiling
NEXUS_PROVIDER_HOURLY_COST_CEILING_USD=5.0
```

See
[docs/guides/PROVIDER_HOURLY_COST_CEILING_GUIDE.md](docs/guides/PROVIDER_HOURLY_COST_CEILING_GUIDE.md).

## Token-RPM-Ceiling Routing

The `token-rpm-ceiling` strategy tracks estimated prompt tokens per provider in
a rolling 60-second window. Before routing a request, it adds
`prompt_tokens_estimate` to each provider's current total and sheds providers
whose projected total would exceed the ceiling. The next highest-quality
domain-eligible provider receives the request; if every provider is projected
over, the least-loaded provider is selected. This protects GPT-6 / Claude
Opus 5.5 / Gemini 4 / Kimi K3.1 traffic from token-per-minute throttles.

```dotenv
NEXUS_DEFAULT_STRATEGY=token-rpm-ceiling
NEXUS_TOKEN_RPM_CEILING=100000
```

See
[docs/guides/TOKEN_RPM_CEILING_GUIDE.md](docs/guides/TOKEN_RPM_CEILING_GUIDE.md).

## Quality-Weighted-Sticky Routing

The `quality-weighted-sticky` strategy pins `session_id` via consistent hashing
like `sticky-session`, but allocates hash-ring share proportional to each
candidate's `quality_score`. Higher-quality models (for example Claude Opus
5.5 / GPT-6.2 Astra) absorb more sticky sessions while Gemini / Kimi K3.1 arms
still receive some. No extra `NEXUS_*` knobs — weights come from catalog
quality priors. Distinct from `sticky-tenant-hash`.

```dotenv
NEXUS_DEFAULT_STRATEGY=quality-weighted-sticky
```

See
[docs/guides/QUALITY_WEIGHTED_STICKY_GUIDE.md](docs/guides/QUALITY_WEIGHTED_STICKY_GUIDE.md).

## Semantic-Cache Routing

The `semantic-cache` strategy is Portkey/LiteLLM-style cache-aware routing: when
`request.metadata.cache_hit` is truthy it prefers the cheapest domain-eligible
realtime model among GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1; on a
miss it falls through to `cost-optimal` under `NEXUS_QUALITY_FLOOR`. Useful when
an upstream semantic cache already resolved the answer and frontier spend would
be wasted. See
[docs/guides/SEMANTIC_CACHE_STRATEGY_GUIDE.md](docs/guides/SEMANTIC_CACHE_STRATEGY_GUIDE.md).

## Failover-Priority Routing

`failover-priority` selects the first model in `NEXUS_FAILOVER_PRIORITY` whose
provider circuit allows a call. The default order is GPT-6.3 Astra → Claude Opus
5.5 → Gemini 4 Carbon → Kimi K3.1 Pro. The engine can reorder up to three backups
by provider health. If all circuits are open, the strategy still selects the
first listed catalog model, but dispatch skips open circuits. Run the
[offline failover drill](docs/guides/FAILOVER_PRIORITY_GUIDE.md#offline-failover-drill)
to see the difference between a retry and a change of primary.

```dotenv
NEXUS_FAILOVER_PRIORITY=["gpt-6.3-astra","claude-opus-5-5","gemini-4-carbon","kimi-k3.1-pro"]
```

If this list, `NEXUS_AB_MODEL_A` / `NEXUS_AB_MODEL_B`, or `NEXUS_CANARY_MODEL` /
`NEXUS_CANARY_STABLE_MODEL` still names the deprecated `gemini-4-argon`, the
router uses `gemini-4-carbon`, its successor in the catalog, and logs
`former_catalog_model_setting` when it starts (see
[Former catalog models](#former-catalog-models)).

## Provider-Health Score Blend Routing
The `provider-health-score-blend` strategy is LiteLLM/Portkey-style
health-aware routing for the default GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 catalog mix. It scores domain-eligible models by blending rolling
provider success rate, inverse normalized provider p95 latency, model
`quality_score`, and inverse normalized estimated request cost. Provider circuit
availability is a hard gate: when any candidate's circuit is closed, open
circuits are excluded from primary scoring; when every circuit is open, Nexus
still returns the best scored model so decide-time remains deterministic.
```dotenv
NEXUS_HEALTH_BLEND_SUCCESS_WEIGHT=0.35
NEXUS_HEALTH_BLEND_LATENCY_WEIGHT=0.25
NEXUS_HEALTH_BLEND_QUALITY_WEIGHT=0.25
NEXUS_HEALTH_BLEND_COST_WEIGHT=0.15
```
Weights are non-negative and normalized to sum to one, so only ratios matter.
All-zero weights fall back to pure quality. See
[docs/guides/PROVIDER_HEALTH_SCORE_BLEND_GUIDE.md](docs/guides/PROVIDER_HEALTH_SCORE_BLEND_GUIDE.md).

## Health/Cost/Latency Routing
The `health-cost-latency` strategy is LiteLLM/Portkey-style ternary routing for
the default GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 catalog mix. It
scores domain-eligible models by blending rolling provider success rate, inverse
normalized estimated request cost, and inverse normalized rolling provider p95
latency — without circuit-breaker gating or a separate quality component.
```dotenv
NEXUS_HCL_HEALTH_WEIGHT=0.4
NEXUS_HCL_COST_WEIGHT=0.3
NEXUS_HCL_LATENCY_WEIGHT=0.3
```
Weights are non-negative and normalized to sum to one, so only ratios matter.
All-zero weights fall back to pure health (success rate). See
[docs/guides/HEALTH_COST_LATENCY_GUIDE.md](docs/guides/HEALTH_COST_LATENCY_GUIDE.md).

## Soft-Rate-Limit Routing
The `soft-rate-limit` strategy is LiteLLM/Portkey-style soft backoff for
providers that recently returned 429 or rate-limit shaped errors. It prefers
healthy domain-eligible providers with fewer recent rate-limit observations,
then breaks ties by quality and estimated request cost. Successful attempts add
non-rate-limit observations, so GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi
K3.1 traffic can return to a provider after quota pressure cools down. No
additional `NEXUS_*` setting is required; select it with
`NEXUS_DEFAULT_STRATEGY=soft-rate-limit` or per request with
`X-Router-Strategy: soft-rate-limit`. See
[docs/guides/SOFT_RATE_LIMIT_GUIDE.md](docs/guides/SOFT_RATE_LIMIT_GUIDE.md).
## Least-Busy Routing
The `least-busy` strategy selects the highest-quality domain-eligible model on
the provider with the lowest live in-flight load score. The router increments
the provider counter immediately before dispatch and decrements it in a
completion/failure cleanup path, so concurrent requests spread away from
currently saturated providers. If multiple providers have the same load, ties
prefer higher `quality_score`, then lower estimated request cost.
No additional `NEXUS_*` setting is required; select it with
`NEXUS_DEFAULT_STRATEGY=least-busy` or per request with
`X-Router-Strategy: least-busy`. See
[docs/guides/LEAST_BUSY_GUIDE.md](docs/guides/LEAST_BUSY_GUIDE.md).
## Prompt-Prefix-Cache Routing
The `prompt-prefix-cache` strategy gives long reusable system prompts sticky
provider/model affinity for OpenRouter/LiteLLM-style prompt caching. It hashes
the first `NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS` characters of joined `system`
messages and buckets that prefix across domain-eligible candidates, so requests
sharing a long prefix keep hitting the same GPT-6 / Claude Opus 5.5 / Gemini
4 / Kimi K3.1 provider/model cache. Requests without a sufficiently long system
prompt fall back to `cost-optimal` under `NEXUS_QUALITY_FLOOR`.
NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS=512
See
[docs/guides/PROMPT_PREFIX_CACHE_STRATEGY_GUIDE.md](docs/guides/PROMPT_PREFIX_CACHE_STRATEGY_GUIDE.md).
## Cost/Latency Pareto Routing
The `cost-latency-pareto` strategy keeps only non-dominated domain-eligible
candidates under estimated request cost and rolling provider p95 latency, then
breaks ties by higher `quality_score` (then lower cost, lower latency, and model
name). Cold providers start at p95 `0.0`, so equal-latency startups collapse to
the cheapest frontier before the quality tie-break. No additional `NEXUS_*`
setting is required; select it with `NEXUS_DEFAULT_STRATEGY=cost-latency-pareto`
or per request with `X-Router-Strategy: cost-latency-pareto`. See
[docs/guides/COST_LATENCY_PARETO_GUIDE.md](docs/guides/COST_LATENCY_PARETO_GUIDE.md).

## Concurrency-Cap Routing
The `concurrency-cap` strategy is a LiteLLM/Portkey-style provider saturation
guard for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. It reads
the same live `InflightStats` counters as `least-busy`, skips providers whose
current in-flight count is at or above `NEXUS_CONCURRENCY_CAP`, and selects the
highest-quality domain-eligible model among the remaining providers. If every
eligible provider is already capped, it degrades deterministically to the
least-loaded eligible provider and records that condition in the rationale.

```dotenv
NEXUS_DEFAULT_STRATEGY=concurrency-cap
NEXUS_CONCURRENCY_CAP=8
```

`NEXUS_CONCURRENCY_CAP` is the maximum live attempts per provider before new
primary traffic is steered elsewhere (minimum `1`). See
[docs/guides/CONCURRENCY_CAP_GUIDE.md](docs/guides/CONCURRENCY_CAP_GUIDE.md).

## Token-Bucket-Burst Routing
The `token-bucket-burst` strategy is LiteLLM/Portkey/OpenRouter-style bursty quota
routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. Each
provider keeps a shared token bucket that refills over time. Primary selection
prefers providers with at least one available token, then breaks ties by quality
and estimated request cost. When every bucket is empty, Nexus falls back to the
highest remaining token fraction, then to the cheapest eligible model, and still
consumes one token from the chosen provider so buckets drain gradually instead
of hard-blocking.

```dotenv
NEXUS_DEFAULT_STRATEGY=token-bucket-burst
NEXUS_TOKEN_BUCKET_CAPACITY=10
NEXUS_TOKEN_BUCKET_REFILL_PER_SEC=1.0
```

`NEXUS_TOKEN_BUCKET_CAPACITY` is the per-provider burst ceiling (minimum `1`).
`NEXUS_TOKEN_BUCKET_REFILL_PER_SEC` is the refill rate in tokens per second and
must be positive. See
[docs/guides/TOKEN_BUCKET_BURST_GUIDE.md](docs/guides/TOKEN_BUCKET_BURST_GUIDE.md).

## Model-Tier-Rate-Limit Routing
The `model-tier-rate-limit` strategy is LiteLLM/Portkey-style tier-aware soft RPM
routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. It
infers each candidate's frontier/mid/economy tier from its model name, tracks
rolling per-provider request timestamps, and prefers providers still under the
tier-specific RPM ceiling. When every eligible provider is saturated it falls
back to the least-saturated provider, then quality and estimated cost.

```dotenv
NEXUS_DEFAULT_STRATEGY=model-tier-rate-limit
NEXUS_TIER_FRONTIER_RPM=30
NEXUS_TIER_MID_RPM=60
NEXUS_TIER_ECONOMY_RPM=120
```

`NEXUS_TIER_FRONTIER_RPM` defaults to `30`, `NEXUS_TIER_MID_RPM` to `60`, and
`NEXUS_TIER_ECONOMY_RPM` to `120`. Each must be at least `1`. See
[docs/guides/MODEL_TIER_RATE_LIMIT_GUIDE.md](docs/guides/MODEL_TIER_RATE_LIMIT_GUIDE.md).

## Per-Request Strategy Selection

Set `X-Router-Strategy` to one of:

- `rule-based`
- `classifier`
- `cost-optimal`
- `latency-aware`
- `reliability-aware`
- `weighted-blend`
- `budget-aware`
- `sticky-session`
- `value`
- `canary`
- `latency-budget`
- `complexity-tier`
- `round-robin`
- `cascade`
- `epsilon-greedy`
- `adaptive-exploration`
- `geo-region`
- `region-tier-affinity`
- `token-budget`
- `slo-aware`
- `semantic-cache`
- `least-busy`
- `prompt-prefix-cache`
- `concurrency-cap`
- `soft-rate-limit`
- `cost-latency-pareto`
- `token-bucket-burst`
- `model-tier-rate-limit`
- `failover-priority`
- `provider-health-score-blend`
- `health-cost-latency`
- `embedding-cache-key-namespace`
- `circuit-breaker-half-open-probe`
- `provider-quota-fair-share`
- `adaptive-timeout-hedge`
- `token-bucket-tenant`
- `region-carbon-blend`
- `provider-weight-decay`
- `retry-after-respect`
- `latency-slope-shed`
- `provider-hourly-cost-ceiling`
- `quality-weighted-sticky`
- `provider-cold-start-bias`
- `tenant-fair-queue`
- `sticky-region-drain`
- `provider-canary-shadow-split`
- `feedback-aware`
- `ab`

If the header is absent, Nexus uses `NEXUS_DEFAULT_STRATEGY`.

## Built-In Model Catalog

The default catalog lives in `src/router/config.py` and includes:

- OpenAI: `gpt-6.3-astra` (frontier), `gpt-6-luna` (balanced, lowest cost),
  `gpt-6.2-sol` (everyday)
- Anthropic: `claude-opus-5-5` (safety / medical / legal), `claude-haiku-5-5` (fast)
- Google: `gemini-4-carbon` (pro, paid tier only), `gemini-3.8-flash` (flash),
  `gemini-4-neon` (frontier, paid tier only)
- Moonshot: `kimi-k3.1-pro`

Costs are provider list prices verified on 2026-12-06 (GPT-6.2 / GPT-6, Claude 5.5,
Gemini 4 Carbon / Neon / 3.8 Flash, Kimi K3.1) and context windows come from the
provider model pages. Announced changes take effect on their date without a
redeploy (see "Dated list prices" below): Gemini 4 Carbon rose to $4 / $20 per 1M
tokens on 2026-12-01, when its introductory price ended, and Gemini 3.8 Flash rises
to $1.50 / $7.50 on 2027-01-01. Update the catalog and the adapter price tables
together when a list price changes without notice.

Gemini 4 Carbon took over the Google pro role from Gemini 4 Argon on 2026-12-06,
with Argon's quality prior (0.95). Google deprecated Argon on 2026-12-01 and, from
2026-12-15, answers every `gemini-4-argon` request with Carbon at Carbon rates,
with the same API schema and rate limits; both list at $4 / $20 per 1M tokens.
Carbon is Google's direct replacement; Gemini 4 Neon, already in the catalog, is
the faster, lower-cost choice Google also points to.

GPT-6.2 Astra ($8 / $40 per 1M) supersedes GPT-6 Astra ($10 / $50) as the frontier
role, and GPT-6.2 Sol ($2 / $10) supersedes GPT-6.1 Sol at the same price. Gemini 4
Neon ($3 / $15) is frontier-level and sits between Hydrogen and Carbon. Neon and
Carbon are served on Google's paid tier only, so remove them from the catalog
when `GOOGLE_API_KEY` is a free-tier key. GPT-6.2 Sol (quality prior 0.92) and Neon
(0.94) follow the seven role models: they are routable and pinnable, but no
`rule-based` rule picks them.

Adapter price tables (`src/adapters/*.py`) also cover current models outside the
default catalog, so they are billed correctly once you add them to the catalog:
`gpt-6.1-terra` ($1 / $5 per 1M), `claude-fable-5-2` ($8 / $40),
`claude-opus-5-6` ($4 / $20), `claude-sonnet-5-6` and `claude-sonnet-5-5` ($2 / $10),
`gemini-helium` and `gemini-4-hydrogen` ($1.50 / $7.50),
`gemini-3.5-flash-lite` ($0.30 / $2.50), `kimi-k3.2-flash` ($0.30 / $1.20),
`kimi-k3.1-pro-highspeed` ($4 / $20), and `kimi-k3` ($3 / $15). `gpt-6-astra` ($10 / $50), `gpt-6.1-sol` ($2 / $10), and
`claude-fable-5-1` ($10 / $50) are superseded but still served and priced;
`ModelDeprecationGuard` does not flag them. The deprecated `gemini-4-argon`
($4 / $20 since 2026-12-01) stays priced for catalogs that still list it. Gemini
Helium, released on 2026-12-18, succeeds Gemini 4 Hydrogen at the same price;
Google still serves Hydrogen. The flash role stays on 3.8 Flash while Helium costs
twice as much; their prices converge on 2027-01-01. Gemini 2.5 Pro and 2.5 Flash
are deprecated: since 2026-12-01 Google serves them with Gemini 3.8 Flash and
Gemini 3.5 Flash-Lite at those models' rates. Gemini 2.5 Flash-Lite is not
deprecated.

Anthropic retired `claude-sonnet-4-5` (deprecated 2026-09-30) from the Claude API
on 2026-11-30 and retires `claude-opus-4-5` (deprecated 2026-11-23) on 2027-01-22;
requests to a retired model fail. Neither is in the catalog or the adapter price
tables; `ModelDeprecationGuard` warns on both (and their dated IDs) until those
dates and blocks them from then on (see the
[Model deprecation guard guide](docs/guides/MODEL_DEPRECATION_GUARD_GUIDE.md)).
OpenAI's Healthcare model configurations (`gpt-6.2-sol-healthcare` and three
others, released 2026-11-24) run only on the Responses API, so nexus does not
route them: the OpenAI adapter calls Chat Completions. Anthropic removed fast
mode (`speed: "fast"`) from `claude-opus-4-8` on 2026-11-30; nexus never
forwards `speed`.

### Add Gemini Helium to the catalog

A model has to be in the catalog before a request can name it. Until then nexus
treats `"model": "gemini-helium"` as a hint it cannot follow and picks a catalog
model instead. To opt in, add a row to the dictionary that
`default_model_catalog()` returns in `src/router/config.py`, or pass your own
`model_catalog=` to `NexusRouter`:

```python
"gemini-helium": ModelCandidate(
    model="gemini-helium",
    provider="google",
    quality_score=0.90,
    input_cost_per_1k=0.0015,
    output_cost_per_1k=0.0075,
    supports_domains={DomainTag.CODE, DomainTag.GENERAL},
    supports_realtime=False,
    context_window=1_048_576,
    supported_regions={"us", "eu", "global"},
),
```

`quality_score` is your routing preference, not a benchmark result; 0.90 puts
Helium between Gemini 3.8 Flash (0.81) and Gemini 4 Neon (0.94). The same row with
`gemini-4-hydrogen` keeps Hydrogen available. The adapter prices, tool support, and
context window of both are built in.

Helium is not a default because one more Google row changes requests that never
name it. With this row in the default catalog:

- `region-tier-affinity` sends mid-complexity EU requests to Helium instead of
  Claude Haiku 5.5, whose base price ($0.10 / $0.50) is one fifteenth of Helium's.
- `token-budget` keeps three fallbacks. For a prompt of about a million tokens all
  three are then Google models, so a Google outage fails the request instead of
  reaching Kimi K3.1 Pro.

### Opt in to Kimi K3.2 Flash

Moonshot's first Flash model (`kimi-k3.2-flash`, December 2026) is meant for
high-volume and latency-sensitive work; Moonshot still recommends Kimi K3.1 Pro for
complex planning and code review. Its price, tool support, and context window are
built in, so one catalog row is enough:

```python
"kimi-k3.2-flash": ModelCandidate(
    model="kimi-k3.2-flash",
    provider="moonshot",
    quality_score=0.70,
    input_cost_per_1k=0.0003,
    output_cost_per_1k=0.0012,
    supports_domains={DomainTag.CODE, DomainTag.GENERAL},
    context_window=1_048_576,
    supported_regions={"cn", "global"},
),
```

`quality_score` is your routing preference, not a benchmark result; 0.70 keeps Flash
below Kimi K3.1 Pro (0.76). The regions copy the Kimi K3.1 Pro row. The model name contains
`flash`, so strategies that compare tiers treat it as an economy model.

Two things to plan for:

- It always reasons, at its `max` level unless a request says otherwise, and nexus
  does not send `reasoning_effort`. Moonshot itself says it tends to overthink at
  `max`. Reasoning tokens are billed as output and count toward the request's
  `max_tokens`, so a small limit can end in an empty answer with
  `finish_reason: "length"`. Leave room, and compare the recorded cost per request
  with your other economy models rather than the price per token alone.
- Repeated prompt prefixes are billed at $0.006 per 1M cached tokens. Nexus records
  the full input price, so it overstates the cost of those requests.

Sources, checked on 2026-12-29:
[quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart),
[pricing](https://platform.kimi.ai/docs/pricing/chat),
[parameters](https://platform.kimi.ai/docs/api/models-overview).

### Former catalog models

`router.model_ids.CATALOG_SUCCESSORS` maps models that left the default catalog
to the catalog model that took over their role at the same list price. Today it
holds one entry, `gemini-4-argon` → `gemini-4-carbon`, and nexus applies it
wherever Argon may still be named:

| Where Argon is named | What nexus does |
|---|---|
| A request's `model` (Chat Completions, Responses, Messages) | `rule-based` honors it with `gemini-4-carbon` when the catalog does not list Argon, unless a domain or complexity rule claims the prompt first; the rationale says "explicit request for gemini-4-argon honored by its catalog successor gemini-4-carbon" |
| `NEXUS_FAILOVER_PRIORITY`, `NEXUS_AB_MODEL_A` / `_B`, `NEXUS_CANARY_MODEL` / `NEXUS_CANARY_STABLE_MODEL` | Uses `gemini-4-carbon` instead of failing to build the strategies, and logs `former_catalog_model_setting` |
| A custom catalog passed to `NexusRouter` that lists Argon | Forwards `gemini-4-argon` unchanged, billed at $4 / $20 from 2026-12-01 with Argon's capability and context-window entries |
| A virtual key's `models` | Refused on create and update (not in the catalog); a key that allows only Argon gets `no_eligible_model`, so PATCH it to `gemini-4-carbon` |

The 2026-12-15 switch happens at Google, not in nexus. Google answers
`gemini-4-argon` with Carbon at Carbon's rates, which equal Argon's, so nexus
keeps forwarding the id of a catalog that lists it and billing $4 / $20 rather
than rewriting it; the audit log keeps the id clients send, which helps find
clients to migrate. Whenever a request names a deprecated model, the router logs
`deprecated_model_requested` with `ModelDeprecationGuard`'s verdict, read from
the router's clock; from 2026-12-15 its `routed_to` is `gemini-4-carbon`.

Carbon may spend more thinking tokens per request than Argon did. Google bills
thinking tokens (`thoughtsTokenCount`) as output, and nexus counts them in
`completion_tokens`, the cost, budgets, and the spend ledger. Nexus sets no
thinking level, and thinking shares `maxOutputTokens` (the request's
`max_tokens`) with the answer: raise `max_tokens`, and `REQUEST_TIMEOUT_SECONDS`
(default 30), if long Carbon answers come back truncated or time out.

Provider limits that affect routing and spend:

- GPT-6 and GPT-6.2 models have a 1,050,000-token window but accept at most
  922,000 input tokens (`ModelCandidate.max_input_tokens`). `token-budget` and
  `long-context-prefer` only treat a GPT-6.x model as fitting when the prompt is
  within that input limit. GPT-6.2 models return at most 128,000 output tokens;
  Gemini 4 Neon returns at most 65,536 by default.
- Long-prompt pricing (`ModelCandidate.long_prompt_pricing` and the adapter cost
  tables) bills the whole request at higher rates: GPT-6.x at 2x input / 1.5x
  output above 272,000 input tokens, and Claude Haiku 5.5 at $0.50 / $2.50 per 1M
  above 100,000 prompt tokens. Budget guardrails and recorded spend use these
  rates.
- Cost estimates use standard input and output rates only. Cached input (GPT-6.2
  Astra $0.40, GPT-6.2 Sol $0.10, Gemini 4 Neon $0.15, Gemini Helium and Hydrogen
  $0.075 per 1M; Gemini 4 and Helium support implicit caching only), cache writes
  (GPT-6.2 Astra $10, Sol $2.50 per 1M), Batch (half price for GPT-6.2; $1.50 /
  $7.50 for Neon and $0.75 / $3.75 for Helium, also their Flex prices), and the
  Priority tier ($5.40 / $27 for Neon, $2.70 / $13.50 for Helium) are not modeled.
  Google caches prompts of at least 4,096 tokens on its own, so nexus overstates
  the cost of a Gemini request that repeats a long prefix.

### Provider parameter compatibility

The current models reject or ignore sampling parameters, so the adapters send
only the fields below. A client's `temperature` is accepted by
`/v1/chat/completions`, `/v1/responses`, and `/v1/messages` (and is part of the
response-cache key), but it is never forwarded upstream, and neither is a
client's `top_p`, `logprobs`, `top_logprobs`, `reasoning_effort` / `reasoning`, or
`output_config.effort`. `tests/test_model_stack_refresh.py` pins these payloads
for every current model, and `tests/test_gpt62_neon_request_shaping.py` sends
those fields through all three APIs to GPT-6.2.

| Provider | Provider rule for current models | Nexus sends |
|---|---|---|
| OpenAI GPT-6.2 Astra / Sol | reasoning effort `none` is rejected (use `low` instead of `none` or `minimal`); remove `temperature`, `top_p`, `logprobs`, `top_logprobs`; tool calling only through the Responses API; no Flex processing | `model`, `messages`, `max_completion_tokens` |
| OpenAI GPT-6 | remove `temperature`, `top_p`, `logprobs`, `top_logprobs` unless reasoning effort is `none`; Astra and 6.1 Sol never support `none` | `model`, `messages`, `max_completion_tokens` (`max_tokens` only for legacy GPT-4.x / 3.5) |
| Anthropic Claude 5.5 / Fable 5.2 / Fable 5.1 | non-default `temperature`, `top_p`, or `top_k` returns HTTP 400 on every request (any value from API version `2026-10-21`); use `output_config.effort` instead | `model`, `max_tokens`, `messages`, optional `system` |
| Google Gemini Helium, Gemini 4 Carbon / Neon / Hydrogen, 3.8 Flash (and the deprecated Gemini 4 Argon) | remove `temperature`, `topP`, `topK` (ignored if sent); each model thinks at its default level (see below; nexus sets none); thinking tokens (`thoughtsTokenCount`) are billed as output and count toward `maxOutputTokens` | `contents`, `generationConfig.maxOutputTokens`, optional `systemInstruction` |
| Moonshot Kimi K3, K3.1 Pro, K3.2 Flash | `temperature` is fixed at 1.0 (other values error); `top_p`, `n`, and penalties are fixed; always reasons, at `max` by default (nexus sets no level) | `model`, `messages`, `max_completion_tokens` |

Google's thinking levels differ by model. Nexus has no setting for them and does not
translate a client's `reasoning_effort`, so every request runs at the default:

| Model | Accepted levels | Default |
|---|---|---|
| `gemini-helium` | `minimal`, `low`, `medium`, `high`, `xhigh` | `high` |
| `gemini-4-neon`, `gemini-4-hydrogen` | `low`, `medium`, `high`, `xhigh` | `high` |
| `gemini-4-carbon`, `gemini-3.8-flash` | `low`, `medium`, `high` | `medium` |

`minimal` works on Helium only among these models
([Gemini thinking guide](https://aistudio.google.com/docs/thinking), checked on
2026-12-24).

Each model has quality, cost, domain, and realtime-support priors. Replace or extend the catalog when onboarding provider-specific SKUs.

### How completions are priced

Provider adapters keep their own price tables (`src/adapters/*.py`), separate
from the catalog. Each completion, streamed or not, is billed once, and that
cost is what the response `cost_usd`, the spend ledger (`/v1/spend` and tenant
spend quotas), per-user budgets (`NEXUS_BUDGET_CAP_USD`),
`router_cost_usd_total`, and audit records report:

1. The adapter's price, when its table lists the model. The built-in catalog
   and the adapter tables carry the same list prices. For such a model, a
   catalog price override changes routing and pre-dispatch estimates, not the
   billed cost.
2. Otherwise, the model's catalog prices, including its `long_prompt_pricing`
   tier. This covers SKUs onboarded only through the catalog, such as
   fine-tunes (`ft:...`) or models released after the adapter tables were last
   updated. The router logs `model_price_from_catalog` (info) once per model.
3. A model that neither prices (missing from its adapter's table, with `$0`
   catalog input and output rates) fails closed: its spend could not be
   budgeted, so the router never dispatches it. Each attempt is skipped like a
   budget refusal and the request moves down the fallback chain. The router
   logs `model_price_unknown` (warning) once per model; set the model's catalog
   prices to route to it. If no candidate has a price, the request fails with
   HTTP 500 (`server_error`, code `model_price_unknown`).

Prices apply to the token counts the provider reports. Gemini reports a
thinking model's thoughts (`usageMetadata.thoughtsTokenCount`) apart from its
answer (`candidatesTokenCount`) and bills them at the output rate, so nexus
counts both as output tokens, in `usage` as well as in the billed cost.

When the budget cap (`NEXUS_BUDGET_CAP_USD`) refuses every candidate, the
request fails with HTTP 402 (`budget_exceeded`; `billing_error` on
`/v1/messages`). If an affordable candidate failed at its provider instead,
the request fails with 503 (`routing_failed`), which a retry may get past.

Pre-dispatch budget checks estimate each attempt from the catalog prices (the
prompt-token estimate plus `max_tokens`). For a custom adapter,
`BaseProviderAdapter.has_price()` defaults to `True`, so the router bills
whatever its `estimate_cost` returns, including $0 for a free self-hosted
model. Override `has_price()` to bill catalog prices for models the adapter
cannot price.

### Dated list prices

Announced list-price changes live in one table, `PRICE_SCHEDULE` in
`src/router/config.py`, and take effect without a restart or redeploy:

| Model | Price before (per 1M, input / output) | Effective (00:00 UTC) | New price |
|---|---|---|---|
| `gemini-4-carbon` | $2 / $10 | 2026-12-01 | $4 / $20 |
| `gemini-4-argon` | $2 / $10 | 2026-12-01 | $4 / $20 |
| `gemini-3.8-flash` | $0.75 / $3.75 | 2027-01-01 | $1.50 / $7.50 |

Each entry (`ScheduledPrice`) names a model id, the UTC instant it takes effect
(`effective_from`), and the new standard input and output rates per 1K tokens.
From that instant on it replaces the model's static rates wherever nexus prices
it: adapter billing (`estimate_cost`), the catalog that routing strategies rank,
pre-dispatch budget estimates, and `GET /v1/models`, and so the response
`cost_usd`, the spend ledger, budgets, audit records, and `router_cost_usd_total`.
It applies to custom catalogs passed to `NexusRouter` too. Providers publish
dates without a time of day, so nexus applies them at 00:00 UTC. Models without
an entry, and long-prompt tiers, are unchanged.

A request's prices are fixed once, when the router starts routing it: routing,
the budget estimate, every fallback attempt, and billing use the prices in effect
at that instant. A Carbon request routed at 23:59:59 UTC on 2026-11-30 is billed
$2 / $10 per 1M even if the answer arrives after midnight; the next request pays
$4 / $20. The clock is `datetime.now(UTC)`. Embedders and tests can pass
`NexusRouter(..., clock=...)` (a callable returning a timezone-aware `datetime`),
and `estimate_cost(..., at=...)` prices one instant. Custom adapters accept that
`at` keyword and honor the schedule by passing their static rates through
`router.config.list_rates`.

To add an announced change, append a `ScheduledPrice` to `PRICE_SCHEDULE` with
the provider's date and rates (positive, per 1K tokens, with a timezone-aware
`effective_from`), and keep the static catalog and adapter prices at the current
price until then:

```python
ScheduledPrice(
    model="gemini-4-carbon",
    effective_from=datetime(2026, 12, 1, tzinfo=UTC),
    input_cost_per_1k=0.004,
    output_cost_per_1k=0.020,
),
```

Once the date has passed you can move the new price into the static tables and
drop the entry.

## Canary-Cost-Blend Routing
The `canary-cost-blend` strategy is a **cost-first** counterpart to
NEXUS_CANARY_COST_BLEND_PERCENT=10.0
`NEXUS_CANARY_COST_BLEND_PERCENT` is the percentage of traffic (within
[docs/guides/CANARY_COST_BLEND_GUIDE.md](docs/guides/CANARY_COST_BLEND_GUIDE.md).

## Token-Cost-Anomaly-Shed Routing

The `token-cost-anomaly-shed` strategy tracks a rolling mean cost-per-1k-tokens
via shared `CostAnomalyStats` (populated by the engine after successful
completions). It ranks domain-eligible candidates by quality and, when the top
pick's projected cost/1k exceeds `mean * NEXUS_TOKEN_COST_ANOMALY_RATIO`,
sheds to the cheapest healthy alternative below that cost. When no cheaper
healthy option exists it falls back to pure quality ranking. Cold start (empty
stats) routes to the highest-quality eligible model.

```dotenv
NEXUS_TOKEN_COST_ANOMALY_RATIO=2.0
```

`NEXUS_TOKEN_COST_ANOMALY_RATIO` is the positive multiplier above the rolling
mean cost/1k that triggers shedding (default `2.0`).

See
[docs/guides/TOKEN_COST_ANOMALY_SHED_GUIDE.md](docs/guides/TOKEN_COST_ANOMALY_SHED_GUIDE.md).

## Semantic-cache TTL affinity

`NEXUS_SEMANTIC_CACHE_TTL_SECONDS` (default `300.0`) is the warm TTL window for semantic-cache-ttl-affinity.

## Core Settings

```dotenv
NEXUS_ENVIRONMENT=development
NEXUS_DEFAULT_STRATEGY=rule-based
NEXUS_AUDIT_LOG_PATH=migrations/audit-log.jsonl
NEXUS_SPEND_LEDGER_PATH=migrations/spend-ledger.sqlite3
NEXUS_BUDGET_CAP_USD=25.0
NEXUS_RATE_LIMIT_CAPACITY=120
NEXUS_RATE_LIMIT_REFILL_PER_SECOND=2.0
NEXUS_ENABLE_PII_SCRUBBING=false
NEXUS_QUALITY_FLOOR=0.72
NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS=512
NEXUS_CONCURRENCY_CAP=8
NEXUS_TOKEN_BUCKET_CAPACITY=10
NEXUS_TOKEN_BUCKET_REFILL_PER_SEC=1.0
NEXUS_TIER_FRONTIER_RPM=30
NEXUS_TIER_MID_RPM=60
NEXUS_TIER_ECONOMY_RPM=120
```

## Provider Credentials

```dotenv
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
GOOGLE_API_KEY=
MOONSHOT_API_KEY=
MOONSHOT_BASE_URL=https://api.moonshot.ai/v1
REQUEST_TIMEOUT_SECONDS=30
```

## A/B Routing Settings

The `ab` strategy assigns a stable bucket from the request ID and compares two configured model arms without changing application code.

```dotenv
NEXUS_AB_MODEL_A=gpt-6-luna
NEXUS_AB_MODEL_B=claude-haiku-5-5
NEXUS_AB_MODEL_A_WEIGHT=0.5
```

Use `gpt-6.3-astra`, `claude-opus-5-5`, `gemini-4-carbon`, or `kimi-k3.1-pro` for higher-quality evaluation arms when the experiment budget allows it.

## Weighted-Blend Routing Settings

The `weighted-blend` strategy selects the model that maximizes a tunable
composite of normalized quality, cost, and rolling p95 latency (cost and latency
are min-max inverted, so cheaper and faster candidates score higher). Weights are
normalized to sum to one, so only their ratios matter; all-zero weights fall back
to pure quality.

```dotenv
NEXUS_BLEND_QUALITY_WEIGHT=0.5
NEXUS_BLEND_COST_WEIGHT=0.3
NEXUS_BLEND_LATENCY_WEIGHT=0.2
```

## Budget-Aware Routing Settings

The `budget-aware` strategy is the dual of `cost-optimal`: instead of minimizing
cost subject to a quality floor, it maximizes quality subject to a hard
per-request cost ceiling. It selects the highest-quality domain-eligible model
whose estimated request cost stays within `NEXUS_REQUEST_COST_CEILING_USD`, and
falls back to the cheapest eligible model when nothing fits the ceiling.

```dotenv
NEXUS_REQUEST_COST_CEILING_USD=0.05
```

## Provider-Family Cost-Ceiling Routing Settings

The `provider-family-cost-ceiling` strategy applies OpenRouter/LiteLLM-style
spend ceilings per provider family (`openai`, `anthropic`, `google`,
`moonshot`). It selects the highest-quality domain-eligible model whose
estimated request cost stays within that family's ceiling (default from
`NEXUS_PROVIDER_FAMILY_COST_CEILING_USD` for every family), covering GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 catalog priors. When no family has an
affordable eligible model it falls back across families to the cheapest
eligible candidate. Constructor-level `family_ceilings_usd` overrides can
tighten or relax one family without changing the default.

```dotenv
NEXUS_PROVIDER_FAMILY_COST_CEILING_USD=0.05
```

See
[docs/guides/PROVIDER_FAMILY_COST_CEILING_GUIDE.md](docs/guides/PROVIDER_FAMILY_COST_CEILING_GUIDE.md).

## Soft-Family-Budget Routing Settings

The `soft-family-budget` strategy tracks **observed** rolling spend per provider
family and deprioritizes families that have crossed a soft budget. Among families
still under budget it selects the highest-quality domain-eligible model; when
every family is hot it falls back to the cheapest eligible model from another
family. Spend is recorded by the engine after successful completions into shared
`FamilySpendWindow`.

```dotenv
NEXUS_SOFT_FAMILY_BUDGET_USD=5.0
NEXUS_SOFT_FAMILY_BUDGET_WINDOW_SECONDS=3600
```

`NEXUS_SOFT_FAMILY_BUDGET_USD` is the soft rolling spend ceiling per provider
family in USD (non-negative). `NEXUS_SOFT_FAMILY_BUDGET_WINDOW_SECONDS` is the
rolling window length in seconds (positive; default one hour).

See
[docs/guides/SOFT_FAMILY_BUDGET_GUIDE.md](docs/guides/SOFT_FAMILY_BUDGET_GUIDE.md).

## Sticky-Session Routing

The `sticky-session` strategy pins every request that shares a `session_id` to a
single model via consistent hashing over the domain-eligible candidates. This
keeps multi-turn conversations on one model (stable context handling and
provider prompt-cache affinity) while spreading distinct sessions roughly
uniformly across the eligible pool for session-level load balancing. It requires
no additional configuration; the pin is derived from the request's `session_id`.

## Value Routing

The `value` strategy selects the domain-eligible model with the highest
quality-per-dollar ratio (`quality_score` divided by estimated request cost).
Unlike `cost-optimal` (minimize cost subject to a quality *floor*) and
`budget-aware` (maximize quality subject to a cost *ceiling*), it needs no
threshold to tune: it maximizes spend *efficiency* directly, favouring models
whose quality justifies their price while still choosing a premium model when
nothing cheaper is close in quality. It requires no additional configuration.

## Canary Routing

The `canary` strategy supports progressive delivery: it routes a configurable
fraction of traffic to a new *canary* model while the rest stays on a proven
*stable* model, so a regression is caught on a slice of requests before a full
cutover. Bucketing is a stable hash of `request_id`, so a given request always
lands on the same arm. Unlike the symmetric `ab` strategy, canary routing is
**health-gated**: whenever the canary provider's circuit breaker is open, all
traffic is routed to the stable model so a failing canary cannot keep drawing
its share of live traffic.

```dotenv
NEXUS_CANARY_STABLE_MODEL=gpt-6-luna
NEXUS_CANARY_MODEL=gpt-6.3-astra
NEXUS_CANARY_WEIGHT=0.1
```

`NEXUS_CANARY_WEIGHT` is the fraction of traffic (within `[0.0, 1.0]`) sent to
the canary model; both model names must exist in the catalog.

## Canary-Tier-Blend Routing

The `canary-tier-blend` strategy combines progressive canary delivery with
complexity-tier affinity. On the canary slice it prefers the canary when it
matches the inferred frontier/mid/economy tier, otherwise still routes to the
canary when healthy. Off the canary slice, or when the canary provider circuit
is open, it prefers the highest-quality domain-eligible model in the target
tier and falls back to top quality when no tier match exists. It reuses the
same `NEXUS_CANARY_*` settings as `canary`.

```dotenv
NEXUS_CANARY_STABLE_MODEL=gpt-6-luna
NEXUS_CANARY_MODEL=gpt-6.3-astra
NEXUS_CANARY_WEIGHT=0.1
```

See
[docs/guides/CANARY_TIER_BLEND_GUIDE.md](docs/guides/CANARY_TIER_BLEND_GUIDE.md).

## Shadow-Traffic-Mirror Routing

The `shadow-traffic-mirror` strategy selects a **primary** model like
`cost-optimal` (minimum estimated cost subject to `NEXUS_QUALITY_FLOOR`), then
on a deterministic `request_id` hash slice annotates the rationale with a
**shadow mirror** candidate: the highest-quality feasible model from a
different provider than the primary. The decide phase still returns one primary
model; audit trails capture the mirror for dual-run telemetry hooks.

```dotenv
NEXUS_SHADOW_TRAFFIC_PERCENT=5.0
NEXUS_QUALITY_FLOOR=0.72
```

`NEXUS_SHADOW_TRAFFIC_PERCENT` is the percentage of traffic (within
`[0.0, 100.0]`) whose rationale names a shadow mirror model.

See
[docs/guides/SHADOW_TRAFFIC_MIRROR_GUIDE.md](docs/guides/SHADOW_TRAFFIC_MIRROR_GUIDE.md).

## Latency-Budget Routing

The `latency-budget` strategy is the latency-domain dual of `budget-aware`:
instead of maximizing quality subject to a cost ceiling, it maximizes quality
subject to a hard *latency* ceiling. It selects the highest-quality
domain-eligible model whose provider rolling p95 latency stays within
`NEXUS_LATENCY_SLA_MS`, so a request only trades quality for speed when the SLA
requires it (unlike `latency-aware`, which always minimizes latency). Providers
with no recorded latency yet are treated as within the SLA so a cold start still
routes to the best model; when no provider meets the SLA it falls back to the
lowest-p95 eligible model.

```dotenv
NEXUS_LATENCY_SLA_MS=750.0
```

`NEXUS_LATENCY_SLA_MS` is the maximum acceptable provider p95 latency per
request, in milliseconds (non-negative).

## Latency-SLO-Shed Routing

The `latency-slo-shed` strategy enforces a softer latency service-level
objective than `latency-budget`. When at least one domain-eligible provider's
rolling p95 fits under `NEXUS_LATENCY_SLO_MS`, candidates above the SLO are
**shed** (excluded) and the highest-quality under-SLO model wins. When every
provider exceeds the SLO it falls back to the lowest-p95 eligible model.
Providers with no observations yet are treated as within the SLO.

```dotenv
NEXUS_LATENCY_SLO_MS=2000.0
```

`NEXUS_LATENCY_SLO_MS` is the maximum acceptable provider p95 latency per
request, in milliseconds (non-negative; default `2000`).

See
[docs/guides/LATENCY_SLO_SHED_GUIDE.md](docs/guides/LATENCY_SLO_SHED_GUIDE.md).


## Prompt-Length-Tier-Shed Routing

The `prompt-length-tier-shed` strategy sheds frontier-tier models when
`prompt_tokens_estimate` exceeds `NEXUS_PROMPT_LENGTH_TIER_TOKENS`. Long prompts
prefer the highest-quality mid/economy candidate; short prompts keep pure
quality ranking so frontier GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
models remain available for compact hard tasks.

```dotenv
NEXUS_PROMPT_LENGTH_TIER_TOKENS=8000
```

`NEXUS_PROMPT_LENGTH_TIER_TOKENS` is the prompt-token threshold that triggers
frontier shedding (integer >= 1; default `8000`).

See
[docs/guides/PROMPT_LENGTH_TIER_SHED_GUIDE.md](docs/guides/PROMPT_LENGTH_TIER_SHED_GUIDE.md).


## Retry-Budget-Aware-Failover Routing

The `retry-budget-aware-failover` strategy reads `metadata.retry_remaining`
(falling back to `NEXUS_RETRY_BUDGET_DEFAULT`) and prefers highest-quality
healthy models while budget remains. On the last attempt (`<= 1`) it failovers
to the lowest rolling-p95 healthy model so GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic still has a fast final try.

```dotenv
NEXUS_RETRY_BUDGET_DEFAULT=3
```

`NEXUS_RETRY_BUDGET_DEFAULT` is the default remaining retry count when metadata
omits `retry_remaining` (integer >= 0; default `3`).

See
[docs/guides/RETRY_BUDGET_AWARE_FAILOVER_GUIDE.md](docs/guides/RETRY_BUDGET_AWARE_FAILOVER_GUIDE.md).


## Cache-Hit-Sticky-Warm-Pool Routing

The `cache-hit-sticky-warm-pool` strategy pins identical long prompt prefixes
onto one domain-eligible model so provider prompt caches stay warm for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. Short prefixes fall back to
`session_id`. Unhealthy sticky primaries failover along a deterministic ring.

```dotenv
NEXUS_CACHE_HIT_STICKY_MIN_CHARS=64
```

`NEXUS_CACHE_HIT_STICKY_MIN_CHARS` is the minimum prefix length before sticky
hashing activates (integer >= 1; default `64`).

See
[docs/guides/CACHE_HIT_STICKY_WARM_POOL_GUIDE.md](docs/guides/CACHE_HIT_STICKY_WARM_POOL_GUIDE.md).

## Embedding-Cache-Key-Namespace Routing

The `embedding-cache-key-namespace` strategy pins sticky/cache routing under a
tenant-isolated namespace so embedding-cache keys do not collide across tenants
for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_EMBEDDING_CACHE_NAMESPACE_PREFIX=embed
```

`NEXUS_EMBEDDING_CACHE_NAMESPACE_PREFIX` is prepended to the tenant/session
scope before sticky hashing (non-empty string; default `embed`).

See
[docs/guides/EMBEDDING_CACHE_KEY_NAMESPACE_GUIDE.md](docs/guides/EMBEDDING_CACHE_KEY_NAMESPACE_GUIDE.md).


## Circuit-Breaker-Half-Open-Probe Routing

The `circuit-breaker-half-open-probe` strategy prefers healthy closed providers
and allows only limited concurrent probes into half-open/recovering providers
for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_CIRCUIT_HALF_OPEN_PROBE_BUDGET=2
```

`NEXUS_CIRCUIT_HALF_OPEN_PROBE_BUDGET` is the maximum concurrent in-flight
attempts across half-open providers before probes are deferred (integer >= 1;
default `2`).

See
[docs/guides/CIRCUIT_BREAKER_HALF_OPEN_PROBE_GUIDE.md](docs/guides/CIRCUIT_BREAKER_HALF_OPEN_PROBE_GUIDE.md).


## Epsilon-Greedy Routing

The `epsilon-greedy` strategy is a classic bandit policy over the model catalog:
with probability `NEXUS_EPSILON` it *explores* by picking uniformly among
domain-eligible candidates (via a second stable hash of `request_id`), and
otherwise *exploits* by selecting the highest-`quality_score` eligible model.
Bucketing matches canary/A/B (`sha256(request_id)[:8] / 0xFFFFFFFF`), so a given
request always resolves to the same arm for replay and auditability while
distinct requests still explore at the configured rate. Useful when quality
priors are mostly trusted but you still want a small live sample across
GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1.

```dotenv
NEXUS_EPSILON=0.1
```

`NEXUS_EPSILON` is the explore probability within `[0.0, 1.0]` (default `0.1`).
See [docs/guides/EPSILON_GREEDY_GUIDE.md](docs/guides/EPSILON_GREEDY_GUIDE.md).

## Adaptive-Exploration Routing

The `adaptive-exploration` strategy is a decaying epsilon-greedy bandit over the
model catalog. It starts at `NEXUS_ADAPTIVE_EXPLORATION_BASE` explore probability
while `SuccessStats` are empty, then decays toward
`NEXUS_ADAPTIVE_EXPLORATION_MIN` as total provider successes grow:

`epsilon = min + (base - min) / (1 + total_successes)`.

Explore/exploit bucketing matches canary/A/B/`epsilon-greedy`, so a given
request stays replayable while early traffic still samples GPT-6, Claude Opus
5.5, Gemini 4, and Kimi K3.1 more broadly than a fixed epsilon.

```dotenv
NEXUS_ADAPTIVE_EXPLORATION_BASE=0.2
NEXUS_ADAPTIVE_EXPLORATION_MIN=0.02
```

Both values are explore probabilities within `[0.0, 1.0]`; `min` must be `<=`
`base`. Defaults are `0.2` → `0.02`. See
[docs/guides/ADAPTIVE_EXPLORATION_GUIDE.md](docs/guides/ADAPTIVE_EXPLORATION_GUIDE.md).

## Sticky-Region-Failover Routing

The `sticky-region-failover` strategy combines geo-region preference with
session stickiness and ordered failover. It walks an ordered region list (request
`region` first, then `NEXUS_STICKY_REGION_FAILOVER_PREFERENCES`), selects the
first region with at least one healthy domain-eligible model, and pins
`session_id` to one model in that pool via consistent hashing. When the
preferred region has no healthy providers it advances to the next region while
keeping sticky affinity inside the active pool.

```dotenv
NEXUS_STICKY_REGION_FAILOVER_PREFERENCES=["eu","us","cn","global"]
```

`NEXUS_STICKY_REGION_FAILOVER_PREFERENCES` is the ordered failover list used
when a request omits `region`. Request `region` is always tried first.

See
[docs/guides/STICKY_REGION_FAILOVER_GUIDE.md](docs/guides/STICKY_REGION_FAILOVER_GUIDE.md).

## Sticky-Tenant-Hash Routing

The `sticky-tenant-hash` strategy pins each tenant to a primary model using
consistent hashing on `metadata.tenant_id` (then `metadata.user_id`,
`metadata.sticky_key`, top-level `user_id`, and finally `session_id`). Unlike
`sticky-session`, which hashes only `session_id` for multi-turn conversational
affinity, this strategy keeps GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
traffic stable per customer across sessions. When the sticky primary provider is
unhealthy the strategy walks a deterministic ring to the next healthy candidate.

No additional `NEXUS_*` environment variables are required. Select the strategy
via `NEXUS_DEFAULT_STRATEGY=sticky-tenant-hash` or the `X-Router-Strategy`
header and pass `metadata.tenant_id` on each request.

See
[docs/guides/STICKY_TENANT_HASH_GUIDE.md](docs/guides/STICKY_TENANT_HASH_GUIDE.md).

## Multi-Region-Latency-Hedge Routing

The `multi-region-latency-hedge` strategy keeps GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic on the highest-quality model in the request's
primary region (`request.region`, default `global`). When that model's provider
rolling **p50** exceeds `NEXUS_LATENCY_HEDGE_MS`, and at least one
secondary-region candidate exists, it hedges to the lowest-p50 secondary model.
Otherwise it stays on the primary quality preference. Providers with no
observations yet report `0.0` p50 and keep primary routing.

```dotenv
NEXUS_LATENCY_HEDGE_MS=500.0
```

`NEXUS_LATENCY_HEDGE_MS` is the primary-region provider p50 threshold in
milliseconds that triggers hedging (non-negative; default `500`).

See
[docs/guides/MULTI_REGION_LATENCY_HEDGE_GUIDE.md](docs/guides/MULTI_REGION_LATENCY_HEDGE_GUIDE.md).

## Token-Budget Routing

The `token-budget` strategy maximizes quality subject to a hard token ceiling: it
selects the highest-quality domain-eligible model whose
`min(context_window, request.token_budget)` can hold
`prompt_tokens_estimate + max_tokens` and whose maximum input (GPT-6: 922,000
tokens) holds the prompt. Useful for long RAG contexts across
GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1 without risking provider
context overflows. Fallback chains only contain other fitting models. When no
model fits it falls back to the eligible candidate with the most prompt room
after reserving `max_tokens`. Requires no additional env vars; set `token_budget` on the
request (default `4096`). See
[docs/guides/TOKEN_BUDGET_GUIDE.md](docs/guides/TOKEN_BUDGET_GUIDE.md).

## SLO-Aware Routing

The `slo-aware` strategy maximizes quality subject to a rolling availability SLO:
it selects the highest-quality domain-eligible model whose provider success rate
meets `NEXUS_AVAILABILITY_SLO` (default `0.99`). Useful when soft degradation
would otherwise keep routing to GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi
K3.1 providers that are burning error budget. Providers with no observations yet
are treated as healthy; when nothing meets the SLO it falls back to the highest
success-rate eligible model. See
[docs/guides/SLO_AWARE_GUIDE.md](docs/guides/SLO_AWARE_GUIDE.md).

```dotenv
NEXUS_AVAILABILITY_SLO=0.99
```

## Adaptive-Timeout Routing

The `adaptive-timeout` strategy combines the latency-budget and SLO-aware signal
stores: it derives a timeout budget from the request latency requirement,
provider rolling p95 latency, and recent success/error signals. Realtime
requests use `NEXUS_LATENCY_SLA_MS` as the base budget, batch requests receive a
wider budget, and provider failures inflate the effective latency. Useful when
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic should prefer faster
models during provider latency spikes but keep higher-quality slower models when
the budget is comfortable. See
[docs/guides/ADAPTIVE_TIMEOUT_GUIDE.md](docs/guides/ADAPTIVE_TIMEOUT_GUIDE.md).

```dotenv
NEXUS_DEFAULT_STRATEGY=adaptive-timeout
NEXUS_LATENCY_SLA_MS=750
```

## Semantic-Cache Routing

The `semantic-cache` strategy is Portkey/LiteLLM-style cache-aware routing: when
`request.metadata.cache_hit` is truthy it prefers the cheapest domain-eligible
realtime model among GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1; on a
miss it falls through to `cost-optimal` under `NEXUS_QUALITY_FLOOR`. Useful when
an upstream semantic cache already resolved the answer and frontier spend would
be wasted. See
[docs/guides/SEMANTIC_CACHE_STRATEGY_GUIDE.md](docs/guides/SEMANTIC_CACHE_STRATEGY_GUIDE.md).

## Failover-Priority Routing

`failover-priority` selects the first model in `NEXUS_FAILOVER_PRIORITY` whose
provider circuit allows a call. The default order is GPT-6.3 Astra → Claude Opus
5.5 → Gemini 4 Carbon → Kimi K3.1 Pro. The engine can reorder up to three backups
by provider health. If all circuits are open, the strategy still selects the
first listed catalog model, but dispatch skips open circuits. Run the
[offline failover drill](docs/guides/FAILOVER_PRIORITY_GUIDE.md#offline-failover-drill)
to see the difference between a retry and a change of primary.

```dotenv
NEXUS_FAILOVER_PRIORITY=["gpt-6.3-astra","claude-opus-5-5","gemini-4-carbon","kimi-k3.1-pro"]
```

If this list, `NEXUS_AB_MODEL_A` / `NEXUS_AB_MODEL_B`, or `NEXUS_CANARY_MODEL` /
`NEXUS_CANARY_STABLE_MODEL` still names the deprecated `gemini-4-argon`, the
router uses `gemini-4-carbon`, its successor in the catalog, and logs
`former_catalog_model_setting` when it starts (see
[Former catalog models](#former-catalog-models)).

## Provider-Health Score Blend Routing
The `provider-health-score-blend` strategy is LiteLLM/Portkey-style
health-aware routing for the default GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 catalog mix. It scores domain-eligible models by blending rolling
provider success rate, inverse normalized provider p95 latency, model
`quality_score`, and inverse normalized estimated request cost. Provider circuit
availability is a hard gate: when any candidate's circuit is closed, open
circuits are excluded from primary scoring; when every circuit is open, Nexus
still returns the best scored model so decide-time remains deterministic.
```dotenv
NEXUS_HEALTH_BLEND_SUCCESS_WEIGHT=0.35
NEXUS_HEALTH_BLEND_LATENCY_WEIGHT=0.25
NEXUS_HEALTH_BLEND_QUALITY_WEIGHT=0.25
NEXUS_HEALTH_BLEND_COST_WEIGHT=0.15
```
Weights are non-negative and normalized to sum to one, so only ratios matter.
All-zero weights fall back to pure quality. See
[docs/guides/PROVIDER_HEALTH_SCORE_BLEND_GUIDE.md](docs/guides/PROVIDER_HEALTH_SCORE_BLEND_GUIDE.md).

## Health/Cost/Latency Routing
The `health-cost-latency` strategy is LiteLLM/Portkey-style ternary routing for
the default GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 catalog mix. It
scores domain-eligible models by blending rolling provider success rate, inverse
normalized estimated request cost, and inverse normalized rolling provider p95
latency — without circuit-breaker gating or a separate quality component.
```dotenv
NEXUS_HCL_HEALTH_WEIGHT=0.4
NEXUS_HCL_COST_WEIGHT=0.3
NEXUS_HCL_LATENCY_WEIGHT=0.3
```
Weights are non-negative and normalized to sum to one, so only ratios matter.
All-zero weights fall back to pure health (success rate). See
[docs/guides/HEALTH_COST_LATENCY_GUIDE.md](docs/guides/HEALTH_COST_LATENCY_GUIDE.md).

## Soft-Rate-Limit Routing
The `soft-rate-limit` strategy is LiteLLM/Portkey-style soft backoff for
providers that recently returned 429 or rate-limit shaped errors. It prefers
healthy domain-eligible providers with fewer recent rate-limit observations,
then breaks ties by quality and estimated request cost. Successful attempts add
non-rate-limit observations, so GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi
K3.1 traffic can return to a provider after quota pressure cools down. No
additional `NEXUS_*` setting is required; select it with
`NEXUS_DEFAULT_STRATEGY=soft-rate-limit` or per request with
`X-Router-Strategy: soft-rate-limit`. See
[docs/guides/SOFT_RATE_LIMIT_GUIDE.md](docs/guides/SOFT_RATE_LIMIT_GUIDE.md).
## Least-Busy Routing
The `least-busy` strategy selects the highest-quality domain-eligible model on
the provider with the lowest live in-flight load score. The router increments
the provider counter immediately before dispatch and decrements it in a
completion/failure cleanup path, so concurrent requests spread away from
currently saturated providers. If multiple providers have the same load, ties
prefer higher `quality_score`, then lower estimated request cost.
No additional `NEXUS_*` setting is required; select it with
`NEXUS_DEFAULT_STRATEGY=least-busy` or per request with
`X-Router-Strategy: least-busy`. See
[docs/guides/LEAST_BUSY_GUIDE.md](docs/guides/LEAST_BUSY_GUIDE.md).
## Prompt-Prefix-Cache Routing
The `prompt-prefix-cache` strategy gives long reusable system prompts sticky
provider/model affinity for OpenRouter/LiteLLM-style prompt caching. It hashes
the first `NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS` characters of joined `system`
messages and buckets that prefix across domain-eligible candidates, so requests
sharing a long prefix keep hitting the same GPT-6 / Claude Opus 5.5 / Gemini
4 / Kimi K3.1 provider/model cache. Requests without a sufficiently long system
prompt fall back to `cost-optimal` under `NEXUS_QUALITY_FLOOR`.
NEXUS_PROMPT_PREFIX_CACHE_MIN_CHARS=512
See
[docs/guides/PROMPT_PREFIX_CACHE_STRATEGY_GUIDE.md](docs/guides/PROMPT_PREFIX_CACHE_STRATEGY_GUIDE.md).
## Cost/Latency Pareto Routing
The `cost-latency-pareto` strategy keeps only non-dominated domain-eligible
candidates under estimated request cost and rolling provider p95 latency, then
breaks ties by higher `quality_score` (then lower cost, lower latency, and model
name). Cold providers start at p95 `0.0`, so equal-latency startups collapse to
the cheapest frontier before the quality tie-break. No additional `NEXUS_*`
setting is required; select it with `NEXUS_DEFAULT_STRATEGY=cost-latency-pareto`
or per request with `X-Router-Strategy: cost-latency-pareto`. See
[docs/guides/COST_LATENCY_PARETO_GUIDE.md](docs/guides/COST_LATENCY_PARETO_GUIDE.md).

## Concurrency-Cap Routing
The `concurrency-cap` strategy is a LiteLLM/Portkey-style provider saturation
guard for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. It reads
the same live `InflightStats` counters as `least-busy`, skips providers whose
current in-flight count is at or above `NEXUS_CONCURRENCY_CAP`, and selects the
highest-quality domain-eligible model among the remaining providers. If every
eligible provider is already capped, it degrades deterministically to the
least-loaded eligible provider and records that condition in the rationale.

```dotenv
NEXUS_DEFAULT_STRATEGY=concurrency-cap
NEXUS_CONCURRENCY_CAP=8
```

`NEXUS_CONCURRENCY_CAP` is the maximum live attempts per provider before new
primary traffic is steered elsewhere (minimum `1`). See
[docs/guides/CONCURRENCY_CAP_GUIDE.md](docs/guides/CONCURRENCY_CAP_GUIDE.md).

## Token-Bucket-Burst Routing
The `token-bucket-burst` strategy is LiteLLM/Portkey/OpenRouter-style bursty quota
routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. Each
provider keeps a shared token bucket that refills over time. Primary selection
prefers providers with at least one available token, then breaks ties by quality
and estimated request cost. When every bucket is empty, Nexus falls back to the
highest remaining token fraction, then to the cheapest eligible model, and still
consumes one token from the chosen provider so buckets drain gradually instead
of hard-blocking.

```dotenv
NEXUS_DEFAULT_STRATEGY=token-bucket-burst
NEXUS_TOKEN_BUCKET_CAPACITY=10
NEXUS_TOKEN_BUCKET_REFILL_PER_SEC=1.0
```

`NEXUS_TOKEN_BUCKET_CAPACITY` is the per-provider burst ceiling (minimum `1`).
`NEXUS_TOKEN_BUCKET_REFILL_PER_SEC` is the refill rate in tokens per second and
must be positive. See
[docs/guides/TOKEN_BUCKET_BURST_GUIDE.md](docs/guides/TOKEN_BUCKET_BURST_GUIDE.md).

## Model-Tier-Rate-Limit Routing
The `model-tier-rate-limit` strategy is LiteLLM/Portkey-style tier-aware soft RPM
routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. It
infers each candidate's frontier/mid/economy tier from its model name, tracks
rolling per-provider request timestamps, and prefers providers still under the
tier-specific RPM ceiling. When every eligible provider is saturated it falls
back to the least-saturated provider, then quality and estimated cost.

```dotenv
NEXUS_DEFAULT_STRATEGY=model-tier-rate-limit
NEXUS_TIER_FRONTIER_RPM=30
NEXUS_TIER_MID_RPM=60
NEXUS_TIER_ECONOMY_RPM=120
```

`NEXUS_TIER_FRONTIER_RPM` defaults to `30`, `NEXUS_TIER_MID_RPM` to `60`, and
`NEXUS_TIER_ECONOMY_RPM` to `120`. Each must be at least `1`. See
[docs/guides/MODEL_TIER_RATE_LIMIT_GUIDE.md](docs/guides/MODEL_TIER_RATE_LIMIT_GUIDE.md).

## Per-Request Strategy Selection

Set `X-Router-Strategy` to one of:

- `rule-based`
- `classifier`
- `cost-optimal`
- `latency-aware`
- `reliability-aware`
- `weighted-blend`
- `budget-aware`
- `sticky-session`
- `value`
- `canary`
- `latency-budget`
- `complexity-tier`
- `round-robin`
- `cascade`
- `epsilon-greedy`
- `adaptive-exploration`
- `geo-region`
- `region-tier-affinity`
- `token-budget`
- `slo-aware`
- `semantic-cache`
- `least-busy`
- `prompt-prefix-cache`
- `concurrency-cap`
- `soft-rate-limit`
- `cost-latency-pareto`
- `token-bucket-burst`
- `model-tier-rate-limit`
- `failover-priority`
- `provider-health-score-blend`
- `health-cost-latency`
- `embedding-cache-key-namespace`
- `circuit-breaker-half-open-probe`
- `feedback-aware`
- `ab`

If the header is absent, Nexus uses `NEXUS_DEFAULT_STRATEGY`.

## Built-In Model Catalog

The default catalog lives in `src/router/config.py` and includes:

- OpenAI: `gpt-6.3-astra` (frontier), `gpt-6-luna` (balanced, lowest cost),
  `gpt-6.2-sol` (everyday)
- Anthropic: `claude-opus-5-5` (safety / medical / legal), `claude-haiku-5-5` (fast)
- Google: `gemini-4-carbon` (pro, paid tier only), `gemini-3.8-flash` (flash),
  `gemini-4-neon` (frontier, paid tier only)
- Moonshot: `kimi-k3.1-pro`

Costs are provider list prices verified on 2026-12-06 (GPT-6.2 / GPT-6, Claude 5.5,
Gemini 4 Carbon / Neon / 3.8 Flash, Kimi K3.1) and context windows come from the
provider model pages. Announced changes take effect on their date without a
redeploy (see "Dated list prices" below): Gemini 4 Carbon rose to $4 / $20 per 1M
tokens on 2026-12-01, when its introductory price ended, and Gemini 3.8 Flash rises
to $1.50 / $7.50 on 2027-01-01. Update the catalog and the adapter price tables
together when a list price changes without notice.

Gemini 4 Carbon took over the Google pro role from Gemini 4 Argon on 2026-12-06,
with Argon's quality prior (0.95). Google deprecated Argon on 2026-12-01 and, from
2026-12-15, answers every `gemini-4-argon` request with Carbon at Carbon rates,
with the same API schema and rate limits; both list at $4 / $20 per 1M tokens.
Carbon is Google's direct replacement; Gemini 4 Neon, already in the catalog, is
the faster, lower-cost choice Google also points to.

GPT-6.2 Astra ($8 / $40 per 1M) supersedes GPT-6 Astra ($10 / $50) as the frontier
role, and GPT-6.2 Sol ($2 / $10) supersedes GPT-6.1 Sol at the same price. Gemini 4
Neon ($3 / $15) is frontier-level and sits between Hydrogen and Carbon. Neon and
Carbon are served on Google's paid tier only, so remove them from the catalog
when `GOOGLE_API_KEY` is a free-tier key. GPT-6.2 Sol (quality prior 0.92) and Neon
(0.94) follow the seven role models: they are routable and pinnable, but no
`rule-based` rule picks them.

Adapter price tables (`src/adapters/*.py`) also cover current models outside the
default catalog, so they are billed correctly once you add them to the catalog:
`gpt-6.1-terra` ($1 / $5 per 1M), `claude-fable-5-2` ($8 / $40),
`claude-opus-5-6` ($4 / $20), `claude-sonnet-5-6` and `claude-sonnet-5-5` ($2 / $10),
`gemini-helium` and `gemini-4-hydrogen` ($1.50 / $7.50),
`gemini-3.5-flash-lite` ($0.30 / $2.50), `kimi-k3.2-flash` ($0.30 / $1.20),
`kimi-k3.1-pro-highspeed` ($4 / $20), and `kimi-k3` ($3 / $15). `gpt-6-astra` ($10 / $50), `gpt-6.1-sol` ($2 / $10), and
`claude-fable-5-1` ($10 / $50) are superseded but still served and priced;
`ModelDeprecationGuard` does not flag them. The deprecated `gemini-4-argon`
($4 / $20 since 2026-12-01) stays priced for catalogs that still list it. Gemini
Helium, released on 2026-12-18, succeeds Gemini 4 Hydrogen at the same price;
Google still serves Hydrogen. The flash role stays on 3.8 Flash while Helium costs
twice as much; their prices converge on 2027-01-01. Gemini 2.5 Pro and 2.5 Flash
are deprecated: since 2026-12-01 Google serves them with Gemini 3.8 Flash and
Gemini 3.5 Flash-Lite at those models' rates. Gemini 2.5 Flash-Lite is not
deprecated.

Anthropic retired `claude-sonnet-4-5` (deprecated 2026-09-30) from the Claude API
on 2026-11-30 and retires `claude-opus-4-5` (deprecated 2026-11-23) on 2027-01-22;
requests to a retired model fail. Neither is in the catalog or the adapter price
tables; `ModelDeprecationGuard` warns on both (and their dated IDs) until those
dates and blocks them from then on (see the
[Model deprecation guard guide](docs/guides/MODEL_DEPRECATION_GUARD_GUIDE.md)).
OpenAI's Healthcare model configurations (`gpt-6.2-sol-healthcare` and three
others, released 2026-11-24) run only on the Responses API, so nexus does not
route them: the OpenAI adapter calls Chat Completions. Anthropic removed fast
mode (`speed: "fast"`) from `claude-opus-4-8` on 2026-11-30; nexus never
forwards `speed`.

### Add Gemini Helium to the catalog

A model has to be in the catalog before a request can name it. Until then nexus
treats `"model": "gemini-helium"` as a hint it cannot follow and picks a catalog
model instead. To opt in, add a row to the dictionary that
`default_model_catalog()` returns in `src/router/config.py`, or pass your own
`model_catalog=` to `NexusRouter`:

```python
"gemini-helium": ModelCandidate(
    model="gemini-helium",
    provider="google",
    quality_score=0.90,
    input_cost_per_1k=0.0015,
    output_cost_per_1k=0.0075,
    supports_domains={DomainTag.CODE, DomainTag.GENERAL},
    supports_realtime=False,
    context_window=1_048_576,
    supported_regions={"us", "eu", "global"},
),
```

`quality_score` is your routing preference, not a benchmark result; 0.90 puts
Helium between Gemini 3.8 Flash (0.81) and Gemini 4 Neon (0.94). The same row with
`gemini-4-hydrogen` keeps Hydrogen available. The adapter prices, tool support, and
context window of both are built in.

Helium is not a default because one more Google row changes requests that never
name it. With this row in the default catalog:

- `region-tier-affinity` sends mid-complexity EU requests to Helium instead of
  Claude Haiku 5.5, whose base price ($0.10 / $0.50) is one fifteenth of Helium's.
- `token-budget` keeps three fallbacks. For a prompt of about a million tokens all
  three are then Google models, so a Google outage fails the request instead of
  reaching Kimi K3.1 Pro.

### Opt in to Kimi K3.2 Flash

Moonshot's first Flash model (`kimi-k3.2-flash`, December 2026) is meant for
high-volume and latency-sensitive work; Moonshot still recommends Kimi K3.1 Pro for
complex planning and code review. Its price, tool support, and context window are
built in, so one catalog row is enough:

```python
"kimi-k3.2-flash": ModelCandidate(
    model="kimi-k3.2-flash",
    provider="moonshot",
    quality_score=0.70,
    input_cost_per_1k=0.0003,
    output_cost_per_1k=0.0012,
    supports_domains={DomainTag.CODE, DomainTag.GENERAL},
    context_window=1_048_576,
    supported_regions={"cn", "global"},
),
```

`quality_score` is your routing preference, not a benchmark result; 0.70 keeps Flash
below Kimi K3.1 Pro (0.76). The regions copy the Kimi K3.1 Pro row. The model name contains
`flash`, so strategies that compare tiers treat it as an economy model.

Two things to plan for:

- It always reasons, at its `max` level unless a request says otherwise, and nexus
  does not send `reasoning_effort`. Moonshot itself says it tends to overthink at
  `max`. Reasoning tokens are billed as output and count toward the request's
  `max_tokens`, so a small limit can end in an empty answer with
  `finish_reason: "length"`. Leave room, and compare the recorded cost per request
  with your other economy models rather than the price per token alone.
- Repeated prompt prefixes are billed at $0.006 per 1M cached tokens. Nexus records
  the full input price, so it overstates the cost of those requests.

Sources, checked on 2026-12-29:
[quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart),
[pricing](https://platform.kimi.ai/docs/pricing/chat),
[parameters](https://platform.kimi.ai/docs/api/models-overview).

### Former catalog models

`router.model_ids.CATALOG_SUCCESSORS` maps models that left the default catalog
to the catalog model that took over their role at the same list price. Today it
holds one entry, `gemini-4-argon` → `gemini-4-carbon`, and nexus applies it
wherever Argon may still be named:

| Where Argon is named | What nexus does |
|---|---|
| A request's `model` (Chat Completions, Responses, Messages) | `rule-based` honors it with `gemini-4-carbon` when the catalog does not list Argon, unless a domain or complexity rule claims the prompt first; the rationale says "explicit request for gemini-4-argon honored by its catalog successor gemini-4-carbon" |
| `NEXUS_FAILOVER_PRIORITY`, `NEXUS_AB_MODEL_A` / `_B`, `NEXUS_CANARY_MODEL` / `NEXUS_CANARY_STABLE_MODEL` | Uses `gemini-4-carbon` instead of failing to build the strategies, and logs `former_catalog_model_setting` |
| A custom catalog passed to `NexusRouter` that lists Argon | Forwards `gemini-4-argon` unchanged, billed at $4 / $20 from 2026-12-01 with Argon's capability and context-window entries |
| A virtual key's `models` | Refused on create and update (not in the catalog); a key that allows only Argon gets `no_eligible_model`, so PATCH it to `gemini-4-carbon` |

The 2026-12-15 switch happens at Google, not in nexus. Google answers
`gemini-4-argon` with Carbon at Carbon's rates, which equal Argon's, so nexus
keeps forwarding the id of a catalog that lists it and billing $4 / $20 rather
than rewriting it; the audit log keeps the id clients send, which helps find
clients to migrate. Whenever a request names a deprecated model, the router logs
`deprecated_model_requested` with `ModelDeprecationGuard`'s verdict, read from
the router's clock; from 2026-12-15 its `routed_to` is `gemini-4-carbon`.

Carbon may spend more thinking tokens per request than Argon did. Google bills
thinking tokens (`thoughtsTokenCount`) as output, and nexus counts them in
`completion_tokens`, the cost, budgets, and the spend ledger. Nexus sets no
thinking level, and thinking shares `maxOutputTokens` (the request's
`max_tokens`) with the answer: raise `max_tokens`, and `REQUEST_TIMEOUT_SECONDS`
(default 30), if long Carbon answers come back truncated or time out.

Provider limits that affect routing and spend:

- GPT-6 and GPT-6.2 models have a 1,050,000-token window but accept at most
  922,000 input tokens (`ModelCandidate.max_input_tokens`). `token-budget` and
  `long-context-prefer` only treat a GPT-6.x model as fitting when the prompt is
  within that input limit. GPT-6.2 models return at most 128,000 output tokens;
  Gemini 4 Neon returns at most 65,536 by default.
- Long-prompt pricing (`ModelCandidate.long_prompt_pricing` and the adapter cost
  tables) bills the whole request at higher rates: GPT-6.x at 2x input / 1.5x
  output above 272,000 input tokens, and Claude Haiku 5.5 at $0.50 / $2.50 per 1M
  above 100,000 prompt tokens. Budget guardrails and recorded spend use these
  rates.
- Cost estimates use standard input and output rates only. Cached input (GPT-6.2
  Astra $0.40, GPT-6.2 Sol $0.10, Gemini 4 Neon $0.15, Gemini Helium and Hydrogen
  $0.075 per 1M; Gemini 4 and Helium support implicit caching only), cache writes
  (GPT-6.2 Astra $10, Sol $2.50 per 1M), Batch (half price for GPT-6.2; $1.50 /
  $7.50 for Neon and $0.75 / $3.75 for Helium, also their Flex prices), and the
  Priority tier ($5.40 / $27 for Neon, $2.70 / $13.50 for Helium) are not modeled.
  Google caches prompts of at least 4,096 tokens on its own, so nexus overstates
  the cost of a Gemini request that repeats a long prefix.

### Provider parameter compatibility

The current models reject or ignore sampling parameters, so the adapters send
only the fields below. A client's `temperature` is accepted by
`/v1/chat/completions`, `/v1/responses`, and `/v1/messages` (and is part of the
response-cache key), but it is never forwarded upstream, and neither is a
client's `top_p`, `logprobs`, `top_logprobs`, `reasoning_effort` / `reasoning`, or
`output_config.effort`. `tests/test_model_stack_refresh.py` pins these payloads
for every current model, and `tests/test_gpt62_neon_request_shaping.py` sends
those fields through all three APIs to GPT-6.2.

| Provider | Provider rule for current models | Nexus sends |
|---|---|---|
| OpenAI GPT-6.2 Astra / Sol | reasoning effort `none` is rejected (use `low` instead of `none` or `minimal`); remove `temperature`, `top_p`, `logprobs`, `top_logprobs`; tool calling only through the Responses API; no Flex processing | `model`, `messages`, `max_completion_tokens` |
| OpenAI GPT-6 | remove `temperature`, `top_p`, `logprobs`, `top_logprobs` unless reasoning effort is `none`; Astra and 6.1 Sol never support `none` | `model`, `messages`, `max_completion_tokens` (`max_tokens` only for legacy GPT-4.x / 3.5) |
| Anthropic Claude 5.5 / Fable 5.2 / Fable 5.1 | non-default `temperature`, `top_p`, or `top_k` returns HTTP 400 on every request (any value from API version `2026-10-21`); use `output_config.effort` instead | `model`, `max_tokens`, `messages`, optional `system` |
| Google Gemini Helium, Gemini 4 Carbon / Neon / Hydrogen, 3.8 Flash (and the deprecated Gemini 4 Argon) | remove `temperature`, `topP`, `topK` (ignored if sent); each model thinks at its default level (see below; nexus sets none); thinking tokens (`thoughtsTokenCount`) are billed as output and count toward `maxOutputTokens` | `contents`, `generationConfig.maxOutputTokens`, optional `systemInstruction` |
| Moonshot Kimi K3, K3.1 Pro, K3.2 Flash | `temperature` is fixed at 1.0 (other values error); `top_p`, `n`, and penalties are fixed; always reasons, at `max` by default (nexus sets no level) | `model`, `messages`, `max_completion_tokens` |

Google's thinking levels differ by model. Nexus has no setting for them and does not
translate a client's `reasoning_effort`, so every request runs at the default:

| Model | Accepted levels | Default |
|---|---|---|
| `gemini-helium` | `minimal`, `low`, `medium`, `high`, `xhigh` | `high` |
| `gemini-4-neon`, `gemini-4-hydrogen` | `low`, `medium`, `high`, `xhigh` | `high` |
| `gemini-4-carbon`, `gemini-3.8-flash` | `low`, `medium`, `high` | `medium` |

`minimal` works on Helium only among these models
([Gemini thinking guide](https://aistudio.google.com/docs/thinking), checked on
2026-12-24).

Each model has quality, cost, domain, and realtime-support priors. Replace or extend the catalog when onboarding provider-specific SKUs.

### How completions are priced

Provider adapters keep their own price tables (`src/adapters/*.py`), separate
from the catalog. Each completion, streamed or not, is billed once, and that
cost is what the response `cost_usd`, the spend ledger (`/v1/spend` and tenant
spend quotas), per-user budgets (`NEXUS_BUDGET_CAP_USD`),
`router_cost_usd_total`, and audit records report:

1. The adapter's price, when its table lists the model. The built-in catalog
   and the adapter tables carry the same list prices. For such a model, a
   catalog price override changes routing and pre-dispatch estimates, not the
   billed cost.
2. Otherwise, the model's catalog prices, including its `long_prompt_pricing`
   tier. This covers SKUs onboarded only through the catalog, such as
   fine-tunes (`ft:...`) or models released after the adapter tables were last
   updated. The router logs `model_price_from_catalog` (info) once per model.
3. A model that neither prices (missing from its adapter's table, with `$0`
   catalog input and output rates) fails closed: its spend could not be
   budgeted, so the router never dispatches it. Each attempt is skipped like a
   budget refusal and the request moves down the fallback chain. The router
   logs `model_price_unknown` (warning) once per model; set the model's catalog
   prices to route to it. If no candidate has a price, the request fails with
   HTTP 500 (`server_error`, code `model_price_unknown`).

Prices apply to the token counts the provider reports. Gemini reports a
thinking model's thoughts (`usageMetadata.thoughtsTokenCount`) apart from its
answer (`candidatesTokenCount`) and bills them at the output rate, so nexus
counts both as output tokens, in `usage` as well as in the billed cost.

When the budget cap (`NEXUS_BUDGET_CAP_USD`) refuses every candidate, the
request fails with HTTP 402 (`budget_exceeded`; `billing_error` on
`/v1/messages`). If an affordable candidate failed at its provider instead,
the request fails with 503 (`routing_failed`), which a retry may get past.

Pre-dispatch budget checks estimate each attempt from the catalog prices (the
prompt-token estimate plus `max_tokens`). For a custom adapter,
`BaseProviderAdapter.has_price()` defaults to `True`, so the router bills
whatever its `estimate_cost` returns, including $0 for a free self-hosted
model. Override `has_price()` to bill catalog prices for models the adapter
cannot price.

### Dated list prices

Announced list-price changes live in one table, `PRICE_SCHEDULE` in
`src/router/config.py`, and take effect without a restart or redeploy:

| Model | Price before (per 1M, input / output) | Effective (00:00 UTC) | New price |
|---|---|---|---|
| `gemini-4-carbon` | $2 / $10 | 2026-12-01 | $4 / $20 |
| `gemini-4-argon` | $2 / $10 | 2026-12-01 | $4 / $20 |
| `gemini-3.8-flash` | $0.75 / $3.75 | 2027-01-01 | $1.50 / $7.50 |

Each entry (`ScheduledPrice`) names a model id, the UTC instant it takes effect
(`effective_from`), and the new standard input and output rates per 1K tokens.
From that instant on it replaces the model's static rates wherever nexus prices
it: adapter billing (`estimate_cost`), the catalog that routing strategies rank,
pre-dispatch budget estimates, and `GET /v1/models`, and so the response
`cost_usd`, the spend ledger, budgets, audit records, and `router_cost_usd_total`.
It applies to custom catalogs passed to `NexusRouter` too. Providers publish
dates without a time of day, so nexus applies them at 00:00 UTC. Models without
an entry, and long-prompt tiers, are unchanged.

A request's prices are fixed once, when the router starts routing it: routing,
the budget estimate, every fallback attempt, and billing use the prices in effect
at that instant. A Carbon request routed at 23:59:59 UTC on 2026-11-30 is billed
$2 / $10 per 1M even if the answer arrives after midnight; the next request pays
$4 / $20. The clock is `datetime.now(UTC)`. Embedders and tests can pass
`NexusRouter(..., clock=...)` (a callable returning a timezone-aware `datetime`),
and `estimate_cost(..., at=...)` prices one instant. Custom adapters accept that
`at` keyword and honor the schedule by passing their static rates through
`router.config.list_rates`.

To add an announced change, append a `ScheduledPrice` to `PRICE_SCHEDULE` with
the provider's date and rates (positive, per 1K tokens, with a timezone-aware
`effective_from`), and keep the static catalog and adapter prices at the current
price until then:

```python
ScheduledPrice(
    model="gemini-4-carbon",
    effective_from=datetime(2026, 12, 1, tzinfo=UTC),
    input_cost_per_1k=0.004,
    output_cost_per_1k=0.020,
),
```

Once the date has passed you can move the new price into the static tables and
drop the entry.

## Canary-Cost-Blend Routing
The `canary-cost-blend` strategy is a **cost-first** counterpart to
NEXUS_CANARY_COST_BLEND_PERCENT=10.0
`NEXUS_CANARY_COST_BLEND_PERCENT` is the percentage of traffic (within
[docs/guides/CANARY_COST_BLEND_GUIDE.md](docs/guides/CANARY_COST_BLEND_GUIDE.md).

## Token-Cost-Anomaly-Shed Routing

The `token-cost-anomaly-shed` strategy tracks a rolling mean cost-per-1k-tokens
via shared `CostAnomalyStats` (populated by the engine after successful
completions). It ranks domain-eligible candidates by quality and, when the top
pick's projected cost/1k exceeds `mean * NEXUS_TOKEN_COST_ANOMALY_RATIO`,
sheds to the cheapest healthy alternative below that cost. When no cheaper
healthy option exists it falls back to pure quality ranking. Cold start (empty
stats) routes to the highest-quality eligible model.

```dotenv
NEXUS_TOKEN_COST_ANOMALY_RATIO=2.0
```

`NEXUS_TOKEN_COST_ANOMALY_RATIO` is the positive multiplier above the rolling
mean cost/1k that triggers shedding (default `2.0`).

See
[docs/guides/TOKEN_COST_ANOMALY_SHED_GUIDE.md](docs/guides/TOKEN_COST_ANOMALY_SHED_GUIDE.md).

## Provider spend telemetry

`NEXUS_PROVIDER_SPEND_SOFT_USD` (default `10.0`) activates lower-spend preference once any provider spend metadata meets the soft threshold.

## Carbon-aware preference

`NEXUS_CARBON_AWARE_MAX_INTENSITY` (default `400.0`).

## Provider-Circuit-Probe Routing

The `provider-circuit-probe` strategy follows the highest-quality eligible
provider's circuit state. It keeps that leader while closed, actively selects
the best healthy alternate while the leader is open, and allows only
`NEXUS_PROVIDER_CIRCUIT_PROBE_BUDGET` probe decisions while the leader is
half-open. Once that budget is exhausted, GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic remains on a healthy alternate.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-circuit-probe
NEXUS_PROVIDER_CIRCUIT_PROBE_BUDGET=1
```

See
[docs/guides/PROVIDER_CIRCUIT_PROBE_GUIDE.md](docs/guides/PROVIDER_CIRCUIT_PROBE_GUIDE.md).

## Carbon-Latency-Blend Routing

The `carbon-latency-blend` strategy independently weights inverse-normalized
provider-region carbon intensity and rolling provider p95 latency:
`score = w_carbon * normalized_inverse_carbon + w_latency *
normalized_inverse_latency`. Carbon data resolves from
`carbon_intensity:<provider>:<region>`, then provider-only metadata, then a
built-in provider/region map. Unlike `region-carbon-blend`, these two weights do
not have to be complementary. Defaults are `0.5`/`0.5` for GPT-6 / Claude
Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=carbon-latency-blend
NEXUS_CARBON_LATENCY_CARBON_WEIGHT=0.5
NEXUS_CARBON_LATENCY_LATENCY_WEIGHT=0.5
```

See
[docs/guides/CARBON_LATENCY_BLEND_GUIDE.md](docs/guides/CARBON_LATENCY_BLEND_GUIDE.md).

## Adaptive-Concurrency-Cap Routing

The `adaptive-concurrency-cap` strategy scales each provider's effective
in-flight cap by rolling success rate and inverse p95 latency:
`effective_cap = max(min_cap, int(base_cap * success_rate * min(1, ref_ms /
p95)))`. Providers at or above their adaptive cap are skipped; the healthiest
remaining provider wins primary selection. Defaults target GPT-6 / Claude
Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=adaptive-concurrency-cap
NEXUS_ADAPTIVE_CONCURRENCY_BASE_CAP=8
NEXUS_ADAPTIVE_CONCURRENCY_MIN_CAP=1
NEXUS_ADAPTIVE_CONCURRENCY_LATENCY_MS=2000.0
```

See
[docs/guides/ADAPTIVE_CONCURRENCY_CAP_GUIDE.md](docs/guides/ADAPTIVE_CONCURRENCY_CAP_GUIDE.md).

## Provider-Token-Fair-Share Routing

The `provider-token-fair-share` strategy tracks estimated prompt tokens per
provider in a rolling 60-second window and selects providers with the most
remaining fair-share headroom under
`NEXUS_PROVIDER_TOKEN_FAIR_SHARE_CEILING` (default `100000`). Ties break with
request-id weighted round-robin. When every provider is over quota, traffic
falls back to the least-used provider. Targets GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-token-fair-share
NEXUS_PROVIDER_TOKEN_FAIR_SHARE_CEILING=100000
```

See
[docs/guides/PROVIDER_TOKEN_FAIR_SHARE_GUIDE.md](docs/guides/PROVIDER_TOKEN_FAIR_SHARE_GUIDE.md).

## Region-Failover-Hysteresis Routing

The `region-failover-hysteresis` strategy combines ordered region preference,
session stickiness, and hysteresis before returning to a preferred region
after failover. It reuses `NEXUS_STICKY_REGION_FAILOVER_PREFERENCES` and waits
for `NEXUS_REGION_FAILOVER_HYSTERESIS_SUCCESSES` (default `3`) consecutive
preferred-region successes recorded in shared engine state. Targets GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=region-failover-hysteresis
NEXUS_REGION_FAILOVER_HYSTERESIS_SUCCESSES=3
NEXUS_STICKY_REGION_FAILOVER_PREFERENCES=eu,us,cn,global
```

See
[docs/guides/REGION_FAILOVER_HYSTERESIS_GUIDE.md](docs/guides/REGION_FAILOVER_HYSTERESIS_GUIDE.md).

## Tenant-Budget-Cascade Routing

The `tenant-budget-cascade` strategy tracks successful completion spend in an
in-memory one-hour window per tenant. Requests stay quality-first while their
projected cost fits `NEXUS_TENANT_BUDGET_CASCADE_SOFT` (default `10.0`). Once
soft headroom is exhausted they shed to the cheapest hard-safe provider. If no
eligible request fits `NEXUS_TENANT_BUDGET_CASCADE_HARD` (default `12.5`), the
strategy fails closed with a tenant-specific rationale. This protects GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 tenant budgets.

```dotenv
NEXUS_DEFAULT_STRATEGY=tenant-budget-cascade
NEXUS_TENANT_BUDGET_CASCADE_SOFT=10.0
NEXUS_TENANT_BUDGET_CASCADE_HARD=12.5
```

The hard threshold must be greater than the soft threshold.

See
[docs/guides/TENANT_BUDGET_CASCADE_GUIDE.md](docs/guides/TENANT_BUDGET_CASCADE_GUIDE.md).

## Provider-Error-Budget-Reset Routing

The `provider-error-budget-reset` strategy tracks attempts and errors in an
independent timed window per provider. It temporarily sheds providers whose
error rate exceeds `NEXUS_PROVIDER_ERROR_BUDGET_RESET_FRACTION` (default
`0.15`) and restores them after `NEXUS_PROVIDER_ERROR_BUDGET_RESET_SECONDS`
(default `60`). This explicit timer distinguishes it from
`provider-error-budget-shed`, which reads cumulative shared `SuccessStats`.
The strategy targets GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-error-budget-reset
NEXUS_PROVIDER_ERROR_BUDGET_RESET_FRACTION=0.15
NEXUS_PROVIDER_ERROR_BUDGET_RESET_SECONDS=60.0
```

See
[docs/guides/PROVIDER_ERROR_BUDGET_RESET_GUIDE.md](docs/guides/PROVIDER_ERROR_BUDGET_RESET_GUIDE.md).

## Sticky-Region-Warmup Routing

The `sticky-region-warmup` strategy routes the first
`NEXUS_STICKY_REGION_WARMUP_REQUESTS` requests (default `3`) for each session to
a warmup region, then pins the session to its requested or hash-selected region.
It reuses `NEXUS_STICKY_REGION_FAILOVER_PREFERENCES`; the first preference is the
default warmup region and request metadata may override it with
`metadata.warmup_region`. Durable post-warmup affinity prevents cold-start flaps
across GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 regional pools.

```dotenv
NEXUS_DEFAULT_STRATEGY=sticky-region-warmup
NEXUS_STICKY_REGION_WARMUP_REQUESTS=3
NEXUS_STICKY_REGION_FAILOVER_PREFERENCES=eu,us,cn,global
```

See
[docs/guides/STICKY_REGION_WARMUP_GUIDE.md](docs/guides/STICKY_REGION_WARMUP_GUIDE.md).

## Tenant-Quota-Burst Routing

The `tenant-quota-burst` strategy applies an independent rolling request window
to each tenant. The first `NEXUS_TENANT_QUOTA_BURST_SOFT` requests (default
`60`) stay quality-first. Requests in the burst band are admitted but shed to
the cheapest domain-compatible fallback until
`NEXUS_TENANT_QUOTA_BURST_HARD` (default `75`) is reached. Further requests fail
closed before provider dispatch. `NEXUS_TENANT_QUOTA_BURST_WINDOW_SECONDS`
(default `60`) controls when request slots expire.

```dotenv
NEXUS_DEFAULT_STRATEGY=tenant-quota-burst
NEXUS_TENANT_QUOTA_BURST_SOFT=60
NEXUS_TENANT_QUOTA_BURST_HARD=75
NEXUS_TENANT_QUOTA_BURST_WINDOW_SECONDS=60.0
```

The hard quota must be greater than the soft quota. State is in-memory and
process-local; use a shared rate-limit service when replicas need a global
quota. This strategy supports GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic.

See
[docs/guides/TENANT_QUOTA_BURST_GUIDE.md](docs/guides/TENANT_QUOTA_BURST_GUIDE.md).

## Provider-Tail-Latency-Hedge Routing

The `provider-tail-latency-hedge` strategy normally selects the highest-quality
healthy model. It hedges across providers only when that model's rolling p95
latency exceeds `NEXUS_PROVIDER_TAIL_LATENCY_HEDGE_MS` (default `1500`). The
fastest observed healthy provider alternative then becomes the primary route.
Providers without latency samples cannot attract a hedge based on missing data.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-tail-latency-hedge
NEXUS_PROVIDER_TAIL_LATENCY_HEDGE_MS=1500.0
```

This differs from `multi-region-latency-hedge`, which uses primary-region p50,
and `adaptive-timeout-hedge`, which derives a relative p95 threshold from the
fastest provider. It supports GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic.

See
[docs/guides/PROVIDER_TAIL_LATENCY_HEDGE_GUIDE.md](docs/guides/PROVIDER_TAIL_LATENCY_HEDGE_GUIDE.md).

## Sticky-Session-Migrate Routing

The `sticky-session-migrate` strategy stores a model pin for each `session_id`
and preserves it while the provider is available and its observed success rate
meets `NEXUS_STICKY_SESSION_MIGRATE_SUCCESS_THRESHOLD` (default `0.9`). When the
pinned provider becomes unavailable or falls below the threshold, the session
migrates to the highest-success healthy provider that meets the threshold. The
new pin remains stable after the original provider recovers, avoiding automatic
failback during an active conversation.

```dotenv
NEXUS_DEFAULT_STRATEGY=sticky-session-migrate
NEXUS_STICKY_SESSION_MIGRATE_SUCCESS_THRESHOLD=0.9
```

The threshold must be between `0.0` and `1.0`. Providers without observations
start at a `1.0` success rate. Session pins are process-local and reset when the
router restarts. This strategy supports GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic.

See
[docs/guides/STICKY_SESSION_MIGRATE_GUIDE.md](docs/guides/STICKY_SESSION_MIGRATE_GUIDE.md).

## Provider-Cold-Start-Bias Routing

The `provider-cold-start-bias` strategy tracks recent provider selections in a
bounded process-local window. While a healthy provider has fewer than
`NEXUS_PROVIDER_COLD_START_TARGET` observations (default `5`), the strategy
prefers the least-observed healthy provider and uses quality and cost as
tie-breakers. Once every healthy provider reaches the target, it returns to
quality-first routing until older observations expire.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-cold-start-bias
NEXUS_PROVIDER_COLD_START_LOOKBACK=100
NEXUS_PROVIDER_COLD_START_TARGET=5
```

`NEXUS_PROVIDER_COLD_START_LOOKBACK` must be at least `1` and controls how many
provider selections are retained. `NEXUS_PROVIDER_COLD_START_TARGET` must also
be at least `1`. Provider circuit health is checked before exploration, so a
cold unhealthy provider cannot displace a healthy alternate serving GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/PROVIDER_COLD_START_BIAS_GUIDE.md](docs/guides/PROVIDER_COLD_START_BIAS_GUIDE.md).

## Tenant-Fair-Queue Routing

The `tenant-fair-queue` strategy computes equal fair share from recent request
counts across active tenants. A tenant at or below its share receives the
highest-quality healthy route. A tenant above share uses the cheapest healthy
relief lane until the bounded request window rebalances.

```dotenv
NEXUS_DEFAULT_STRATEGY=tenant-fair-queue
NEXUS_TENANT_FAIR_QUEUE_LOOKBACK=100
```

`NEXUS_TENANT_FAIR_QUEUE_LOOKBACK` is the number of process-local tenant
decisions retained (integer >= 1; default `100`). Tenant identity resolves from
`metadata.tenant_id`, metadata user/sticky keys, `user_id`, then `session_id`.
This is request-count fairness across tenants, unlike provider
`queue-depth-fairness` or `provider-quota-fair-share`, and supports GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/TENANT_FAIR_QUEUE_GUIDE.md](docs/guides/TENANT_FAIR_QUEUE_GUIDE.md).

## Sticky-Region-Drain Routing

The `sticky-region-drain` strategy keeps each session on a healthy regional pin
until operators mark that region for drain. It then walks
`NEXUS_STICKY_REGION_FAILOVER_PREFERENCES`, moves the session to the first
healthy non-draining region, and persists the alternate pin without automatic
failback.

```dotenv
NEXUS_DEFAULT_STRATEGY=sticky-region-drain
NEXUS_STICKY_REGION_DRAIN_REGIONS=["us"]
NEXUS_STICKY_REGION_FAILOVER_PREFERENCES=["us","eu","cn","global"]
```

`NEXUS_STICKY_REGION_DRAIN_REGIONS` is a JSON list and defaults to `[]`.
Requests may add live markers through `metadata.draining_regions`. When no
healthy non-draining alternate exists, deterministic emergency fallback remains
available. This Envoy/service-mesh-style drain is distinct from regional warmup,
provider-driven session migration, and failback hysteresis for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/STICKY_REGION_DRAIN_GUIDE.md](docs/guides/STICKY_REGION_DRAIN_GUIDE.md).

## Provider-Canary-Shadow-Split Routing

The `provider-canary-shadow-split` strategy keeps user-visible primary traffic
on `NEXUS_PROVIDER_CANARY_PRIMARY_PROVIDER` when that provider is healthy. A
deterministic tenant/request cohort may also identify the highest-quality
healthy model on another provider for shadow comparison. If the preferred
provider is unavailable, primary routing falls back to the highest-quality
healthy candidate.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-canary-shadow-split
NEXUS_PROVIDER_CANARY_PRIMARY_PROVIDER=openai
NEXUS_PROVIDER_CANARY_SHADOW_PERCENT=5.0
```

The shadow percentage accepts `0.0` through `100.0`. Tenant identity comes from
request metadata or `user_id`, with `request_id` as the fallback hash key.
Process-local `CanaryShadowSplitStats` tracks primary, shadow-provider, and
provider-pair counts. Nexus returns one primary decision; its rationale and
first fallback expose the shadow candidate to downstream dual-run integrations
for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/PROVIDER_CANARY_SHADOW_SPLIT_GUIDE.md](docs/guides/PROVIDER_CANARY_SHADOW_SPLIT_GUIDE.md).

## Sticky-Model-Pin-Expire Routing

The `sticky-model-pin-expire` strategy gives each `session_id` a process-local
model pin. The router preserves an unexpired pin while its provider remains
healthy. At the TTL deadline, the pin is removed and the next decision
re-evaluates domain eligibility, circuit health, model quality, and estimated
cost before creating a fresh pin.

```dotenv
NEXUS_DEFAULT_STRATEGY=sticky-model-pin-expire
NEXUS_STICKY_MODEL_PIN_TTL_SECONDS=300.0
```

`NEXUS_STICKY_MODEL_PIN_TTL_SECONDS` must be greater than `0.0`.
`StickyModelPinExpireStats` records per-session expiration counts. An unhealthy
pinned provider triggers an early reselection without counting a TTL expiration.
This is model-affinity lifetime management, distinct from
`sticky-region-drain` operational evacuation and `sticky-session-migrate`
success-threshold migration for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic. See
[docs/guides/STICKY_MODEL_PIN_EXPIRE_GUIDE.md](docs/guides/STICKY_MODEL_PIN_EXPIRE_GUIDE.md).

## Tenant-Priority-Lanes Routing

The `tenant-priority-lanes` strategy assigns tenant ids to high, normal, or low
service lanes. During provider-health pressure or when a lane reaches its recent
soft quota, high tenants use the fastest observed healthy provider, normal
tenants remain quality-first, and low tenants use a cost-efficient relief route.

```dotenv
NEXUS_DEFAULT_STRATEGY=tenant-priority-lanes
NEXUS_TENANT_PRIORITY_HIGH_TENANTS=["interactive-premium"]
NEXUS_TENANT_PRIORITY_LOW_TENANTS=["offline-batch"]
NEXUS_TENANT_PRIORITY_LANE_LOOKBACK=100
NEXUS_TENANT_PRIORITY_HIGH_QUOTA=100
NEXUS_TENANT_PRIORITY_NORMAL_QUOTA=60
NEXUS_TENANT_PRIORITY_LOW_QUOTA=30
```

All quotas and the lookback are integers of at least `1`. The tenant lists must
not overlap. Requests may override their configured mapping with
`metadata.priority_lane` set to `high`, `normal`, or `low`; invalid values fall
back to the mapping. The bounded lane counters are process-local, and the lanes
change routing preference rather than preempting in-flight work. This provides
capacity-aware differentiation for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic. See
[docs/guides/TENANT_PRIORITY_LANES_GUIDE.md](docs/guides/TENANT_PRIORITY_LANES_GUIDE.md).

## Request-Class-QoS Routing

The `request-class-qos` strategy reads `metadata.request_class` or
`metadata.qos_class` and applies a class-specific healthy-provider policy:

```dotenv
NEXUS_DEFAULT_STRATEGY=request-class-qos
```

Supported classes are `interactive` (default), `batch`, and `bulk`. Interactive
selects the lowest observed healthy latency with quality tie-breaks, batch keeps
quality-first mid-cost preference, and bulk minimizes estimated request cost.
Unknown values fall back to interactive. When every provider circuit is open the
strategy retains an emergency eligible route for GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/REQUEST_CLASS_QOS_GUIDE.md](docs/guides/REQUEST_CLASS_QOS_GUIDE.md).

## Deadline-Aware-Pick Routing

The `deadline-aware-pick` strategy compares remaining request budget from
`metadata.remaining_ms` or `metadata.deadline_ms` against a configurable
threshold. Below the threshold it selects the fastest observed healthy provider;
at or above the threshold it keeps quality-first routing.

```dotenv
NEXUS_DEFAULT_STRATEGY=deadline-aware-pick
NEXUS_DEADLINE_AWARE_THRESHOLD_MS=500.0
```

`NEXUS_DEADLINE_AWARE_THRESHOLD_MS` must be greater than or equal to `0.0`.
Missing or invalid deadline metadata keeps quality-first selection. When every
provider circuit is open the strategy retains an emergency eligible route for
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/DEADLINE_AWARE_PICK_GUIDE.md](docs/guides/DEADLINE_AWARE_PICK_GUIDE.md).

## Provider-Success-Floor Routing

The `provider-success-floor` strategy filters healthy domain-eligible providers
through rolling success telemetry and keeps only providers whose success rate is
at or above the configured floor. When every candidate is below the floor it
emergency-retains the highest-success provider.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-success-floor
NEXUS_PROVIDER_SUCCESS_FLOOR=0.85
```

`NEXUS_PROVIDER_SUCCESS_FLOOR` must be within `[0.0, 1.0]`. Providers with no
observations are treated as fully healthy. Distinct from cumulative
`provider-error-budget-shed` and timed `provider-error-budget-reset` for
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. See
[docs/guides/PROVIDER_SUCCESS_FLOOR_GUIDE.md](docs/guides/PROVIDER_SUCCESS_FLOOR_GUIDE.md).

## Model-Capability-Gate Routing

The `model-capability-gate` strategy reads `metadata.required_capabilities`
(a comma-separated string or list such as `vision`, `tools`, `long_context`)
and restricts healthy domain-eligible candidates to those whose capability
set — from a per-request `metadata.model_capabilities` override or the
built-in known-model capability map — covers every required capability.

```dotenv
NEXUS_DEFAULT_STRATEGY=model-capability-gate
```

No additional `NEXUS_*` environment variables are required. When no
candidate satisfies every required capability the strategy emergency-retains
the highest-quality healthy candidate so GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1 traffic still routes. Requests that omit
`required_capabilities` skip the gate entirely. Inspired by LiteLLM /
OpenRouter capability-aware model filtering. See
[docs/guides/MODEL_CAPABILITY_GATE_GUIDE.md](docs/guides/MODEL_CAPABILITY_GATE_GUIDE.md).

## Provider-Warmup-Weight Routing

The `provider-warmup-weight` strategy blends each healthy domain-eligible
candidate's quality score with a per-provider warmup score read directly
from the request, biasing selection toward providers that are already warm.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-warmup-weight
NEXUS_PROVIDER_WARMUP_BLEND=0.3
```

`NEXUS_PROVIDER_WARMUP_BLEND` must be within `[0.0, 1.0]` and is the weight
applied to the warmup score in `(1 - blend) * quality + blend * warmup`. The
warmup score is read from `metadata.provider_warmup` — a mapping of provider
name to a score in `[0.0, 1.0]` — and defaults to `0.5` for any provider
missing from the mapping, or when a request omits the mapping entirely.
Inspired by Envoy warm-host preference for GPT-6 / Claude Opus 5.5 /
Gemini 4 / Kimi K3.1. See
[docs/guides/PROVIDER_WARMUP_WEIGHT_GUIDE.md](docs/guides/PROVIDER_WARMUP_WEIGHT_GUIDE.md).

## Tenant-Soft-Isolation Routing

The `tenant-soft-isolation` strategy reads a tenant's reported request rate
directly from the request and demotes tenants above a soft ceiling to
lower-cost capacity instead of frontier models, without rejecting the
request.

```dotenv
NEXUS_DEFAULT_STRATEGY=tenant-soft-isolation
NEXUS_TENANT_SOFT_ISOLATION_RPM=60
```

`NEXUS_TENANT_SOFT_ISOLATION_RPM` must be `>= 1` and bounds the per-tenant
request rate reported via `metadata.tenant_rpm` (or `metadata.tenant_request_rate`
as an alias). Tenants at or below the ceiling — or requests that omit both
keys — stay quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1; tenants whose reported rate exceeds the ceiling route to the
lowest-cost healthy domain-compatible model. A tenant identifier is
resolved from `metadata.tenant_id`, then `metadata.user_id`,
`metadata.sticky_key`, top-level `user_id`, and finally `session_id`, and is
used only for the routing rationale — not for accounting. Fair-use
isolation inspired by multi-tenant LLM gateways (Portkey/Helicone).
See
[docs/guides/TENANT_SOFT_ISOLATION_GUIDE.md](docs/guides/TENANT_SOFT_ISOLATION_GUIDE.md).

## Structured-Output-Prefer Routing

The `structured-output-prefer` strategy biases selection toward JSON /
structured-output capable models when a request declares
`metadata.requires_json` or `metadata.structured_output`.

```dotenv
NEXUS_DEFAULT_STRATEGY=structured-output-prefer
```

No additional `NEXUS_*` environment variables are required. Truthy metadata
values are `true` / `1` / `yes` / `on`, or any other non-empty non-falsy
token. Capability sets come from `metadata.structured_models`,
`metadata.model_capabilities`, or the built-in known-model map
(`json`, `structured`, or `json_mode`); when neither is present for a
model, names containing `gpt-5`, `gpt-6`, `claude`, `gemini`, or `kimi` are treated
as structured-capable. Ranking is `(supports_structured, quality, cost)`.
Requests that omit the structured-output signal stay quality-first for
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1. Inspired by LiteLLM /
OpenRouter / Portkey structured-output routing. See
[docs/guides/STRUCTURED_OUTPUT_PREFER_GUIDE.md](docs/guides/STRUCTURED_OUTPUT_PREFER_GUIDE.md).

## Provider-Exclusion Routing

The `provider-exclusion` strategy filters providers and models listed in
request metadata out of the healthy domain-eligible pool before
quality-first selection.

```dotenv
NEXUS_DEFAULT_STRATEGY=provider-exclusion
```

No additional `NEXUS_*` environment variables are required. Parse
`metadata.excluded_providers` and `metadata.excluded_models` as a
comma-separated string or list (case-insensitive). When every candidate is
excluded the strategy emergency-retains the highest-quality domain-eligible
model so GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic still
routes. Inspired by Portkey / Helicone provider allow/deny lists. See
[docs/guides/PROVIDER_EXCLUSION_GUIDE.md](docs/guides/PROVIDER_EXCLUSION_GUIDE.md).

## Prompt-Injection-Risk-Shed Routing

The `prompt-injection-risk-shed` strategy reads a prompt-injection risk
score from the request and demotes high-risk traffic to lower-cost
capacity instead of frontier models, without rejecting the request.

```dotenv
NEXUS_DEFAULT_STRATEGY=prompt-injection-risk-shed
NEXUS_PROMPT_INJECTION_RISK_THRESHOLD=0.7
```

`NEXUS_PROMPT_INJECTION_RISK_THRESHOLD` must be within `[0.0, 1.0]` and
bounds the risk reported via `metadata.prompt_injection_risk`. Requests
below the threshold — or that omit the key — stay quality-first for
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1; requests at or above
the threshold route to the lowest-cost healthy domain-compatible model.
Missing or non-numeric risk values default to `0.0`; out-of-range values
are clamped. The strategy never rejects — it only demotes. Inspired by
Helicone / Portkey risk-aware gateway shedding. See
[docs/guides/PROMPT_INJECTION_RISK_SHED_GUIDE.md](docs/guides/PROMPT_INJECTION_RISK_SHED_GUIDE.md).

## Thinking-Model-Prefer Routing

The `thinking-model-prefer` strategy biases selection toward
reasoning / thinking models when task complexity is high.

```dotenv
NEXUS_DEFAULT_STRATEGY=thinking-model-prefer
NEXUS_THINKING_COMPLEXITY_THRESHOLD=0.7
```

`NEXUS_THINKING_COMPLEXITY_THRESHOLD` must be within `[0.0, 1.0]`. Complexity
is read from `metadata.complexity_score` when present and numeric (clamped),
otherwise from `signals.complexity_score`. Requests below the threshold stay
quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1; at or
above the threshold, ranking prefers models listed in
`metadata.thinking_models` or whose names contain `o1`, `o3`, `reasoning`,
`thinking`, `sonnet`, or `opus`. Inspired by LiteLLM reasoning-model routing.
See
[docs/guides/THINKING_MODEL_PREFER_GUIDE.md](docs/guides/THINKING_MODEL_PREFER_GUIDE.md).



## Tool-Calling-Prefer Routing

The `tool-calling-prefer` strategy biases selection toward tool /
function-calling capable models when a request declares
`metadata.requires_tools` or supplies a non-empty `metadata.tools` list.

```dotenv
NEXUS_DEFAULT_STRATEGY=tool-calling-prefer
```

No additional `NEXUS_*` environment variables are required. Truthy
`requires_tools` values are `true` / `1` / `yes` / `on`, or any other
non-empty non-falsy token; a non-empty `tools` list also triggers
preference. Tool support is resolved from `metadata.tool_capable_models`,
then `metadata.model_capabilities` / the built-in known-model map
(`tools` capability); when neither is present for a model, names
containing `gpt-5`, `gpt-6`, `claude`, `gemini`, or `kimi` are treated as
tool-capable. Ranking is `(supports_tools, quality, cost)`. Requests that
omit the tool-calling signal stay quality-first for GPT-6 /
Claude Opus 5.5 / Gemini 4 / Kimi K3.1. Inspired by OpenRouter tool-use
routing. See
[docs/guides/TOOL_CALLING_PREFER_GUIDE.md](docs/guides/TOOL_CALLING_PREFER_GUIDE.md).


## Multimodal-Input-Prefer Routing

The `multimodal-input-prefer` strategy biases selection toward vision /
multimodal-capable models when a request declares `metadata.has_images`
or `metadata.has_audio`.

```dotenv
NEXUS_DEFAULT_STRATEGY=multimodal-input-prefer
```

No additional `NEXUS_*` environment variables are required. Truthy
metadata values are `true` / `1` / `yes` / `on`, or any other non-empty
non-falsy token. Capability sets come from `metadata.multimodal_models`,
then `metadata.model_capabilities` / the built-in known-model map
(`vision`, `audio`, or `multimodal`); when neither is present for a
model, names containing `gpt-5`, `gpt-6`, `claude`, `gemini`, `kimi-k3`, or `vision` are
treated as multimodal-capable. Ranking is
`(supports_multimodal, quality, cost)`. Requests that omit the multimodal
signal stay quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1. Inspired by OpenRouter multimodal routing. See
[docs/guides/MULTIMODAL_INPUT_PREFER_GUIDE.md](docs/guides/MULTIMODAL_INPUT_PREFER_GUIDE.md).

The `streaming-prefer` strategy biases selection toward streaming-capable
models when a request declares `metadata.stream` or
`metadata.requires_streaming`.

The `long-context-prefer` strategy biases selection toward models whose
context window meets a requested threshold when a request declares
`metadata.min_context_tokens` or `metadata.long_context`.

The `audio-input-prefer` strategy biases selection toward audio-capable models when a request declares `metadata.requires_audio`, `metadata.audio_input`, or `metadata.audio`.
The `web-search-prefer` strategy biases selection toward web-search-capable models when a request declares `metadata.requires_web_search`, `metadata.web_search`, or `metadata.online`.
The `computer-use-prefer` strategy biases selection toward computer-use-capable models when a request declares `metadata.requires_computer_use`, `metadata.computer_use`, or `metadata.cua`.
The `realtime-api-prefer` strategy biases selection toward realtime-api-capable models when a request declares `metadata.requires_realtime`, `metadata.realtime_api`, or `metadata.websocket_streaming`.
The `mcp-prefer` strategy biases selection toward MCP-capable models when a request declares `metadata.requires_mcp`, `metadata.mcp_servers`, or `metadata.model_context_protocol`. Optional allowlist: `metadata.mcp_models`.
The `logprobs-prefer` strategy biases selection toward logprobs-capable models when a request declares `metadata.requires_logprobs`, `metadata.logprobs`, or `metadata.top_logprobs`. Optional allowlist: `metadata.logprobs_models`.

The `background-mode-prefer` strategy biases selection toward background_mode-capable models when a request declares `metadata.requires_background_mode`, `metadata.background_mode`, or `metadata.background_agent`. Optional allowlist: `metadata.background_mode_models`.

The `parallel-tool-prefer` strategy biases selection toward parallel_tool_calls-capable models when a request declares `metadata.requires_parallel_tool_calls`, `metadata.parallel_tool_calls`, or `metadata.parallel_tools`. Optional allowlist: `metadata.parallel_tool_models`.

The `deep-research-prefer` strategy biases selection toward deep_research-capable models when a request declares `metadata.requires_deep_research`, `metadata.deep_research`, or `metadata.o_deep_research`. Optional allowlist: `metadata.deep_research_models`.
The `agents-api-prefer` strategy biases selection toward agents_api-capable models when a request declares `metadata.requires_agents_api`, `metadata.agents_api`, or `metadata.openai_agents`. Optional allowlist: `metadata.agents_api_models`.
The `webhook-prefer` strategy biases selection toward webhook-capable models when a request declares `metadata.requires_webhook`, `metadata.webhook_callbacks`, or `metadata.async_webhook`. Optional allowlist: `metadata.webhook_models`.
The `memory-tool-prefer` strategy biases selection toward memory_tool-capable models when a request declares `metadata.requires_memory_tool`, `metadata.memory_tool`, or `metadata.agent_memory`. Optional allowlist: `metadata.memory_tool_models`.

## Response Cache

Exact-match response caching short-circuits identical chat completions before
provider dispatch (LiteLLM/Portkey-style).

```dotenv
NEXUS_RESPONSE_CACHE_ENABLED=true
NEXUS_RESPONSE_CACHE_TTL_SECONDS=300.0
```

`NEXUS_RESPONSE_CACHE_ENABLED` turns the API-layer cache on or off.
`NEXUS_RESPONSE_CACHE_TTL_SECONDS` is the entry lifetime in seconds (default
`300`). Cache keys include model, messages, temperature, `max_tokens`, the
effective routing strategy (`X-Router-Strategy` or `NEXUS_DEFAULT_STRATEGY`), and
a caller namespace made of the API key fingerprint, `X-Tenant-Id`, and `user`, so
a cached answer (and its `request_id`) is only replayed to the caller allowed to
rate it with `POST /v1/feedback`. See
[docs/guides/RESPONSE_CACHE_GUIDE.md](docs/guides/RESPONSE_CACHE_GUIDE.md).

## Semantic Fuzzy Cache

Near-duplicate response caching via character-trigram Jaccard similarity (no
embeddings). Distinct from exact `ResponseCache` and from the `semantic-cache`
routing strategy.

```dotenv
NEXUS_SEMANTIC_FUZZY_CACHE_ENABLED=true
NEXUS_SEMANTIC_FUZZY_CACHE_TTL_SECONDS=300.0
NEXUS_SEMANTIC_FUZZY_CACHE_THRESHOLD=0.92
NEXUS_SEMANTIC_FUZZY_CACHE_MAX_ENTRIES=256
```

Entries are namespaced by tenant + model and expire after the TTL. See
[docs/guides/SEMANTIC_FUZZY_CACHE_GUIDE.md](docs/guides/SEMANTIC_FUZZY_CACHE_GUIDE.md).

## Named model groups

```dotenv
NEXUS_MODEL_GROUPS={"support":["gpt-6.3-astra","kimi-k3.1-pro"],"review":["gpt-6.3-astra"]}
```

Default `{}`. Restart the gateway, then send `"model":"group:support"` on
Chat, Responses or Messages. Each name maps to one to four distinct current
catalog IDs. The group uses `failover-priority` instead of the server default;
other explicit strategies are rejected. `group:` is reserved, including in
`NEXUS_MESSAGES_MODEL_MAP`. See the [model groups guide](docs/guides/MODEL_GROUPS_GUIDE.md)
for key restrictions, replay behavior and a mock-only walkthrough.
Before restarting, run `python -m api.group_preflight` from the gateway's
working directory. The [offline preflight guide](docs/guides/GROUP_PREFLIGHT_GUIDE.md)
shows how to check a virtual-key model list and interpret missing providers.

## Embeddings

```dotenv
NEXUS_EMBEDDING_MAX_ATTEMPTS=2
NEXUS_EMBEDDING_RETRY_BACKOFF_SECONDS=0.5
```

`POST /v1/embeddings` calls the model the client names. A timeout, connection
error, 408, 409, 429, or 5xx is retried on the same model, up to
`NEXUS_EMBEDDING_MAX_ATTEMPTS` calls in total (1 to 5). The wait before the first
retry is `NEXUS_EMBEDDING_RETRY_BACKOFF_SECONDS` (0 to 30) and doubles each time;
`REQUEST_TIMEOUT_SECONDS` limits each call. There is no setting for a backup model,
because vectors of different models cannot be compared. To limit a virtual key,
put embedding model ids in its `models` list. Models, limits, and prices are in the
[embeddings guide](docs/guides/EMBEDDINGS_API_GUIDE.md).

## Anthropic Messages Tool Use and Model Map

`POST /v1/messages` routes Anthropic client tool use (`tools`, `tool_choice`,
`tool_use` / `tool_result` blocks), so Claude Code and other Anthropic-format
agent loops can use nexus as their `ANTHROPIC_BASE_URL`. Tool use needs no
setting. `NEXUS_MESSAGES_MODEL_MAP` optionally maps the `model` ids clients send
on `/v1/messages` and `/v1/messages/count_tokens` (for example the Claude ids
Claude Code sends for its main and background requests) to catalog models of
any provider:

```dotenv
NEXUS_MESSAGES_MODEL_MAP={"claude-opus-5-5": "gpt-6.2-sol", "claude-haiku-5-5": "gemini-3.8-flash"}
```

A mapped request is handled exactly as if the client had named the target: the
virtual-key allowlist checks the target, the routing strategy sees it as the
requested model (`rule-based` honors catalog ids unless a stronger rule claims
the prompt), and `message.model` reports the model that served the request. The
value is a JSON object of at most 64 non-empty ids; a target that is itself
mapped is refused at startup, and a target outside the model catalog makes
mapped requests fail with a 500 `api_error` naming the setting instead of
routing elsewhere. Default: `{}` (no mapping). See
[docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md).

## SSE Streaming

Set `"stream": true` on `POST /v1/chat/completions` to receive OpenAI-compatible
Server-Sent Events (`text/event-stream`). No extra environment variables are
required; streaming uses the same routing strategy and provider credentials as
non-streaming completions. See
[docs/guides/SSE_STREAMING_GUIDE.md](docs/guides/SSE_STREAMING_GUIDE.md).



## Virtual Keys

`NEXUS_AUTH_MODE` selects how model endpoints admit callers. `open` (the
default) keeps the historical behaviour: any `Authorization` value is reduced
to a fingerprint and served. `virtual_keys` admits only the master key and the
keys it issued through `/v1/keys`, enforcing each key's budget window, model
allowlist, RPM limit, expiry, tenant binding, and blocked/revoked state on
every model endpoint.

```dotenv
NEXUS_AUTH_MODE=virtual_keys
NEXUS_MASTER_KEY=<openssl rand -hex 32>
NEXUS_VIRTUAL_KEYS_PATH=migrations/virtual-keys.sqlite3
NEXUS_KEY_HASH_PEPPER=<openssl rand -hex 32>
```

`NEXUS_MASTER_KEY` (at least 16 characters) is the admin credential for
`/v1/keys*`; it is required in `virtual_keys` mode (the app refuses to start
without it) and optional in `open` mode, where setting it enables the admin API
so keys can be issued before enforcement is turned on. It is compared in
constant time and never logged. `NEXUS_VIRTUAL_KEYS_PATH` is the SQLite key
store (hashes, display prefixes, and limits; never secrets); every worker must
share it and `NEXUS_SPEND_LEDGER_PATH`, whose `api_key_id` column holds each
key's spend. `NEXUS_KEY_HASH_PEPPER` (at least 16 characters) keys the
HMAC-SHA-256 of every issued key; without it nexus uses a public constant and
logs `virtual_keys_unpeppered` at startup, and changing it invalidates every
issued key. Budget windows (`budget_duration`) are fixed UTC windows: `Nm` /
`Nh` / `Nd` aligned to the Unix epoch, `Nw` starting on Mondays, `Nmo` on the
first of a month. See
[docs/guides/VIRTUAL_KEYS_GUIDE.md](docs/guides/VIRTUAL_KEYS_GUIDE.md).

## Budget Alerts

Budget alerts turn each virtual key's `alert_thresholds` (percentages of its
`max_budget_usd`), its alert-only `soft_budget_usd`, and the first request its
hard budget refuses in a window (402) into `budget.threshold_crossed`,
`budget.soft_limit_crossed`, and `budget.exhausted` events. Each is recorded
once per key, budget window, and level in the virtual-key database
(`NEXUS_VIRTUAL_KEYS_PATH`), appended to the audit log, counted in Prometheus,
and delivered from an outbox to every webhook URL as a Standard Webhooks
signed `POST` (`webhook-id`, `webhook-timestamp`, `webhook-signature:
v1,<base64 HMAC-SHA256>`), retried with exponential backoff. They are **off by
default**: nothing is evaluated, recorded, or sent until
`NEXUS_BUDGET_ALERTS_ENABLED=true`.

```dotenv
NEXUS_BUDGET_ALERTS_ENABLED=true
NEXUS_BUDGET_ALERT_WEBHOOK_URLS=["https://alerts.example.com/nexus/budget"]
NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_<base64 of 32 random bytes>
NEXUS_BUDGET_ALERT_DEFAULT_THRESHOLDS=[50,80,95]
NEXUS_BUDGET_ALERT_TIMEOUT_SECONDS=5
NEXUS_BUDGET_ALERT_MAX_ATTEMPTS=8
NEXUS_BUDGET_ALERT_RETRY_BASE_SECONDS=5
NEXUS_BUDGET_ALERT_RETRY_MAX_SECONDS=3600
NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=false
NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=false
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `NEXUS_BUDGET_ALERTS_ENABLED` | `false` | Evaluate and record budget alerts for virtual keys (`NEXUS_AUTH_MODE=virtual_keys`), and deliver them when URLs are set. |
| `NEXUS_BUDGET_ALERT_WEBHOOK_URLS` | `[]` | JSON list of up to 5 unique destination URLs; empty records alerts (history, audit log, metrics) without sending them. |
| `NEXUS_BUDGET_ALERT_WEBHOOK_SECRET` | unset | Standard Webhooks signing secret: `whsec_` plus the base64 of 24-64 random bytes. Required when a URL is set; never logged or returned. |
| `NEXUS_BUDGET_ALERT_DEFAULT_THRESHOLDS` | `[50,80,95]` | Thresholds (up to 10 unique whole percentages from 1 to 100) of keys without their own `alert_thresholds`. |
| `NEXUS_BUDGET_ALERT_TIMEOUT_SECONDS` | `5` | Per-attempt timeout: the DNS lookup gets at most this, connecting and the answer together at most twice this; above 0 and at most 60. |
| `NEXUS_BUDGET_ALERT_MAX_ATTEMPTS` | `8` | Attempts per destination before the delivery is `failed` (1-20). |
| `NEXUS_BUDGET_ALERT_RETRY_BASE_SECONDS` | `5` | Wait after the first failed attempt; it doubles after every further failure. |
| `NEXUS_BUDGET_ALERT_RETRY_MAX_SECONDS` | `3600` | Longest wait between attempts; must be at least the base. |
| `NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP` | `false` | Development only: accept `http://` URLs. |
| `NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS` | `false` | Development only: accept loopback, private, link-local (cloud metadata), and other non-public targets. |

URLs must be `https`, must not contain credentials, and must not point at a
non-public address; hosts are re-resolved before every attempt and refused if
any address is non-public, each attempt connects to the checked address
(keeping the `Host` header and TLS SNI), environment proxies are not used, and
redirects are never followed (see
[SAFETY.md](SAFETY.md#budget-alert-webhooks)). nexus refuses to start with a
URL but no secret, a malformed secret, a refused or repeated URL, invalid
default thresholds, or a retry maximum below the base; the messages never
contain the secret. Per key, `soft_budget_usd` must stay below
`max_budget_usd` and `alert_thresholds: []` turns threshold alerts off. See
[docs/guides/BUDGET_ALERTS_GUIDE.md](docs/guides/BUDGET_ALERTS_GUIDE.md).


## Prompt injection gateway

Optional pre-route gateway thresholds for allow/redact/block. See `docs/guides/PROMPT_INJECTION_GATEWAY_GUIDE.md`.

## Gateway Guards

Composed idempotency + hard tenant rate limiting on chat-completion ingress.
Optional headers (`Idempotency-Key`, `X-Tenant-Id`) keep the API backward
compatible when omitted.

```dotenv
NEXUS_IDEMPOTENCY_PATH=migrations/idempotency.sqlite3
NEXUS_IDEMPOTENCY_TTL_SECONDS=86400
NEXUS_IDEMPOTENCY_LEASE_SECONDS=300
NEXUS_TENANT_RATE_LIMIT_CAPACITY=60
NEXUS_TENANT_RATE_LIMIT_REFILL_PER_SECOND=1.0
```

`NEXUS_IDEMPOTENCY_PATH` is the SQLite path for durable idempotency keys.
`NEXUS_IDEMPOTENCY_TTL_SECONDS` is the response replay TTL (default `86400`).
`NEXUS_IDEMPOTENCY_LEASE_SECONDS` is how long an in-flight non-streaming request
holds its `Idempotency-Key` (default `300`). Keys are scoped per endpoint and per
caller (API key fingerprint, `X-Tenant-Id`, and end-user id). A concurrent
request with the same key and scope gets HTTP 409 instead of a second provider
call. After the original completes, retries replay its response; if it fails,
the key is released. A reservation left by a crashed process expires after the
lease.
Keep the lease longer than your slowest request (fallback attempts times
`REQUEST_TIMEOUT_SECONDS`), or a long-running original can lose its key.
`/v1/embeddings` extends the lease by itself when its retries can take longer, and
refuses an `Idempotency-Key` on a request that returns more than 100,000 numbers.
`NEXUS_TENANT_RATE_LIMIT_CAPACITY` is the per-tenant token-bucket size.
`NEXUS_TENANT_RATE_LIMIT_REFILL_PER_SECOND` is the per-tenant refill rate.
See [docs/guides/GATEWAY_GUARDS_GUIDE.md](docs/guides/GATEWAY_GUARDS_GUIDE.md).

## Request Feedback

`POST /v1/feedback` attaches a boolean or `[0, 1]` value to a completed request by
its `request_id`, and `GET /v1/feedback/summary` aggregates the caller's feedback
per model, strategy, domain, or provider with 95% Wilson (boolean) or
normal-approximation (numeric) intervals. Requests and feedback are scoped to the
API key fingerprint plus `X-Tenant-Id` that made the request.

```dotenv
NEXUS_FEEDBACK_PATH=migrations/feedback.sqlite3
NEXUS_FEEDBACK_METRIC=quality
NEXUS_FEEDBACK_MIN_SAMPLES=20
NEXUS_FEEDBACK_WINDOW_SECONDS=2592000
NEXUS_PROMPTS_PATH=migrations/prompts.sqlite3
```

`NEXUS_PROMPTS_PATH` is the SQLite file backing the Versioned Prompt Registry
(`/v1/prompts` and `prompt_id` on `POST /v1/chat/completions`), storing prompts,
immutable versions, SHA-256 digests, and environment labels in WAL mode (see
[Prompt registry guide](docs/guides/PROMPT_REGISTRY_GUIDE.md)).

`NEXUS_FEEDBACK_PATH` is the SQLite file holding the request index (one row per
completed request: id, key fingerprint, tenant, model, provider, strategy,
domain) and the feedback rows; it runs in WAL mode, so keep it on a local disk.
`NEXUS_FEEDBACK_METRIC` is the metric `feedback-aware` optimizes (default
`quality`, pattern `^[a-z0-9_.-]{1,64}$`). `NEXUS_FEEDBACK_MIN_SAMPLES` is how
many values a request's candidates need before feedback changes routing (default
`20`, at least `1`). `NEXUS_FEEDBACK_WINDOW_SECONDS` is how long a request accepts
feedback and how far back routing looks (default 30 days; routing applies it in
whole hours). See
[docs/guides/FEEDBACK_LOOP_GUIDE.md](docs/guides/FEEDBACK_LOOP_GUIDE.md).

## Feedback-Aware Routing

The `feedback-aware` strategy learns from `POST /v1/feedback`. Its candidates are
exactly the models `rule-based` would try for the request (its pick plus its
fallback chain), keeping only fallbacks that serve the request's domain and
latency class, and dropping providers with an open circuit and models the engine
would refuse before dispatch (no known price, or over the caller's budget).
Requests it cannot serve fail like any other strategy's: 402 `budget_exceeded`
when the budget refuses every candidate, 500 `model_price_unknown` when none has
a price. Each candidate gets a draw from
`Beta(1 + positives, 1 + negatives)` of the caller's `NEXUS_FEEDBACK_METRIC`
feedback for the request's domain; the highest draw wins. The random generator
is seeded from the request id, so a decision can be replayed. Numeric values `v`
count as `v` positives and `1 - v` negatives.

Below `NEXUS_FEEDBACK_MIN_SAMPLES` values across the candidates, the decision is
`rule-based`'s and the rationale starts with `cold start: <n>/<min> ...`. Otherwise
the rationale reports the draw, posterior mean, and `n` of the chosen model and
the best alternative. The fallback chain is the other candidates by posterior
mean, then the rest of `rule-based`'s attempts.

```dotenv
NEXUS_DEFAULT_STRATEGY=feedback-aware
NEXUS_FEEDBACK_METRIC=quality
NEXUS_FEEDBACK_MIN_SAMPLES=20
```

Or per request with `X-Router-Strategy: feedback-aware`. See
[docs/guides/FEEDBACK_LOOP_GUIDE.md](docs/guides/FEEDBACK_LOOP_GUIDE.md).
