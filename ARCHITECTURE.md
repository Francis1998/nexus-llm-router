# Architecture

Nexus is an opinionated AI infrastructure component built around `Observe -> Decide -> Act`.

## Request Lifecycle

```text
RECEIVED
  -> CLASSIFIED
  -> ROUTED
  -> DISPATCHED
  -> RESPONDED
```

Fallback path:

```text
DISPATCHED -> FALLBACK -> DISPATCHED -> RESPONDED
```

Failure path:

```text
RECEIVED | CLASSIFIED | ROUTED | DISPATCHED | FALLBACK -> FAILED
```

These are validated **in-memory** transitions for a routed completion
([`RoutingStateMachine`](src/router/state.py)), not an event stream persisted
for every HTTP request. An idempotency replay can return before routing.
See the [support desk receipt](docs/guides/SUPPORT_DESK_DEMO.md) for a replay,
two `RESPONDED` rows and a pre-dispatch refusal in one run.

## Observe

`src/router/analyzer.py` extracts:

- Complexity score from `LogisticComplexityClassifier`
- Domain tag from deterministic domain features
- Latency requirement from prompt size and complexity
- Token budget and estimated prompt tokens

## Decide

`src/router/strategies.py` contains pluggable strategies:

- `RuleBasedStrategy`
- `ClassifierStrategy`
- `CostOptimalStrategy`
- `LatencyAwareStrategy`
- `ABRoutingStrategy`
- `FeedbackAwareStrategy` (reorders `RuleBasedStrategy`'s candidates by request feedback; see [Feedback Loop](#feedback-loop))

Strategies return `RoutingDecision`, which includes selected model, provider, strategy, rationale, and fallback chain.

For [named model groups](docs/guides/MODEL_GROUPS_GUIDE.md), admission resolves
`group:<name>` against the key's allowlist before replay. The engine repeats
that intersection for direct callers and builds a request-local
`FailoverPriorityStrategy` over only those members. The shared catalog and
global priority list are unchanged. The group is in the rationale; the audit
and spend records identify the concrete model that answered.

Before the strategy decides, the engine logs `ModelDeprecationGuard`'s verdict
(`deprecated_model_requested`) when the request names a deprecated model; the
log never changes the decision. A model that left the default catalog
(`router.model_ids.CATALOG_SUCCESSORS`: `gemini-4-argon` → `gemini-4-carbon`)
still works: `RuleBasedStrategy` honors a request for it with its successor, and
settings that name it (A/B arms, canaries, `NEXUS_FAILOVER_PRIORITY`) resolve to
the successor when the router starts.

For a request that uses tools (it offers `tools` or replays tool calls and
results), the engine then keeps only the attempts whose capability data lists
`tools`, in the strategy's order, and fails with `ToolCallingUnsupportedError`
(HTTP 400 `tool_calling_unsupported`) before dispatch when none qualifies; see
[Tool Calling](#tool-calling). A request with a JSON `response_format` is filtered the
same way by `BaseProviderAdapter.supports_response_format()`; see
[Structured Outputs](#structured-outputs). A request with images keeps the attempts with
the `vision` capability whose adapter takes the image types; see
[Image Input](#image-input).

## Act

`src/router/engine.py` dispatches through `BaseProviderAdapter`:

- `complete()`
- `stream()`
- `estimate_cost()`
- `has_price()`
- `health_check()`

Concrete adapters live in `src/adapters/`. A completion's `cost_usd` comes from
the adapter's price table; for a catalog model the table lacks (`has_price()` is
`False`) the engine bills the catalog price instead, and a model priced nowhere
is never dispatched. Announced price changes (`PRICE_SCHEDULE` in
`src/router/config.py`) apply to both from their UTC `effective_from`;
`estimate_cost(..., at=...)` prices an instant, and the engine fixes each
request's prices once, when it routes the request.

### Response normalization contract

Each adapter normalizes a provider-specific payload into a `ProviderResponse`
(`content`, `model`, `input_tokens`, `output_tokens`, `cost_usd`, `finish_reason`,
`tool_calls`). Because
provider content is a *list* (OpenAI `choices`, Gemini `content.parts`,
Anthropic `content` blocks), an adapter must reconstruct the full text rather
than reading only the first element: it concatenates every text segment in
order and skips non-text parts (for example Gemini `functionCall` parts, or
Anthropic `thinking`/`tool_use` blocks that can precede the answer). Reading a
single element silently truncates multi-part completions and returns an empty
string whenever the leading element is not itself a text segment. Function-call
parts are not text: they become `ProviderResponse.tool_calls` in the OpenAI
shape (see [Tool Calling](#tool-calling)).

The same rule applies to a single message's `content`: OpenAI-compatible
gateways may return `message.content` as a structured list of
`{"type": "text", "text": ...}` parts rather than a string. The shared
`adapters.http_utils.message_text` helper accepts either shape and joins the
text parts, so the OpenAI and Moonshot adapters never drop a valid completion.

Adapters also normalize the provider stop reason into
`ProviderResponse.finish_reason` with `adapters.http_utils.finish_reason`.
`length` means the output-token cap was hit (OpenAI/Kimi `length`, Anthropic
`max_tokens`, Gemini `MAX_TOKENS`); `tool_calls` means the model stopped to call
tools (`adapters.tool_calls.tool_finish_reason`; `length` wins when a call was
cut off at the cap); every other reason is `stop`. `stream()`
yields text chunks and then ends with the final `ProviderResponse`, so the
engine records provider-reported usage, cost, and stop reason for streams too.
A custom adapter whose stream yields text only falls back to estimates.

## API Surface

`src/api/main.py` exposes `/v1/chat/completions`, the OpenAI Responses API
(`/v1/responses`, translated by `src/api/responses.py`), and the Anthropic
Messages API (`/v1/messages` and `/v1/messages/count_tokens`, translated by
`src/api/anthropic_messages.py`) over the same router. All three share one
ingress path: the `Authorization` header (or, on the Anthropic paths, an
equivalent `x-api-key`) is reduced to a non-reversible key fingerprint,
`X-Tenant-Id` hard limits and per-endpoint `Idempotency-Key` replay run before
routing, and non-streaming requests use the exact-match response cache. Router
failures map to 429 (rate limit), 402 (the budget guardrail refused every
candidate), 500 (no candidate model has a price), and 503 (an affordable,
priced candidate failed at its provider); a provider's 400 / 413 / 422 rejection of the
request itself is returned with its status, without fallback or a
circuit-breaker failure. Errors are rendered as OpenAI envelopes on
`/v1/responses` and Anthropic envelopes on `/v1/messages*`. Responses and
Messages streams pull the first non-empty chunk before emitting their SSE
events so failures before any output stay real HTTP errors;
`NexusRouter.complete_stream`'s `on_complete` callback supplies the final usage
for `response.completed` and `message_delta`. The Messages translation routes
text and client tool use (thinking, server tools, and non-text blocks are
rejected with a 400; see [Tool Calling](#tool-calling)) and enforces
`stop_sequences` at the gateway because adapters cannot pass them upstream;
`count_tokens` returns the analyzer's prompt estimate, tool definitions
included, without calling a provider.
`complete_stream` falls back to the next candidate only while no text has been
streamed; after that a provider failure ends the stream instead of splicing a
second answer onto the partial one. `GET /v1/models` and `GET /v1/models/{id}`
(`src/api/models.py`) list the routable catalog in the OpenAI format, with a
`nexus` block for pricing, token limits, capabilities, and live provider health
(adapter credentials and circuit-breaker state). `POST /v1/feedback` and
`GET /v1/feedback/summary` (`src/api/feedback.py`) rate completed requests and
aggregate the ratings; see [Feedback Loop](#feedback-loop). The response cache
is namespaced by API key fingerprint, `X-Tenant-Id`, and end user, so a cached
answer and its `request_id` are only replayed to the caller allowed to rate it.
`/v1/chat/completions` also carries OpenAI tool calling (`tools`, `tool_choice`,
`parallel_tool_calls`, assistant `tool_calls`, `role: "tool"` results):
`src/api/tool_calling.py` validates it before routing and renders streamed tool
calls; see [Tool Calling](#tool-calling).

## Request Admission

Before routing, `_admit_caller` in `src/api/main.py` turns the request's
credential into the caller identity every later stage keys on (`api_key_id`):

```text
Authorization / x-api-key
  -> NEXUS_AUTH_MODE=open:         fingerprint (key_<16 hex>), no limits
  -> NEXUS_AUTH_MODE=virtual_keys: KeyGate.admit (src/api/keys.py)
       1. credential: master key (constant-time) or VirtualKeyStore.authenticate
          (HMAC-SHA-256 lookup)                                        -> 401
       2. tenant binding vs X-Tenant-Id                                 -> 403
       3. explicit catalog model vs the key's allowlist                 -> 403
       4. metered endpoints: retry a failed ledger write of the key      -> 503
          then window spend from the router's spend ledger              -> 402
       5. metered endpoints: per-key RPM token bucket                   -> 429
       -> api_key_id = vk_..., KeyLimits(allowed_models, remaining_budget_usd)
  -> X-Tenant-Id hard rate limit -> Idempotency-Key -> response cache
  -> NexusRouter: decision and fallback chain restricted to allowed_models;
     candidates whose estimate exceeds remaining_budget_usd are skipped (402)
  -> provider -> spend ledger row (api_key_id, real cost) + audit record
```

`KeyLimits` (`src/router/schemas.py`) is the only thing the router learns about
virtual keys: `NexusRouter._restrict_to_key_models` filters the strategy's
decision and `_assert_key_budget` joins the per-candidate budget checks, so
every strategy and every fallback respects a key's policy without knowing
about keys. Spend is never cached per process: each admission reads the key's
settled spend in its UTC window from the shared ledger, so all workers enforce
the same budget. `/v1/keys*` (`KeyAdmin`) is master-key only; the store keeps
hashes and limits in `NEXUS_VIRTUAL_KEYS_PATH`. See
[docs/guides/VIRTUAL_KEYS_GUIDE.md](docs/guides/VIRTUAL_KEYS_GUIDE.md).

### Budget alerts

With `NEXUS_BUDGET_ALERTS_ENABLED=true`, `api.main` builds a
`BudgetAlertService` (`src/safety/budget_alerts.py`) and hands it to the
router as its `KeySpendListener` and to `KeyGate`:

```text
NexusRouter._respond -> spend ledger row -> key_spend_settled(key id, request id, row time)
NexusRouter (402: no candidate fits the key budget) -> key_budget_refused(..., refused at)
KeyGate (402: window spend reached the budget) -> key_budget_reached(key, spend, at)
  -> read the key (budget in force) and queue an evaluation stamped with that moment
evaluator thread: window at that moment -> spend from the window start through it
  (skipped when every possible alert of the window is recorded)
  + every minute: reconcile keys with recent ledger spend (recovers lost evaluations)
  -> crossed_levels vs alert_thresholds / soft_budget_usd
  -> BudgetAlertStore.record: INSERT ... ON CONFLICT(dedupe_key) DO NOTHING
     + one outbox row per webhook URL, in one BEGIN IMMEDIATE transaction
  -> audit line (record_type=budget_alert), budget_alerts_total, log
  -> WebhookDispatcher.notify()
dispatcher thread: claim_due (own URLs, one lease + token) -> bounded DNS + SSRF check
  -> signed POST to a checked IP (next one on connect failure; IDNA Host / SNI kept;
     no proxies, no redirects; abandoned at the attempt deadline)
  -> record_attempt (lease holder only): delivered | pending (backoff) | failed
```

The dedupe key (key id, window start and end, event type, level (the
exhausted reason for `budget.exhausted`), and the revision of the budget the
level is measured against: `virtual_keys.budget_revision` /
`soft_budget_revision`, bumped on every change) makes each alert exist once
across workers and restarts; the tables (`budget_alert_events`, `budget_alert_deliveries`) live in
the virtual-key database. Listener and evaluation errors are logged and never
change a request's outcome. `GET /v1/keys/{key_id}/alerts` and
`POST /v1/alerts/test` (`src/api/alerts.py`) are master-key only. See
[docs/guides/BUDGET_ALERTS_GUIDE.md](docs/guides/BUDGET_ALERTS_GUIDE.md).

## Guardrails

With `NEXUS_GUARDRAILS_FILE` set, the operator's rules run at two points:

```text
_admit_caller (key, budget, rate limits)
  -> RequestGuard.check_input: every text for the provider       -> 400 guardrail_blocked
  -> Idempotency-Key lookup -> response cache -> router -> provider -> spend settled
  -> answer stored (Idempotency-Key, cache)
  -> RequestGuard.check_output: the body the client would get    -> 400 guardrail_blocked
```

`src/safety/guardrails.py` loads and evaluates the rules; `src/api/guardrails.py`
collects texts and records hits. Replayed and cached answers pass the same output
check. When an output rule can block, a streamed answer is read to its end first, so
nothing is sent before the check. See the
[guardrails guide](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md).

## Audit Log

The JSONL is a completion ledger, not a transcript of every transition. A
cache hit, idempotency replay, or refused request doesn't append a row, except that
each guardrail hit appends one (`record_type: "guardrail"`).
Correlate a completed HTTP response's `router.request_id` (Chat Completions)
with `request_id` here; look in structured gateway logs for
`provider_attempt_skipped` when a budget check refused a candidate.

`AuditLog` persists newline-delimited JSON to `NEXUS_AUDIT_LOG_PATH`. Each response records request id, chosen model, provider, strategy, rationale, latency, token cost, token usage, final state, the caller's API key fingerprint, or virtual key id in `virtual_keys` mode (`api_key_id`), and `X-Tenant-Id` (`tenant_id`, a tenant-bound key's tenant), and the analyzer's `domain`. The spend ledger records the same `api_key_id` per request. Tool-calling requests add `tool_count` (tools offered) and `tool_call_names` (functions the model called); tool arguments and results are never recorded, and lines of tool-free requests are unchanged.

The audit, spend-ledger, and feedback-index writes run after the provider answered, outside the attempt loop's failure handling: an I/O error there logs a warning (`audit_log_write_failed`, `spend_ledger_write_failed`, `feedback_index_failed`) and still returns the answer, and no error after the answer triggers a fallback or counts against the provider (see [SAFETY.md](SAFETY.md#accounting-write-failures-are-not-provider-failures)).

## Embeddings

`POST /v1/embeddings` skips Observe and Decide: the client names the model and no
strategy may replace it, because vectors of different models cannot be compared.

```text
POST /v1/embeddings
  -> src/api/embeddings.py: model, dimensions, and input checks          -> 400 / 404
  -> _admit_caller (same as chat; allowlist checked against embedding models)
  -> NexusRouter.embed: rate limit, PII scrubbing, then per attempt
       budget checks -> embeddings circuit -> adapter.embed under the request timeout
       transient failure: wait, then the same model again                -> 503
  -> spend settled (_settle_spend, shared with chat)
  -> is_same_model, ordered_vectors: the requested model, and one finite vector
     of the right length per input                                       -> 502
  -> audit line (record_type=embedding: counts and a SHA-256, no texts)
```

`src/router/embeddings.py` holds the embedding models with their limits and prices.
They are not in the chat catalog, so strategies, fallback chains, and model groups
never see them. Embedding calls add to the shared spend windows but not to the
latency and success statistics that rank chat providers, and they have their own
circuit per provider (`openai/embeddings`). Failures the provider charged for
(`BILLED_ERRORS`) keep their `Idempotency-Key`, so a repeat replays the error; other
failures release it. A replay is looked up before the key's budget is checked. Vectors
are checked and written to JSON in a worker thread, so that a large answer does not hold
up other requests. `src/adapters/embeddings.py` translates the OpenAI and Google request
and response formats; an adapter without embedding models inherits an `embed` that
raises. See the
[embeddings guide](docs/guides/EMBEDDINGS_API_GUIDE.md).

## Tool Calling

Nexus routes OpenAI-style function calling and never executes a tool:

```text
POST /v1/chat/completions {tools, tool_choice, messages with tool_calls / role: tool}
  -> api/tool_calling.py: schema + call/result pairing checks (OpenAI 400s)
  -> RouterRequest.tool_config (ToolConfig) -> Observe (token estimate counts tool schemas)
  -> Decide -> tool-capability gate (NexusRouter.capability_catalog, "tools")
  -> Act: adapter.complete(..., tool_config=...) translates to the provider and back
  -> ProviderResponse.tool_calls -> message.tool_calls, finish_reason "tool_calls"
```

1. `ChatCompletionRequest.tool_config()` turns `tools` / `tool_choice` /
   `parallel_tool_calls` into a frozen `ToolConfig` (`src/router/schemas.py`):
   at most 128 uniquely named function tools with object parameter schemas, and
   a named `tool_choice` that names one of them. `tool_request_error` checks that
   every `tool` message answers a call of the preceding assistant turn and every
   call is answered once.
2. `RouterRequest.uses_tools` is true when tools are offered or replayed. The
   engine's `_tool_capable_attempts` filters the decision's attempts to
   tool-capable models (never adding new ones) and names skipped models in the
   rationale.
3. Adapters receive `tool_config` as a keyword argument only for tool requests,
   so adapters written before tool calling keep serving text requests; streams
   that wrap `complete()` go through `BaseProviderAdapter._complete_once`.
   `src/adapters/tool_calls.py` holds the shared helpers (provider-safe ids,
   stable generated ids, Gemini thought signatures embedded in ids, finish
   reasons, OpenAI-compatible serialization). OpenAI tool requests use the
   Responses API (`function_call` / `function_call_output` items, `store: false`);
   Anthropic uses `tool_use` / `tool_result` blocks; Gemini uses
   `functionDeclarations`, `functionCall`, and `functionResponse` parts; Kimi and
   the mock adapter speak the OpenAI shape.
4. Streamed tool requests are answered from one non-streaming
   `NexusRouter.complete()` call and rendered as `chat.completion.chunk` frames
   with `delta.tool_calls` (`tool_call_stream_frames`), so routing failures stay
   HTTP errors.
5. Response-cache keys, request fingerprints, and token estimates include the
   tool settings and replayed calls; the audit log and logs keep tool counts and
   names only; PII scrubbing covers replayed arguments and tool results.

See [docs/guides/TOOL_CALLING_GUIDE.md](docs/guides/TOOL_CALLING_GUIDE.md).

### Structured Outputs

`response_format` on `/v1/chat/completions` is parsed into a frozen `ResponseFormat`
(`src/router/response_format.py`, which bounds its size and depth) and travels as
`RouterRequest.response_format`; `{"type": "text"}` becomes `None`. The engine keeps the
attempts whose adapter declares the mode (`supports_response_format`, `False` by
default) and passes the format to each of them. Whether a mode exists is a property of
the provider's API, so it lives in the adapter rather than in the per-model capability
data. Cache keys, the idempotency scope, and the token estimate use
`ResponseFormat.canonical_json()`. Streams are answered like streamed tool requests.
See [docs/guides/STRUCTURED_OUTPUTS_GUIDE.md](docs/guides/STRUCTURED_OUTPUTS_GUIDE.md).

### Image Input

`ChatMessage` accepts `content` as an array of `text` and `image_url` parts.
`src/router/images.py` checks each image (strict base64, file signature, dimensions,
size) and turns it into an `ImageInput`. `ChatMessage.content` always holds the text, so
classifiers, strategies, and scrubbing read what they read before; `ChatMessage.parts`
holds text and images in order for the adapters. Parts are a private attribute: they are
absent from `repr` and dumps, so a log or record cannot contain image data by accident.
If code replaces `content` (a redaction), `parts` follows the new text.

The engine keeps attempts with the `vision` capability whose adapter returns `True` from
`supports_image_input` (`False` by default). `RequestAnalyzer` adds
`ImageInput.token_bound` per image to the prompt estimate. Cache keys use the image's
SHA-256. Streams are answered like streamed tool requests.
See [docs/guides/IMAGE_INPUT_GUIDE.md](docs/guides/IMAGE_INPUT_GUIDE.md).

### Anthropic tool use on `/v1/messages`

Claude Code and other Anthropic-format agent loops reach the same pipeline
through a translation layer:

```text
POST /v1/messages {tools, tool_choice, tool_use / tool_result blocks, role: system}
  -> api/anthropic_tools.py: client tools + tool_choice -> ToolConfig (server tools: 400)
  -> api/anthropic_messages.py: blocks -> ChatMessage list (tool_calls, role "tool"),
     Anthropic pairing / placement checks (Anthropic 400s)
  -> NEXUS_MESSAGES_MODEL_MAP (api/main.py) -> admission (virtual key allowlist, budget, RPM)
  -> RouterRequest(tool_config=...) -> the tool pipeline above (gate, adapters, audit)
  -> complete_message: text + tool_use blocks, stop_reason "tool_use"
     (stream: one NexusRouter.complete() call -> tool_message_events SSE)
```

1. `api/anthropic_tools.tool_config` validates client tools (`name`,
   `description`, `input_schema`) and maps `tool_choice` (`auto` -> `auto`,
   `any` -> `required`, `tool` -> a named choice, `none` -> `none`,
   `disable_parallel_tool_use` -> `parallel_tool_calls: false`).
2. `to_router_messages` turns assistant `tool_use` blocks into `tool_calls`
   (ids verbatim, so Gemini signatures embedded in ids survive), user
   `tool_result` blocks into `tool` messages (`is_error` as an `Error: ` text
   prefix), and mid-conversation `system` messages into system messages in
   place, after Anthropic's checks: results answer the previous turn's calls,
   come first in their message, ids are unique, and tool blocks need `tools`.
3. Answers become `tool_use` blocks after any text; streamed tool requests are
   answered from one `complete()` call and rendered as Anthropic events
   (`content_block_start` with an empty `input`, `input_json_delta`
   fragments, `message_delta` with `stop_reason: "tool_use"`).

See [docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md).

## Feedback Loop

Feedback sits after `RESPONDED` and feeds the next requests' `Decide` phase:

```text
RESPONDED -> audit log append -> FeedbackStore.register_request (request index)
POST /v1/feedback -> ownership check (key fingerprint + tenant) -> upsert + hourly totals
next request with X-Router-Strategy: feedback-aware -> Decide reads the totals
```

1. After a provider answers, `NexusRouter._respond` appends the audit record and
   registers the request in `FeedbackStore` (`src/router/feedback.py`,
   `NEXUS_FEEDBACK_PATH`, SQLite in WAL mode). Registration errors are logged as
   `feedback_index_failed` and never fail or retry the request.
2. `POST /v1/feedback` checks that the request id belongs to the caller's scope
   and is inside `NEXUS_FEEDBACK_WINDOW_SECONDS`, then upserts one value per
   `(request_id, metric, source)` with the model, provider, strategy, and domain
   copied from the request index, and updates hourly per-model totals in the same
   transaction.
3. `FeedbackAwareStrategy` reads those totals for the caller, metric, and domain,
   and Thompson-samples among `RuleBasedStrategy`'s attempts (filtered by domain,
   latency class, open circuits, and `NexusRouter.allows_dispatch`, the
   read-only twin of the price and budget checks) with a generator seeded by
   the request id. Below `NEXUS_FEEDBACK_MIN_SAMPLES` it returns the
   `rule-based` decision (cold start).

## Observability

Nexus emits:

- Structured JSON logs through `structlog`
- Prometheus metrics from `/metrics`, including `router_feedback_total{metric, model}` for feedback writes and `budget_alerts_total{type}` / `budget_alert_deliveries_total{outcome}` for budget alerts, and `guardrail_hits_total{rule, stage, action}` for guardrail hits
- OpenTelemetry traces via FastAPI instrumentation
- Grafana dashboard from `dashboards/grafana.json`

## Extension Points

- Add a provider by implementing `BaseProviderAdapter` and registering it in `AdapterRegistry`. To serve tool calls, accept the optional `tool_config` keyword in `complete()` / `stream()`, return the model's calls in `ProviderResponse.tool_calls`, and list `tools` for its models in `NexusRouter.capability_catalog`.
- Add a strategy by subclassing `RoutingStrategy` and wiring it in `build_strategies`.
- Replace classifier weights in `LogisticComplexityClassifier` or load weights from `scripts/train_classifier.py` output.
