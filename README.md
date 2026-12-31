# nexus-llm-router

![Test functions](https://img.shields.io/badge/tests-2634%20passing-brightgreen) ![Python](https://img.shields.io/badge/python-3.11%2B-blue) [![CI](https://github.com/Francis1998/nexus-llm-router/actions/workflows/ci.yml/badge.svg)](https://github.com/Francis1998/nexus-llm-router/actions/workflows/ci.yml)

> Intelligent multi-LLM routing middleware with task-aware model selection, cost optimization, fallback safety, and a drop-in OpenAI-compatible API.

**One endpoint, two tickets, two different models.** Nexus routes OpenAI-compatible requests across GPT, Claude, Gemini and Kimi. The demo below shows why a support FAQ and an engineering escalation go to different models, and why a third draft isn't dispatched at all.

## 60-Second Quickstart

From the repository root with Python 3.11+, run a support shift on a **$0.00105 simulated budget**. The script starts and stops its own loopback HTTP server. No provider keys, `.env`, second terminal or paid calls.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python scripts/support_budget_demo.py --output demo-runs/support
```

```text
FAQ: gpt-6-luna | LP objective minimized estimated cost $0.000005 with quality floor 0.72
Retry: same completion | 8 output tokens
Escalation: gpt-6.3-astra | complex code prompt favors GPT-6.3 Astra quality
Long draft: HTTP 402 | budget cap exceeded for support-demo
Spend: 2 completions | $0.000079 (mock)
Evidence: demo-runs/support/receipt.json + demo-runs/support/migrations/audit-log.jsonl
```

**Inspect the decision:** match `calls.escalation.body.router.request_id` in `receipt.json` to `request_id` in the audit JSONL. The router classified the ticket as `code`; the row records the model, rationale and final state `RESPONDED`. The retry and the 402 added no rows. Only the provider replies, token counts and settled prices are simulated; the policies and stores are real. Omit `--output` for a fresh directory on each repeat.

[Read the receipt step by step](docs/guides/SUPPORT_DESK_DEMO.md) · [Try the API with curl or an SDK](QUICKSTART.md) · [Three more use cases](docs/guides/USE_CASES.md) · [Run with real providers](#run-with-real-providers)

![nexus-llm-router: the official OpenAI SDK calling POST /v1/responses](assets/demo/responses-api.gif)

*The official OpenAI Python SDK calling `POST /v1/responses` (plain and streaming) against nexus with mock providers, recorded from a real run ([how it was recorded](docs/guides/RESPONSES_API_GUIDE.md#how-this-demo-was-recorded)).*

## Why Nexus

Most teams start with one LLM endpoint. That works until traffic grows, latency starts swinging, finance asks why every request hits the most expensive model, and incident review asks why the app kept calling a degraded provider. Nexus gives the application one stable OpenAI-compatible API while moving model choice, fallback, budget, audit, and routing rationale into infra-owned middleware.

Nexus is designed for AI infrastructure engineers running multi-model production pipelines where quality, latency, and cost must be optimized at the same time.

## Problems It Solves

- Issue: every prompt is sent to the same frontier model.
  Nexus solves this by classifying prompt complexity and routing simple tasks to cheaper low-latency models while reserving premium models for hard prompts.

- Issue: spend grows faster than product usage.
  Nexus solves this with cost-aware routing, model cost estimates (including GPT-6.x and Claude Haiku 5.5 long-prompt pricing tiers), per-user budget guardrails, and Prometheus cost metrics.

- Issue: code, medical, legal, and general prompts need different quality defaults.
  Nexus solves this by extracting a domain tag and applying deterministic policy rules such as medical/legal to Claude Opus 5.5 and complex code to GPT-6.2 Astra.

- Issue: agent frameworks call tools, and every provider spells tool calling differently (GPT-6.2 Astra and Sol accept tools only through the Responses API).
  Nexus solves this with OpenAI-compatible `tools` / `tool_choice` / `tool_calls` on `POST /v1/chat/completions`, translated to the OpenAI Responses API, Anthropic tool use, Gemini function calling (thought signatures kept across turns), and Kimi, and routed only to models whose capability data lists `tools`; nexus never executes a tool.

- Issue: one provider has an incident and the app fails hard.
  Nexus solves this with per-provider circuit breakers and automatic fallback chains.

- Issue: provider latency spikes during peak traffic.
  Nexus solves this with latency-aware routing that tracks rolling p95 latency and penalizes slow providers.

- Issue: teams want to compare models without rewriting product code.
  Nexus solves this with stable request-id A/B routing selected by the `X-Router-Strategy` header.

- Issue: support and compliance teams ask why a model answered a request.
  Nexus solves this by persisting durable audit records with `request_id`, selected model, strategy, rationale, latency, token usage, and cost.

- Issue: the gateway logs every request but never learns which model actually satisfied users.
  Nexus solves this with `POST /v1/feedback` (thumbs up/down or a score attached to a `request_id`), per-model summaries with confidence intervals, and a `feedback-aware` strategy that Thompson-samples among the models the default policy would try.

- Issue: a single API key can overwhelm the router.
  Nexus solves this with a token-bucket rate limiter keyed by API key identifier.

- Issue: a user's next request could exceed its budget.
  Nexus checks each candidate's estimated cost against the user's remaining process-local cap before dispatch; if none fits, a non-streaming request returns HTTP 402.

- Issue: anyone who can reach the gateway spends the operator's provider credit, and every team shares one budget and model list.
  Nexus solves this with virtual keys (`NEXUS_AUTH_MODE=virtual_keys`): the master key issues `sk-nexus-...` keys, each with its own budget per UTC window, model allowlist, RPM limit, and expiry, enforced on every model endpoint and revocable at once (see the [virtual keys guide](docs/guides/VIRTUAL_KEYS_GUIDE.md)).

- Issue: PII can leak into third-party providers.
  Nexus solves this with optional regex redaction and a Presidio extension path before provider dispatch.

- Issue: teams need OpenAI compatibility without giving up provider choice.
  Nexus solves this by exposing `/v1/chat/completions`, the OpenAI Responses API (`/v1/responses`), and the Anthropic Messages API (`/v1/messages`) while normalizing OpenAI, Anthropic, Gemini, and Moonshot adapters behind one interface.

- Issue: current models reject sampling parameters (Claude 5.5 returns HTTP 400 for non-default `temperature` / `top_p` / `top_k`, GPT-6 allows them only with reasoning effort `none` and GPT-6.2 rejects `none` outright, Kimi K3.x fixes `temperature` at 1.0, and Gemini 3.x/4 ignores them).
  Nexus solves this by never forwarding `temperature`, `top_p`, `top_k`, or logprobs upstream; each adapter sends only the fields the current models accept (see [Provider parameter compatibility](CONFIGURATION.md#provider-parameter-compatibility)).

- Issue: model routing becomes a hidden product decision.
  Nexus solves this by making routing policy explicit, testable, observable, and owned in infra.

## Feature Map

| Area | What ships | Learn more |
| --- | --- | --- |
| OpenAI- and Anthropic-compatible API | `POST /v1/chat/completions` (with SSE streaming), `POST /v1/responses` (OpenAI Responses API and its SSE event stream), `POST /v1/messages` and `POST /v1/messages/count_tokens` (Anthropic Messages API with client tool use and Anthropic SSE events), `GET /v1/models` (model discovery with pricing, limits, and health), `GET`/`POST /v1/spend`, `GET /health`, `GET /metrics` | [Responses API guide](docs/guides/RESPONSES_API_GUIDE.md), [Anthropic Messages API guide](docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md), [Models API guide](docs/guides/MODELS_API_GUIDE.md), [SSE streaming guide](docs/guides/SSE_STREAMING_GUIDE.md) |
| Embeddings | `POST /v1/embeddings` for OpenAI and Google embedding models under the same keys, budgets, spend ledger, and audit log as chat. A failed call is retried on the same model only, because vectors of different models cannot be compared. | [Embeddings guide and demo](docs/guides/EMBEDDINGS_API_GUIDE.md) |
| Prompt-cache billing | Prompt tokens a provider serves from its own cache are billed at its cached rate (90 to 98 percent below input on current models) and cache writes at its write rate, for OpenAI, Anthropic, Google, and Kimi. Clients get the counts in each API's own `usage` fields, and `GET /v1/spend` shows the saving. | [Prompt-cache billing guide and demo](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md) |
| Routing | 125 strategies chosen per request with `X-Router-Strategy` (default `rule-based`), from cost-optimal and latency-aware to token-budget, long-context, A/B, canary, and feedback-aware routing | [Routing Strategies](#routing-strategies), [CONFIGURATION.md](CONFIGURATION.md) |
| Named model groups | Send `model: "group:support"` on Chat, Responses or Messages. Operators can change the preferred model and its fallbacks without editing clients. Every attempt stays inside both the group and the key's allowlist. | [Setup and recorded failover demo](docs/guides/MODEL_GROUPS_GUIDE.md) |
| Virtual keys | Admin-issued gateway keys (`sk-nexus-...`, stored as HMAC-SHA-256 hashes) with per-key USD budgets that reset per fixed UTC window, model allowlists the router and every fallback respect, RPM limits, expiry, tenant binding, blocking, rotation, and audit-preserving revocation; `NEXUS_AUTH_MODE=virtual_keys` enforces them on every model endpoint, `/v1/keys` manages them with the master key, `GET /v1/key/info` shows a key its own spend and reset time | [Virtual keys guide](docs/guides/VIRTUAL_KEYS_GUIDE.md) |
| Budget alerts | Per-key soft budgets and alert thresholds (default 50 / 80 / 95 % of the hard budget) plus the first 402 per budget window become `budget.*` events recorded once per key and window, audit-logged, and delivered to Standard Webhooks signed endpoints with exponential-backoff retries and an SSRF guard; `GET /v1/keys/{key_id}/alerts` shows delivery status, `POST /v1/alerts/test` sends a signed test event; off by default (`NEXUS_BUDGET_ALERTS_ENABLED`) | [Budget alerts guide](docs/guides/BUDGET_ALERTS_GUIDE.md) |
| Prompt registry | Durable SQLite registry (`/v1/prompts`) of versioned prompt templates with immutable integer versions, SHA-256 content digests, single-pass injection-safe `{{variable}}` substitution, environment labels (`production`, `staging`) for zero-deploy promotion and instant rollback, dry-run `/render`, and first-class `prompt_id` execution on `/v1/chat/completions` with audit provenance and `X-Nexus-Prompt-*` headers | [Prompt registry guide](docs/guides/PROMPT_REGISTRY_GUIDE.md) |
| Tool calling | OpenAI `tools`, `tool_choice`, `parallel_tool_calls`, assistant `tool_calls`, and `role: "tool"` results on `POST /v1/chat/completions` (streaming too), translated for OpenAI (Responses API), Anthropic, Gemini, Kimi, and the mock provider; tool requests only route to tool-capable models (400 `tool_calling_unsupported` otherwise), and nexus never executes tools | [Tool calling guide](docs/guides/TOOL_CALLING_GUIDE.md) |
| Structured outputs | OpenAI `response_format` (`json_object`, `json_schema`) on `POST /v1/chat/completions`, translated for OpenAI, Anthropic, Gemini, Kimi, and the mock provider and kept on every fallback; models whose provider lacks the mode are skipped (400 `response_format_unsupported` when none is left) | [Structured outputs guide](docs/guides/STRUCTURED_OUTPUTS_GUIDE.md) |
| Image input | OpenAI `image_url` parts (base64 PNG, JPEG, WebP, still GIF) on `POST /v1/chat/completions`, translated for OpenAI, Anthropic, Gemini, Kimi, and the mock provider and kept on every fallback; checked before dispatch, counted in the budget estimate, and only routed to models that read images (400 `image_input_unsupported` when none is left) | [Image input guide](docs/guides/IMAGE_INPUT_GUIDE.md) |
| Claude Code gateway | Anthropic tool use on `POST /v1/messages`: `tools`, `tool_choice` (`auto` / `any` / `tool` / `none`), `tool_use` / `tool_result` blocks, and mid-conversation `system` messages, routed to tool-capable models of every provider (Claude Opus 5.5, GPT-6.2 Sol, Gemini 4 Neon, Kimi K3.1 Pro) behind virtual keys and budgets; synthesized `input_json_delta` streaming, `count_tokens` with tools, and `NEXUS_MESSAGES_MODEL_MAP` to map Claude Code's model ids to any provider | [Claude Code gateway guide](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md) |
| Feedback loop | `POST /v1/feedback` rates a completed request by its `request_id` (tenant-scoped, idempotent), `GET /v1/feedback/summary` reports Wilson and normal-approximation intervals per model, strategy, domain, or provider, and `feedback-aware` routes by Thompson sampling with a seeded, replayable draw | [Feedback loop guide](docs/guides/FEEDBACK_LOOP_GUIDE.md) |
| Reliability | per-provider circuit breakers, health-ranked fallback chains, and no fallback splicing once a stream has started | [Failover-priority guide](docs/guides/FAILOVER_PRIORITY_GUIDE.md), [Fallback scoreboard guide](docs/guides/FALLBACK_SCOREBOARD_GUIDE.md) |
| Cost control | provider list prices (including long-prompt tiers and announced price changes, applied on their date), pre-dispatch budget caps, a durable spend ledger, and Prometheus cost metrics | [Built-in model catalog](CONFIGURATION.md#built-in-model-catalog) |
| Gateway guards | API keys reduced to non-reversible fingerprints (or admitted only as issued virtual keys), per-key and per-tenant (`X-Tenant-Id`) rate limits, `Idempotency-Key` replay, and an exact-match response cache | [Gateway guards guide](docs/guides/GATEWAY_GUARDS_GUIDE.md), [Response cache guide](docs/guides/RESPONSE_CACHE_GUIDE.md) |
| Guardrails | Rules in a JSON file (`NEXUS_GUARDRAILS_FILE`, off by default) block or only record requests and answers that contain denied phrases, credentials, contact data, prompt-injection phrases, or too much text. They apply to Chat, Responses, and Messages, to streams, tool calls, cached and replayed answers, and to embedding inputs. | [Guide, example file, and demo](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md) |
| Safety | domain-aware routing (`rule-based` tries Claude Opus 5.5 first for medical and legal prompts), optional PII scrubbing, and a durable audit log of successful completions. Content checks on live traffic, including prompt injection, are off until you set a [guardrails file](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md). The model-deprecation check only logs a warning. | [SAFETY.md](SAFETY.md), [SECURITY.md](SECURITY.md) |
| Observability | Prometheus metrics, Grafana via Docker Compose, OpenTelemetry spans, and structured logs | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Advisors | offline, human-in-the-loop advisors for serving-stack signals such as KV cache, speculative decoding, batching, and MoE routing | [Advisor catalog](docs/ADVISOR_CATALOG.md) |

## Check a model group before rollout

Will `group:support` still have a backup if a virtual key can only use Kimi?
Run `python -m api.group_preflight --models '["kimi-k3.1-pro"]'` with your
gateway settings. [Check fallback order and gate deployments offline](docs/guides/GROUP_PREFLIGHT_GUIDE.md).

![The group has a backup, then only Kimi, then no permitted route.](assets/demo/group-preflight.gif)

## Architecture

```mermaid
flowchart LR
    client["OpenAI or Anthropic SDK / curl / any compatible client"]
    subgraph nexus["nexus-llm-router"]
        api["FastAPI gateway<br/>/v1/chat/completions · /v1/responses · /v1/messages · /v1/embeddings<br/>key fingerprint · rate limits · idempotency · cache"]
        observe["Observe<br/>RequestAnalyzer: domain, complexity,<br/>latency need, token estimate"]
        decide["Decide<br/>X-Router-Strategy → model + fallback chain"]
        act["Act<br/>provider adapters with circuit breakers<br/>and health-ranked fallback"]
        api --> observe --> decide --> act
        api -- "embeddings: the named model only" --> act
    end
    client --> api
    act --> openai["OpenAI GPT-6.2 / GPT-6"]
    act --> anthropic["Anthropic Claude 5.5"]
    act --> google["Google Gemini 4 / 3.8"]
    act --> moonshot["Moonshot Kimi K3.1"]
    act --> records[("spend ledger · audit log · feedback store<br/>Prometheus · OpenTelemetry")]
    records -.->|"POST /v1/feedback ratings → feedback-aware"| decide
```

A freshly routed completion moves `RECEIVED → CLASSIFIED → ROUTED → DISPATCHED → RESPONDED`, with `FALLBACK` and `FAILED` paths. A replay returns before routing; the audit JSONL records successful completions, not every transition. See [ARCHITECTURE.md](ARCHITECTURE.md).

## Documentation Map

| If you want to... | Read |
| --- | --- |
| run nexus locally, step by step | [QUICKSTART.md](QUICKSTART.md) |
| trace a support ticket from policy decision to audit row and spend | [Support desk demo](docs/guides/SUPPORT_DESK_DEMO.md) |
| follow three end-to-end scenarios with real output | [Use cases](docs/guides/USE_CASES.md) |
| call nexus through the OpenAI Responses API | [Responses API guide](docs/guides/RESPONSES_API_GUIDE.md) |
| call nexus through the Anthropic Messages API (Anthropic SDK) | [Anthropic Messages API guide](docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md) |
| run Claude Code (or any Anthropic tool loop) on any provider through nexus | [Claude Code gateway guide](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md) |
| fill a client's model picker with nexus models | [Models API guide](docs/guides/MODELS_API_GUIDE.md) |
| give an agent tools (OpenAI function calling across every provider) | [Tool calling guide](docs/guides/TOOL_CALLING_GUIDE.md) |
| get JSON that follows a schema from any provider | [Structured outputs guide](docs/guides/STRUCTURED_OUTPUTS_GUIDE.md) |
| see what repeated prompts really cost | [Prompt-cache billing guide](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md) |
| ask a question about a screenshot, chart, or photo | [Image input guide](docs/guides/IMAGE_INPUT_GUIDE.md) |
| rate answers and route by user feedback | [Feedback loop guide](docs/guides/FEEDBACK_LOOP_GUIDE.md) |
| give each team its own API key, budget, and model list | [Virtual keys guide](docs/guides/VIRTUAL_KEYS_GUIDE.md) |
| get a signed webhook before a key runs out of budget | [Budget alerts guide](docs/guides/BUDGET_ALERTS_GUIDE.md) |
| stop credentials or confidential names in prompts and answers | [Gateway guardrails guide](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md) |
| manage versioned prompt templates with labels & rollback | [Prompt registry guide](docs/guides/PROMPT_REGISTRY_GUIDE.md) |
| configure strategies, budgets, limits, and models | [CONFIGURATION.md](CONFIGURATION.md) |
| understand the request lifecycle | [ARCHITECTURE.md](ARCHITECTURE.md) |
| review guardrails and the security policy | [SAFETY.md](SAFETY.md), [SECURITY.md](SECURITY.md) |
| browse the advisor modules | [Advisor catalog](docs/ADVISOR_CATALOG.md) |
| contribute | [CONTRIBUTING.md](CONTRIBUTING.md) |
| find a specific guide | [Documentation](#documentation) |
| see what changed | [CHANGELOG.md](CHANGELOG.md) |

## Current Model Stack

Verified on 2026-12-13 against the provider docs, the Google pages again on
2026-12-24, and the Kimi pages again on 2026-12-29:
[OpenAI models](https://developers.openai.com/api/docs/models) (including
[GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra),
[GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol), and the
[Using the latest model guide](https://developers.openai.com/api/docs/guides/latest-model)),
[Anthropic models](https://platform.claude.com/docs/en/models/overview) and
[model deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations),
[Google models](https://aistudio.google.com/docs/models) (including
[Gemini 4 Neon](https://aistudio.google.com/docs/models/gemini-4-neon),
[Gemini Helium](https://aistudio.google.com/docs/models/gemini-helium) and
[Gemini 4 Hydrogen](https://aistudio.google.com/docs/models/gemini-4-hydrogen)),
[pricing](https://aistudio.google.com/docs/pricing),
[changelog](https://aistudio.google.com/docs/changelog) and
[deprecations](https://aistudio.google.com/docs/deprecations), and
[Kimi models](https://platform.kimi.ai/docs/models) and
[pricing](https://platform.kimi.ai/docs/pricing/chat).

Default catalog (`src/router/config.py`), in catalog order:

| Catalog role | Model | List price per 1M tokens (input / output) | Context window |
| --- | --- | --- | --- |
| OpenAI frontier | `gpt-6.3-astra` | $8 / $40; 2x input and 1.5x output above 272K input tokens | 1,050,000 (max input 922,000) |
| OpenAI balanced | `gpt-6-luna` | $0.10 / $0.50; 2x input and 1.5x output above 272K input tokens | 1,050,000 (max input 922,000) |
| Anthropic safety (medical, legal) | `claude-opus-5-5` | $4 / $20 | 1,000,000 |
| Anthropic fast | `claude-haiku-5-5` | $0.10 / $0.50; $0.50 / $2.50 above 100K prompt tokens | 1,000,000 |
| Google pro (paid tier only) | `gemini-4-carbon` | $4 / $20 since 2026-12-01 ($2 / $10 introductory price before) | 1,048,576 |
| Google flash | `gemini-3.8-flash` | $0.75 / $3.75 ($1.50 / $7.50 from 2027-01-01) | 1,048,576 |
| Moonshot | `kimi-k3.1-pro` | $2 / $10 | 1,048,576 |
| OpenAI everyday | `gpt-6.2-sol` | $2 / $10; 2x input and 1.5x output above 272K input tokens | 1,050,000 (max input 922,000) |
| Google frontier (paid tier only) | `gemini-4-neon` | $3 / $15 | 1,048,576 |

`GET /v1/models` lists these nine models. `rule-based` honors any of them that a
request names, unless a domain or complexity rule claims the prompt first (see
[Choosing a model](docs/guides/RESPONSES_API_GUIDE.md#choosing-a-model)), and
serves a request for the deprecated `gemini-4-argon` with `gemini-4-carbon`. No
`rule-based` rule picks the OpenAI everyday or Google frontier entries on its own;
other strategies weigh them like any catalog model.

The adapters also price these current models. Add one to the catalog to route
to it; see [How completions are priced](CONFIGURATION.md#how-completions-are-priced).

| Model | List price per 1M tokens (input / output) | Context window | Notes |
| --- | --- | --- | --- |
| `gpt-6.2-astra` | $8 / $40; 2x / 1.5x above 272K input tokens | 1,050,000 | Superseded by `gpt-6.3-astra`; still served, priced, and mapped via `CATALOG_SUCCESSORS` |
| `gpt-6-astra` | $10 / $50; 2x / 1.5x above 272K input tokens | 1,050,000 | Superseded by `gpt-6.3-astra`; still served and priced |
| `gpt-6.1-sol` | $2 / $10; 2x / 1.5x above 272K input tokens | 1,050,000 | Superseded by `gpt-6.2-sol`; still served and priced |
| `gpt-6.1-terra` | $1 / $5; 2x / 1.5x above 272K input tokens | 1,050,000 | |
| `claude-fable-5-2` | $8 / $40 | 1,000,000 | For demanding reasoning and long-horizon agentic work; supersedes `claude-fable-5-1` ($10 / $50, still priced) |
| `claude-opus-5-6` | $4 / $20 | 1,000,000 | Opt in via a custom catalog; the default Opus route stays on 5.5 |
| `claude-sonnet-5-6` | $2 / $10 | 1,000,000 | Custom catalogs can still use Sonnet 5.5 at the same rate |
| `claude-sonnet-5-5` | $2 / $10 | 1,000,000 | |
| `gemini-helium` | $1.50 / $7.50 | 1,048,576 | Released 2026-12-18; Google's model for high-volume and everyday work, on the free and paid tiers |
| `gemini-4-hydrogen` | $1.50 / $7.50 | 1,048,576 | Succeeded by `gemini-helium` at the same price; still served and priced |
| `gemini-3.5-flash-lite` | $0.30 / $2.50 | 1,048,576 | Google's fastest, lowest-cost model |
| `kimi-k3.2-flash` | $0.30 / $1.20 | 1,048,576 | Released December 2026; Kimi's model for high-volume and latency-sensitive work. [How to opt in](CONFIGURATION.md#opt-in-to-kimi-k32-flash) |
| `kimi-k3.1-pro-highspeed` | $4 / $20 | 1,048,576 | |
| `kimi-k3` | $3 / $15 | 1,048,576 | |

They also price the deprecated `gemini-4-argon` ($4 / $20 since 2026-12-01, like
Carbon) for catalogs that still list it.

On 2026-12-22 we checked the two new Claude 5.6 IDs and base rates against
[Anthropic's model list](https://platform.claude.com/docs/en/models/overview) and
[pricing](https://platform.claude.com/docs/en/about-claude/pricing). These are
standard input and output prices. Prompt tokens a provider serves from its own cache
bill at its lower cached rate, and cache writes at its write rate; see the
[prompt-cache billing guide](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md#prices).

What changed on 2026-12-24 (Gemini Helium):

- **Gemini Helium (`gemini-helium`) is priced and can serve tool calls.** Google
  released it on 2026-12-18 as the successor to `gemini-4-hydrogen`, at the same
  $1.50 / $7.50 per 1M tokens. Before this change the Google adapter had no price
  for it. Even with a catalog row, a request that named it and offered tools went
  to another model, because nexus did not know that Helium supports tools.
  Hydrogen had the same tool gap and is fixed too.
- **It is opt-in, like Hydrogen.** Add one catalog row to use it; see
  [Add Gemini Helium to the catalog](CONFIGURATION.md#add-gemini-helium-to-the-catalog)
  for the row and for why it is not a default.
- **Thinking.** Nexus sends no thinking level, so Helium thinks at its default,
  `high`, and Google bills those tokens as output. The levels each Gemini model
  accepts are listed under
  [Provider parameter compatibility](CONFIGURATION.md#provider-parameter-compatibility).
- Google still serves Hydrogen and has announced no shutdown date, so
  `ModelDeprecationGuard` does not flag it.

What changed on 2026-12-13 (model stack refresh):

- **GPT-6.3 Astra (`gpt-6.3-astra`) succeeds GPT-6.2 Astra as the OpenAI frontier role.**
  Verified against OpenAI's live model docs on 2026-12-13: same $8 / $40 per 1M
  standard pricing ($16 / $60 above 272K input tokens), 1,050,000 context window
  (922,000 max input, 128,000 max output), with persistent reasoning support on the
  Responses API. `gpt-6.2-astra` stays priced, retains its built-in capabilities
  for custom catalogs (`OPENAI_SUPERSEDED_FRONTIER_6_2_ID`), and resolves to
  `gpt-6.3-astra` via `CATALOG_SUCCESSORS` so existing `.env` files and pinned
  requests continue working without error.

What changed on 2026-12-06 (model lifecycle):

- **Gemini 4 Carbon replaces the deprecated Gemini 4 Argon as the Google pro
  role.** Google deprecated `gemini-4-argon` on 2026-12-01. From 2026-12-15 the
  Gemini API answers every request to it with `gemini-4-carbon` at Carbon rates,
  with the same API schema and rate limits. Both list at $4 / $20 per 1M tokens
  since Carbon's introductory price ended on 2026-11-30. Carbon is Google's
  direct replacement, so the default catalog, `NEXUS_FAILOVER_PRIORITY`, and every
  strategy that ranks the catalog now route to it, with Argon's quality prior
  (0.95). Gemini 4 Neon, already in the catalog at $3 / $15, stays the faster,
  lower-cost Google model. Like Neon, Carbon is served on Google's paid tier
  only.
- **Requests and settings that still name `gemini-4-argon` keep working.**
  `rule-based` honors a request for it with Carbon ("explicit request for
  gemini-4-argon honored by its catalog successor gemini-4-carbon"), at the same
  price. A/B arms, canaries, and failover lists that name it route to Carbon
  (logged as `former_catalog_model_setting`) instead of stopping the router from
  starting. A catalog that still lists Argon has it forwarded unchanged on both
  sides of 2026-12-15: Google switches it to Carbon at the same price, so nexus
  does not rewrite it. Virtual keys can no longer list Argon: creating or
  updating a key with it is refused, and a key that allows only Argon gets
  `no_eligible_model`, so PATCH such keys to `gemini-4-carbon`.
- **Carbon may think longer.** Carbon may spend more thinking tokens per
  request than Argon. Google bills them as output, and nexus counts them in
  `completion_tokens`, the cost, budgets, and the spend ledger. Nexus sets no
  thinking level and sends `max_tokens` as `maxOutputTokens`, which thinking also
  uses: raise `max_tokens` and `REQUEST_TIMEOUT_SECONDS` (default 30) if long
  Carbon answers come back truncated or time out.
- `ModelDeprecationGuard` warns on `gemini-4-argon` (replacement
  `gemini-4-carbon`) and reports Google's own rerouting as `routed_to` /
  `routed_on`: Argon to Carbon from 2026-12-15, and `gemini-2.5-pro` to
  `gemini-3.8-flash` and `gemini-2.5-flash` to `gemini-3.5-flash-lite` from
  2026-12-01. These never block, because Google still answers them;
  `gemini-2.5-flash-lite` is not deprecated. Gemini 1.5 and 2.5 Pro now point at
  `gemini-4-carbon`. The router logs the guard's verdict
  (`deprecated_model_requested`) whenever a request names a deprecated model.
- Anthropic retired `claude-sonnet-4-5` on 2026-11-30, so requests to it fail,
  and the guard blocks it. Anthropic also removed fast mode from
  `claude-opus-4-8` that day; nexus never forwards `speed`. `kimi-k2.6` and
  `kimi-k2.7-code` still retire at the end of December 2026.

What changed on 2026-11-24 (lifecycle only; the catalog and prices are unchanged):

- Anthropic deprecated `claude-opus-4-5` (`claude-opus-4-5-20251101`) on
  2026-11-23; it retires from the Claude API on 2027-01-22 (replacement
  `claude-opus-5-5`). `claude-sonnet-4-5` (`claude-sonnet-4-5-20250929`,
  deprecated 2026-09-30) retired on 2026-11-30 (replacement
  `claude-sonnet-5-5`), and requests to it fail. Neither is in the
  catalog or the price tables. `ModelDeprecationGuard` now warns on all four IDs
  and blocks each one from its retirement date (UTC), and blocks
  `claude-3-5-sonnet`, retired on 2025-10-28; see the
  [Model deprecation guard guide](docs/guides/MODEL_DEPRECATION_GUARD_GUIDE.md).
- OpenAI's Healthcare model configurations (`gpt-6.2-astra-healthcare`,
  `gpt-6.2-sol-healthcare`, `gpt-6-astra-healthcare`, `gpt-6.1-sol-healthcare`,
  released 2026-11-24) run only on the Responses API, with a clinical harness
  and a medical-source search index. Nexus does not route them: they are not in
  the catalog or the price tables, and the OpenAI adapter calls Chat Completions.

What changed on 2026-11-19:

- **GPT-6.2 Astra** (OpenAI, 2026-11-17) is the OpenAI frontier role. It supersedes
  GPT-6 Astra at 20% lower list prices with the same window and input cap, so
  `rule-based` complex-code prompts, `NEXUS_CANARY_MODEL`, and the default
  `NEXUS_FAILOVER_PRIORITY` now use it. **GPT-6.2 Sol**, OpenAI's model for everyday
  work, supersedes GPT-6.1 Sol at the same price. Both have a 128,000-token
  maximum output, text and image input, and knowledge cutoffs of 2026-05-18 (Astra)
  and 2026-06-01 (Sol). Clients that pin `gpt-6-astra` or `gpt-6.1-sol` should move
  to the 6.2 IDs. The older models remain available from OpenAI, stay priced, and
  `ModelDeprecationGuard` does not flag them; add them to a custom catalog to keep
  pinning them.
- GPT-6.2 rejects reasoning effort `none` (OpenAI's migration guide says to send
  `low` instead of `none` or `minimal`), requires omitting `temperature`, `top_p`,
  `logprobs`, and `top_logprobs`, offers no Flex processing, and calls tools only
  through the Responses API. Nexus forwards none of those fields from any of its
  APIs, and `/v1/responses` refuses `tools` with a 400.
- **Gemini 4 Neon** (Google, GA 2026-11-18) sits between Hydrogen and Carbon, with
  "quality close to Gemini 4 Carbon at a lower token cost per task". It is served on
  the paid tier only, so drop it from your catalog if your `GOOGLE_API_KEY` is on
  the free tier. Nexus does not set a thinking level, so Neon uses its default
  (`high`), and its default synchronous output limit is 65,536 tokens.
- Cost estimates before a request use standard input and output rates, plus the
  cache-write price where the provider stores prompts on its own. The recorded cost
  uses the provider's cached-input and cache-write rates
  ([prompt-cache billing](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md)). Nexus does not
  model Batch (half price for GPT-6.2; $1.50 / $7.50 for Neon, also its Flex price)
  or Neon's Priority tier ($5.40 / $27).

The other roles were unchanged on 2026-11-19:

- Helium and Hydrogen cost twice as much as Gemini 3.8 Flash until 3.8 Flash rises to $1.50 / $7.50 on 2027-01-01.
- Claude Opus 5.5 is Anthropic's recommended starting point at half Fable 5.2's price.

Gemini 2.5 Pro and 2.5 Flash are deprecated: since 2026-12-01 Google answers them with Gemini 3.8 Flash and Gemini 3.5 Flash-Lite. `ModelDeprecationGuard` points them at `gemini-4-carbon` and `gemini-3.5-flash-lite`.

Nexus never forwards sampling parameters, which these models reject or ignore; see [Provider parameter compatibility](CONFIGURATION.md#provider-parameter-compatibility).

## Demo Gallery

The OpenAI Responses API demo is the hero GIF at the top of this page.

Anthropic Messages API (`POST /v1/messages`, streaming, `count_tokens`) with curl and the official Anthropic SDK:

![Nexus Anthropic Messages API demo](assets/demo/anthropic-messages-api.gif)

Model discovery (`GET /v1/models`) with the official OpenAI SDK:

![Nexus models API demo](assets/demo/models-api.gif)

Embeddings (`POST /v1/embeddings`): the official OpenAI SDK ranks documents, then a virtual key is refused another model, an unsupported vector length, and a request over its budget (mock vectors; [guide](docs/guides/EMBEDDINGS_API_GUIDE.md)):

![Nexus embeddings API demo](assets/demo/embeddings-api.gif)

Prompt-cache billing: three models are asked about the same long handbook twice, and the repeat is billed at the cached rate (invented token counts, real prices; [guide](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md)):

![Nexus prompt-cache billing demo](assets/demo/prompt-cache-billing.gif)

Guardrails (`NEXUS_GUARDRAILS_FILE`): a rules file is tested offline, then the gateway blocks a token in a prompt and a codename in a streamed answer, and records an injection attempt (mock providers; [guide](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md)):

![Nexus gateway guardrails demo](assets/demo/gateway-guardrails.gif)

Tool calling (`tools` → `tool_calls` → the client's `role: "tool"` result → the final answer, then the streamed `delta.tool_calls` chunks and a rejected orphan result) against the mock-provider server:

![Nexus tool calling demo](assets/demo/tool-calling.gif)

Structured outputs (`response_format`: a pydantic schema, a fallback that keeps the format, `json_object` skipping Claude, two 400s, a stream, and an answer cut by `max_tokens`) with mock providers:

![Nexus structured outputs demo](assets/demo/structured-outputs.gif)

Image input (`image_url` parts: a PNG answered by Claude and its audit entry, a fallback that keeps the image, a GIF that skips Gemini, and three 400s) with mock providers:

![Nexus image input demo](assets/demo/image-input.gif)

Anthropic tool use on `POST /v1/messages` as Claude Code sends it (`tools` → `tool_use` → the client's `tool_result` → the final answer under Claude Code's model id mapped to GPT-6.2 Sol, then the streamed `input_json_delta` events, `count_tokens` with tools, and two 400s) against the mock-provider server — see the [Claude Code gateway guide](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md):

![Nexus Anthropic tool use demo](assets/demo/messages-tool-use.gif)

Feedback loop (`POST /v1/feedback`, `GET /v1/feedback/summary`, and `feedback-aware` routing) against the mock-provider server:

![Nexus feedback loop demo](assets/demo/feedback-loop.gif)

Virtual keys (issue a key with the master key, call with it, hit the model allowlist, exhaust a tiny budget with a 402, and revoke it with a 401) against the mock-provider server:

![Nexus virtual keys demo](assets/demo/virtual-keys.gif)

Budget alerts (a signed `budget.test` event, then a key with a tiny daily budget crosses 50 %, 80 %, and its soft budget, gets a 402, and a local receiver verifies each signed webhook; the alert history shows every alert delivered once) against the mock-provider server:

![Nexus budget alerts demo](assets/demo/budget-alerts.gif)

Request cost forecast demo:

![Nexus request cost forecast demo](assets/demo/request-cost-forecast.gif)

Tenant spend quota demo:

![Nexus tenant spend quota demo](assets/demo/tenant-spend-quota.gif)

Prompt-cache affinity demo:

![Nexus prompt-cache affinity demo](assets/demo/prompt-cache-affinity.gif)

Exact-match response cache demo:

![Nexus response-cache demo](assets/demo/response-cache.gif)

SSE streaming demo:

![Nexus SSE streaming demo](assets/demo/sse-stream.gif)

Terminal routing demo with JSON rationale logs:

![Nexus terminal demo](assets/demo.gif)

Observe -> Decide -> Act state-machine demo:

![Nexus decision flow](assets/decision-flow.gif)

Prompt-prefix cache affinity demo:

![Nexus prompt-prefix-cache demo](assets/prompt-prefix-cache.gif)

Soft rate-limit avoidance demo:

![Nexus soft-rate-limit demo](assets/soft-rate-limit.gif)

![ModelDeprecationGuard](assets/demo/model-deprecation-guard.gif)

![ProviderErrorBudgetShed](assets/demo/provider-error-budget-shed.gif)

![ContextWindowFitAdvisor](assets/demo/context-window-fit.gif)

![RequestFingerprintDeduper](assets/demo/request-fingerprint-deduper.gif)

![FirstTokenLatencySloAdvisor](assets/demo/first-token-latency-slo.gif)

![ProviderFallbackChainPlanner](assets/demo/provider-fallback-chain.gif)

![ProviderHealthScoreboard](assets/demo/provider-health-scoreboard.gif)

![StreamingBackpressureAdvisor](assets/demo/stream-backpressure.gif)

![ModelCapabilityMatcher](assets/demo/capability-match.gif)

![PromptCacheHitRateAdvisor](assets/demo/prompt-cache-hit.gif)

![OutputTokenCeilingGuard](assets/demo/output-token-ceiling.gif)

![ProviderRegionAffinityAdvisor](assets/demo/region-affinity.gif)
![RequestPriorityAgingAdvisor](assets/demo/request-priority-aging.gif)
![TenantConcurrencySlotGuard](assets/demo/tenant-concurrency-slots.gif)
![StreamingCancelGraceGuard](assets/demo/streaming-cancel-grace.gif)
![ProviderQuotaRemainingAdvisor](assets/demo/provider-quota-remaining.gif)
![RequestHedgingAdvisor](assets/demo/request-hedging.gif)
![StructuredOutputRepairAdvisor](assets/demo/structured-output-repair.gif)
![ProviderWarmPoolAdvisor](assets/demo/provider-warm-pool.gif)
![PromptCompressionRatioAdvisor](assets/demo/prompt-compression-ratio.gif)
![ProviderColdStartLatencyAdvisor](assets/demo/provider-cold-start-latency.gif)
![SpeculativeDecodeBudgetAdvisor](assets/demo/speculative-decode-budget.gif)
![PrefillTtftRatioAdvisor](assets/demo/prefill-ttft-ratio.gif)
![CostSpikeAnomalyAdvisor](assets/demo/cost-spike-anomaly.gif)
![TenantFairShareLatencySloAdvisor](assets/demo/tenant-fair-share-latency.gif)
![OutputTokenForecastAdvisor](assets/demo/output-token-forecast.gif)
![QueueWaitSloAdvisor](assets/demo/queue-wait-slo.gif)
![ToolSchemaDriftGate](assets/demo/tool-schema-drift.gif)
![ProviderTokenBucketForesightAdvisor](assets/demo/provider-token-bucket-foresight.gif)
![SpeculativeDecodeAbortAdvisor](assets/demo/speculative-decode-abort.gif)
![ProviderHealthHysteresisAdvisor](assets/demo/provider-health-hysteresis.gif)
![StreamingChunkJitterSloAdvisor](assets/demo/streaming-chunk-jitter.gif)
![StickySessionBleedAdvisor](assets/demo/sticky-session-bleed.gif)
![MultimodalTokenTaxAdvisor](assets/demo/multimodal-token-tax.gif)
![SpeculativeDecodeAcceptanceBandAdvisor](assets/demo/speculative-decode-acceptance-band.gif)
![EmbeddingDimMismatchAdvisor](assets/demo/embedding-dim-mismatch-advisor.gif)
![ToolChoiceStickyAffinityAdvisor](assets/demo/tool-choice-sticky-affinity-advisor.gif)
![ReasoningEffortCostBandAdvisor](assets/demo/reasoning-effort-cost-band-advisor.gif)
![ProviderAuthTokenExpiryAdvisor](assets/demo/provider-auth-token-expiry-advisor.gif)
![TokenizerVocabularyDriftAdvisor](assets/demo/tokenizer-vocabulary-drift-advisor.gif)
![ReasoningTraceLeakAdvisor](assets/demo/reasoning-trace-leak-advisor.gif)
![AudioTokenBudgetAdvisor](assets/demo/audio-token-budget-advisor.gif)
![JsonSchemaStrictnessBandAdvisor](assets/demo/json-schema-strictness-band-advisor.gif)
![SpeculativeDecodeRejectionStormAdvisor](assets/demo/speculative-decode-rejection-storm-advisor.gif)
![ContextWindowFragmentationAdvisor](assets/demo/context-window-fragmentation-advisor.gif)
![MoeExpertLoadImbalanceAdvisor](assets/demo/moe-expert-load-imbalance-advisor.gif)
![StructuredOutputRetryBandAdvisor](assets/demo/structured-output-retry-band-advisor.gif)
![LogitBiasMagnitudeBudgetGuard](assets/demo/logit-bias-magnitude-budget-guard.gif)
![PrefillDecodeTokenSkewAdvisor](assets/demo/prefill-decode-token-skew-advisor.gif)
![GrammarConstrainedDecodeBudgetAdvisor](assets/demo/grammar-constrained-decode-budget-advisor.gif)
![StagedRolloutTrafficSplitGuard](assets/demo/staged-rollout-traffic-split-guard.gif)
![KvCacheEvictionPressureAdvisor](assets/demo/kv-cache-eviction-pressure-advisor.gif)
![PromptCacheKeyCollisionAdvisor](assets/demo/prompt-cache-key-collision-advisor.gif)
![TokenizerMismatchAdvisor](assets/demo/tokenizer-mismatch-advisor.gif)
![ProviderWeightDecaySchedulerAdvisor](assets/demo/provider-weight-decay-scheduler.gif)
![LoraAdapterSwapCostAdvisor](assets/demo/lora-adapter-swap-cost.gif)
![ToolArgSizeForesightAdvisor](assets/demo/tool-arg-size-foresight.gif)
![EmbeddingBatchSkewAdvisor](assets/demo/embedding-batch-skew.gif)
![PrefixCacheThrashAdvisor](assets/demo/prefix-cache-thrash.gif)
![KvCacheHitRateAdvisor](assets/demo/kv-cache-hit-rate.gif)

![ParallelToolCallArityAdvisor](assets/demo/parallel-tool-call-arity.gif)
![SystemPromptShareAdvisor](assets/demo/system-prompt-share.gif)
![ReasoningTokenBudgetAdvisor](assets/demo/reasoning-token-budget.gif)
![MultimodalPayloadSizeGate](assets/demo/multimodal-payload-size-gate.gif)
![ProviderExplorationEpsilonAdvisor](assets/demo/provider-exploration-epsilon.gif)
![ResponseCacheTtlAdvisor](assets/demo/response-cache-ttl.gif)
![AdaptiveRetryJitterAdvisor](assets/demo/adaptive-retry-jitter.gif)
![CostAttributionTagLedger](assets/demo/cost-attribution-tag.gif)
![ShadowTrafficMirrorGuard](assets/demo/shadow-traffic.gif)
![ProviderCanaryRolloutGuard](assets/demo/provider-canary.gif)
![JsonSchemaRetryBudgetGuard](assets/demo/json-schema-retry-budget.gif)

![ModelTemperatureClampAdvisor](assets/demo/model-temperature-clamp.gif)

![StickyProviderAffinity](assets/demo/sticky-provider.gif)

![OutputJsonSchemaGuard](assets/demo/output-schema-guard.gif)

## Features

### Core gateway

- **Exact-match response cache** with TTL + tenant namespaces
- **Semantic fuzzy cache** (trigram Jaccard) for near-duplicate prompts
- **SSE streaming** for `stream=true` chat completions
- **Tool calling** on `POST /v1/chat/completions`: OpenAI `tools` (up to 128 function tools), `tool_choice`, `parallel_tool_calls`, assistant `tool_calls`, and `role: "tool"` results, translated to the OpenAI Responses API (GPT-6.2 requires it for tools), Anthropic `tool_use` / `tool_result`, Gemini `functionDeclarations` / `functionResponse` (thought signatures round-trip in the call id), and Kimi; unpaired calls and results are 400s, tool requests route only to tool-capable models, streams carry `delta.tool_calls`, and arguments and results never reach logs or the audit trail — see `docs/guides/TOOL_CALLING_GUIDE.md`
- **Structured outputs** on `POST /v1/chat/completions`: OpenAI `response_format` with `json_object` or a strict `json_schema`, sent as each provider's own field, part of the response-cache key and the budget estimate — see `docs/guides/STRUCTURED_OUTPUTS_GUIDE.md`
- **Image input** on `POST /v1/chat/completions`: OpenAI `image_url` parts with base64 data URLs, checked for type and size, sent in each provider's own format, part of the response-cache key and the budget estimate — see `docs/guides/IMAGE_INPUT_GUIDE.md`
- **OpenAI Responses API** (`POST /v1/responses`): text-only subset with the official SSE event stream, OpenAI error envelopes, and a `nexus` routing block — see `docs/guides/RESPONSES_API_GUIDE.md`
- **Anthropic Messages API** (`POST /v1/messages`, `POST /v1/messages/count_tokens`): text and client tool use for Anthropic SDK apps (`base_url` swap), with Anthropic SSE events, Anthropic error envelopes, `x-api-key` auth, gateway-enforced `stop_sequences`, and a `nexus` routing block; server tools and thinking are rejected with a 400 naming them — see `docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md`
- **Claude Code gateway**: `tools`, `tool_choice`, `tool_use` / `tool_result` blocks, and mid-conversation `system` messages on `/v1/messages`, translated into the same tool-calling request as `/v1/chat/completions` (capability gate, every adapter, ids kept verbatim), synthesized `input_json_delta` streaming, Anthropic-style validation, and `NEXUS_MESSAGES_MODEL_MAP` — see `docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md`
- **Model discovery** (`GET /v1/models`, `GET /v1/models/{id}`): OpenAI-compatible model list for client model pickers, with nexus pricing, token limits, capabilities, and live provider health — see `docs/guides/MODELS_API_GUIDE.md`
- **Request feedback** (`POST /v1/feedback`, `GET /v1/feedback/summary`): rate a completed request by its `request_id` (boolean or `[0, 1]`, one value per request, metric, and source; tenant-scoped; comments never logged) and summarize with 95% intervals; durable SQLite store (`NEXUS_FEEDBACK_PATH`) — see `docs/guides/FEEDBACK_LOOP_GUIDE.md`
- **Router engine** with configurable strategies
- **Adapter pipeline** with full observability
- **Async-first** design using `asyncio` + `httpx`
- **Type-safe** with full `mypy` compliance
- **Production-ready** with Docker, CI/CD, and structured logging

### Gateway guards and data plane

- **StickyProviderAffinity**: session_key → provider sticky map (get/bind/clear) for conversation continuity — see `docs/guides/STICKY_PROVIDER_AFFINITY_GUIDE.md`
- **OutputJsonSchemaGuard**: post-check model JSON against required-keys schema (ok/missing/invalid_json) — see `docs/guides/OUTPUT_JSON_SCHEMA_GUARD_GUIDE.md`
- **RequestCostForecastAdvisor**: offline pre-dispatch USD cost forecast from tokens + $/1M rates — see `docs/guides/REQUEST_COST_FORECAST_GUIDE.md`
- **TenantSpendQuotaEnforcer**: hard UTC calendar-month USD spend caps on top of SpendLedger — see `docs/guides/TENANT_SPEND_QUOTA_GUIDE.md`
- **PromptCacheAffinityRouter**: sticky prefix fingerprint → model after cache hits — see `docs/guides/PROMPT_CACHE_AFFINITY_GUIDE.md`
- **RequestPriorityLane**: high/normal/bulk fair dequeue queue — see `docs/guides/REQUEST_PRIORITY_LANE_GUIDE.md`
- **ModelLatencySlaTracker**: advisory in-memory per-model p50/p95 SLA breach flags — see `docs/guides/MODEL_LATENCY_SLA_GUIDE.md`
- **StreamingTokenBudgetGate**: hard mid-stream token/cost cut-off for SSE completions — see `docs/guides/STREAMING_TOKEN_BUDGET_GUIDE.md`
- **ProviderFallbackScoreboard**: provider health scoring **wired into** `NexusRouter` fallback order (`record_outcome` + `rank()`) — see `docs/guides/FALLBACK_SCOREBOARD_GUIDE.md`
- **ProviderModelListSync**: offline static/provider model-list sync into the capability catalog — see `docs/guides/CAPABILITY_MODEL_LIST_SYNC_GUIDE.md`
- **TenantRateLimiter**: hard per-tenant token-bucket rate limit (distinct from api-key limiter and token-bucket-tenant shed) — see `docs/guides/TENANT_RATE_LIMITER_GUIDE.md`
- **GatewayGuardService**: composed Idempotency-Key replay + hard X-Tenant-Id rate limits on chat completions — see `docs/guides/GATEWAY_GUARDS_GUIDE.md`
- **ModelCapabilityCatalog**: refreshable capability map — see `docs/guides/CAPABILITY_CATALOG_GUIDE.md`
- **IdempotencyStore**: durable Idempotency-Key response replay — see `docs/guides/IDEMPOTENCY_STORE_GUIDE.md`
- **PromptInjectionGateway**: allow/redact/block injection detector, used by the `prompt_injection` [guardrail](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md) — see `docs/guides/PROMPT_INJECTION_GATEWAY_GUIDE.md`
- **Virtual keys** (`NEXUS_AUTH_MODE=virtual_keys`, `/v1/keys`, `GET /v1/key/info`): admin-issued gateway keys with per-key budgets per UTC window (`1h`, `1d`, `1mo`, ...), model allowlists enforced in routing and fallbacks, RPM limits, expiry, tenant binding, blocking, rotation, and revocation; spend and audit records carry the key id, never the secret — see `docs/guides/VIRTUAL_KEYS_GUIDE.md`
- **Budget alerts** (`NEXUS_BUDGET_ALERTS_ENABLED`, `GET /v1/keys/{key_id}/alerts`, `POST /v1/alerts/test`): per-key `soft_budget_usd` and `alert_thresholds`; `budget.threshold_crossed`, `budget.soft_limit_crossed`, and `budget.exhausted` (first 402 per window) recorded exactly once per key and budget window in SQLite, audit-logged, counted in Prometheus, and delivered from an outbox to Standard Webhooks signed endpoints (`webhook-id`, `webhook-timestamp`, `webhook-signature`) with exponential-backoff retries; https-only, public-address targets — see `docs/guides/BUDGET_ALERTS_GUIDE.md`
- **Versioned Prompt Registry** (`NEXUS_PROMPTS_PATH`, `/v1/prompts`, `prompt_id` on `/v1/chat/completions`): immutable prompt versions with SHA-256 digests, single-pass `{{variable}}` rendering, environment label promotion/rollback (`production`, `staging`), dry-run `/render`, virtual-key allowlist enforcement, `X-Nexus-Prompt-*` response headers, and durable audit provenance — see `docs/guides/PROMPT_REGISTRY_GUIDE.md`

![nexus-llm-router Versioned Prompt Registry demo](assets/demo/prompt-registry.gif)

### Advisors and guards

More advisor entries, each with a guide and a module, are listed in the [advisor catalog](docs/ADVISOR_CATALOG.md).

- **ModelTemperatureClampAdvisor**: advisory temperature vs max_allowed bands ok/high/extreme (never rejects; suggested_clamp) — see `docs/guides/MODEL_TEMPERATURE_CLAMP_GUIDE.md`
- **ProviderRegionAffinityAdvisor**: rank providers by preferred-region affinity score (distinct from ProviderHealthScoreboard / StickyProviderAffinity) — see `docs/guides/PROVIDER_REGION_AFFINITY_GUIDE.md`
- **RequestPriorityAgingAdvisor**: wait-age → fresh/aging/stale priority boost bands (Portkey/Helicone gap; distinct from RequestPriorityLane) — see `docs/guides/REQUEST_PRIORITY_AGING_GUIDE.md`
- **TenantConcurrencySlotGuard**: per-tenant in-flight concurrency slots ok/near/full (optional hard gate; Portkey/LiteLLM gap; distinct from TenantRateLimiter) — see `docs/guides/TENANT_CONCURRENCY_SLOT_GUARD_GUIDE.md`
- **StreamingCancelGraceGuard**: post-cancel streaming grace windows open/grace/closed (Portkey/LiteLLM gap; distinct from StreamingBackpressureAdvisor) — see `docs/guides/STREAMING_CANCEL_GRACE_GUARD_GUIDE.md`
- **PromptCompressionRatioAdvisor**: advisory keep/compress/aggressive bands from prompt token ratio (LiteLLM/Portkey/OpenRouter compression gap; distinct from ContextWindowFitGuard / OutputTokenCeilingGuard) — see `docs/guides/PROMPT_COMPRESSION_RATIO_ADVISOR_GUIDE.md`
- **AdaptiveRetryJitterAdvisor**: see `docs/guides/ADAPTIVE_RETRY_JITTER_ADVISOR_GUIDE.md`
- **ProviderColdStartLatencyAdvisor**: advisory provider cold-start latency bands (OpenRouter/LiteLLM/Portkey cold-start gap) — see `docs/guides/PROVIDER_COLD_START_LATENCY_ADVISOR_GUIDE.md`
- **SpeculativeDecodeBudgetAdvisor**: advisory speculative-decode draft-token budget bands (OpenRouter/LiteLLM/Portkey speculative-decode gap) — see `docs/guides/SPECULATIVE_DECODE_BUDGET_ADVISOR_GUIDE.md`
- **PrefillTtftRatioAdvisor**: advisory prefill/TTFT ratio bands (OpenRouter/LiteLLM/Portkey prefill-heavy gap) — see `docs/guides/PREFILL_TTFT_RATIO_ADVISOR_GUIDE.md`
- **SpeculativeDecodeAcceptanceBandAdvisor**: advisory speculative-decode acceptance-rate bands — see `docs/guides/SPECULATIVE_DECODE_ACCEPTANCE_BAND_ADVISOR_GUIDE.md`
- **EmbeddingDimMismatchAdvisor**: advisory embedding dimension mismatch bands — see `docs/guides/EMBEDDING_DIM_MISMATCH_ADVISOR_GUIDE.md`
- **ToolChoiceStickyAffinityAdvisor**: advisory tool-choice sticky affinity drift bands — see `docs/guides/TOOL_CHOICE_STICKY_AFFINITY_ADVISOR_GUIDE.md`
- **ReasoningEffortCostBandAdvisor**: advisory reasoning-effort cost bands — see 
- **StructuredOutputRetryBandAdvisor**: advisory structured-output retry bands (OpenAI/Anthropic/Gemini structured-output retry gap; distinct from JsonSchemaRetryBudgetGuard / AdaptiveRetryJitterAdvisor) — see `docs/guides/STRUCTURED_OUTPUT_RETRY_BAND_ADVISOR_GUIDE.md`
- **LogitBiasMagnitudeBudgetGuard**: advisory logit-bias L1 magnitude budget bands — see `docs/guides/LOGIT_BIAS_MAGNITUDE_BUDGET_GUARD_GUIDE.md`
- **PrefillDecodeTokenSkewAdvisor**: advisory prefill/decode token-skew bands — see `docs/guides/PREFILL_DECODE_TOKEN_SKEW_ADVISOR_GUIDE.md`
- **GrammarConstrainedDecodeBudgetAdvisor**: advisory grammar-constrained decode token-budget bands — see `docs/guides/GRAMMAR_CONSTRAINED_DECODE_BUDGET_ADVISOR_GUIDE.md`
- **TokenizerMismatchAdvisor**: advisory tokenizer mismatch bands — see `docs/guides/TOKENIZER_MISMATCH_ADVISOR_GUIDE.md`
- **ProviderWeightDecaySchedulerAdvisor**: advisory provider weight-decay scheduler bands — see `docs/guides/PROVIDER_WEIGHT_DECAY_SCHEDULER_ADVISOR_GUIDE.md`
- **LoraAdapterSwapCostAdvisor**: advisory LoRA adapter swap cost bands — see `docs/guides/LORA_ADAPTER_SWAP_COST_ADVISOR_GUIDE.md`
- **ToolArgSizeForesightAdvisor**: advisory tool-arg byte foresight vs budget bands — see `docs/guides/TOOL_ARG_SIZE_FORESIGHT_ADVISOR_GUIDE.md`
- **EmbeddingBatchSkewAdvisor**: advisory embedding batch size skew vs target bands — see `docs/guides/EMBEDDING_BATCH_SKEW_ADVISOR_GUIDE.md`
- **PrefixCacheThrashAdvisor**: advisory prefix-cache thrash (evict/hit) bands — see `docs/guides/PREFIX_CACHE_THRASH_ADVISOR_GUIDE.md`
- **MultimodalTokenTaxAdvisor**: advisory multimodal vision-token tax vs text budget bands — see `docs/guides/MULTIMODAL_TOKEN_TAX_ADVISOR_GUIDE.md`
- **StickySessionBleedAdvisor**: advisory sticky-session cross-tenant bleed bands (sticky session isolation gap) — see `docs/guides/STICKY_SESSION_BLEED_ADVISOR_GUIDE.md`
- **StreamingChunkJitterSloAdvisor**: advisory streaming inter-chunk jitter vs SLO bands (vLLM/OpenRouter/LiteLLM stream jitter gap) — see `docs/guides/STREAMING_CHUNK_JITTER_SLO_ADVISOR_GUIDE.md`
- **ProviderHealthHysteresisAdvisor**: advisory provider health hysteresis enter/exit bands (OpenRouter/LiteLLM/Portkey flap gap) — see `docs/guides/PROVIDER_HEALTH_HYSTERESIS_ADVISOR_GUIDE.md`
- **SpeculativeDecodeAbortAdvisor**: advisory speculative-decode abort-rate vs budget bands (vLLM/TensorRT-LLM/OpenRouter abort gap) — see `docs/guides/SPECULATIVE_DECODE_ABORT_ADVISOR_GUIDE.md`
- **KvCacheHitRateAdvisor**: advisory KV-cache hit-rate vs target bands (vLLM/TensorRT-LLM/OpenRouter cache gap) — see `docs/guides/KV_CACHE_HIT_RATE_ADVISOR_GUIDE.md`
- **ProviderTokenBucketForesightAdvisor**: advisory tokens-remaining vs forecast-demand bands (OpenRouter/LiteLLM/Portkey foresight gap) — see `docs/guides/PROVIDER_TOKEN_BUCKET_FORESIGHT_ADVISOR_GUIDE.md`
- **ToolSchemaDriftGate**: advisory declared vs observed tool-schema hash bands (OpenRouter/LiteLLM/Portkey tool-schema drift gap) — see `docs/guides/TOOL_SCHEMA_DRIFT_GATE_GUIDE.md`
- **QueueWaitSloAdvisor**: advisory queue-wait seconds vs SLO bands (OpenRouter/LiteLLM/Portkey queue-wait gap) — see `docs/guides/QUEUE_WAIT_SLO_ADVISOR_GUIDE.md`
- **OutputTokenForecastAdvisor**: advisory estimated completion tokens vs budget bands (OpenRouter/LiteLLM/Portkey foresight gap) — see `docs/guides/OUTPUT_TOKEN_FORECAST_ADVISOR_GUIDE.md`
- **TenantFairShareLatencySloAdvisor**: advisory tenant p95 vs fair-share SLO bands (Helicone/Portkey/LiteLLM fairness gap) — see `docs/guides/TENANT_FAIR_SHARE_LATENCY_SLO_ADVISOR_GUIDE.md`
- **CostSpikeAnomalyAdvisor**: advisory cost-spike anomaly bands (Helicone/Portkey/LiteLLM cost-anomaly gap) — see `docs/guides/COST_SPIKE_ANOMALY_ADVISOR_GUIDE.md`
- **ParallelToolCallArityAdvisor**: advisory parallel tool-call arity bands (OpenRouter/LiteLLM/Portkey tool-fanout gap) — see `docs/guides/PARALLEL_TOOL_CALL_ARITY_ADVISOR_GUIDE.md`
- **SystemPromptShareAdvisor**: advisory system-prompt share-of-context bands (OpenRouter/LiteLLM/Portkey system-prompt bloat gap) — see `docs/guides/SYSTEM_PROMPT_SHARE_ADVISOR_GUIDE.md`
- **ReasoningTokenBudgetAdvisor**: advisory reasoning/thinking-token budget bands (OpenRouter/LiteLLM/Portkey reasoning-budget gap) — see `docs/guides/REASONING_TOKEN_BUDGET_ADVISOR_GUIDE.md`
- **MultimodalPayloadSizeGate**: advisory allow/deny for oversized multimodal payloads (LiteLLM/Portkey/OpenRouter multimodal-limit gap) — see `docs/guides/MULTIMODAL_PAYLOAD_SIZE_GATE_GUIDE.md`
- **ProviderExplorationEpsilonAdvisor**: advisory exploit/explore bands from epsilon-greedy schedule (OpenRouter/LiteLLM/Portkey exploration gap) — see `docs/guides/PROVIDER_EXPLORATION_EPSILON_ADVISOR_GUIDE.md`
- **ResponseCacheTtlAdvisor**: see `docs/guides/RESPONSE_CACHE_TTL_ADVISOR_GUIDE.md`
- **CostAttributionTagLedger**: Helicone-style cost attribution tags + rollups (Helicone/Portkey/LiteLLM gap; distinct from SpendLedgerGuard / TenantSpendQuotaGuard) — see `docs/guides/COST_ATTRIBUTION_TAG_LEDGER_GUIDE.md`
- **ProviderWarmPoolAdvisor**: advisory cold/warming/hot bands from warm replica counts (OpenRouter/LiteLLM/Portkey warm-pool gap; distinct from ProviderHealthGuard / RequestHedgingAdvisor) — see `docs/guides/PROVIDER_WARM_POOL_ADVISOR_GUIDE.md`
- **StructuredOutputRepairAdvisor**: advisory accept/repair/fail bands for structured JSON vs required keys (LiteLLM/Portkey/OpenRouter structured-output repair gap; distinct from JsonSchemaRetryGuard / OutputSchemaGuard) — see `docs/guides/STRUCTURED_OUTPUT_REPAIR_ADVISOR_GUIDE.md`
- **RequestHedgingAdvisor**: advisory hold/hedge/skip bands via wait_ms vs SLO (LiteLLM/Portkey/OpenRouter request-hedging gap; distinct from RequestPriorityAgingAdvisor / FirstTokenLatencySloAdvisor) — see `docs/guides/REQUEST_HEDGING_ADVISOR_GUIDE.md`
- **ShadowTrafficMirrorGuard**: shadow mirror off/mirror/full via mirror_pct sampling (Portkey/Helicone/OpenRouter shadow-traffic gap; distinct from ProviderCanaryRolloutGuard) — see `docs/guides/SHADOW_TRAFFIC_MIRROR_GUARD_GUIDE.md`
- **ProviderCanaryRolloutGuard**: canary rollout off/canary/promote via canary_pct sampling (OpenRouter/Portkey/LiteLLM canary gap; distinct from ShadowTrafficMirrorGuard / ProviderHealthScoreboard) — see `docs/guides/PROVIDER_CANARY_ROLLOUT_GUARD_GUIDE.md`
- **ProviderQuotaRemainingAdvisor**: advisory ok/low/exhausted provider quota-remaining bands (OpenRouter/Helicone gap; distinct from ProviderErrorBudgetShed) — see `docs/guides/PROVIDER_QUOTA_REMAINING_ADVISOR_GUIDE.md`
- **JsonSchemaRetryBudgetGuard**: per-request_id JSON schema repair retry budgets ok/advisory/exhausted (LiteLLM/OpenRouter gap; distinct from OutputJsonSchemaGuard) — see `docs/guides/JSON_SCHEMA_RETRY_BUDGET_GUIDE.md`
- **OutputTokenCeilingGuard**: advisory max_tokens vs ceiling bands ok/near/over (distinct from StreamingTokenBudgetGate / ContextWindowFitAdvisor) — see `docs/guides/OUTPUT_TOKEN_CEILING_GUIDE.md`
- **PromptCacheHitRateAdvisor**: advisory prompt-cache hit-rate bands cold/warm/hot from cached_tokens/prompt_tokens (distinct from RequestFingerprintDeduper / SemanticCacheStrategy) — see `docs/guides/PROMPT_CACHE_HIT_RATE_ADVISOR_GUIDE.md`
- **ModelCapabilityMatcher**: match vision/tools/json_schema/long_context needs to model flags (fit/partial/mismatch; distinct from ContextWindowFitAdvisor / OutputJsonSchemaGuard) — see `docs/guides/MODEL_CAPABILITY_MATCHER_GUIDE.md`
- **StreamingBackpressureAdvisor**: inter-chunk gap bands ok/stall/backpressure (distinct from StreamingTokenBudgetGate / FirstTokenLatencySloAdvisor) — see `docs/guides/STREAMING_BACKPRESSURE_GUIDE.md`
- **ProviderHealthScoreboard**: rolling success/error health bands healthy/degraded/unhealthy (distinct from ProviderFallbackScoreboard / circuit breaker) — see `docs/guides/PROVIDER_HEALTH_SCOREBOARD_GUIDE.md`
- **ProviderFallbackChainPlanner**: ordered provider fallback chains from preference lists (distinct from ProviderFallbackScoreboard) — see `docs/guides/PROVIDER_FALLBACK_CHAIN_GUIDE.md`
- **FirstTokenLatencySloAdvisor**: TTFT / first-token SLO bands within/warn/breach (distinct from ModelLatencySlaTracker E2E) — see `docs/guides/FIRST_TOKEN_LATENCY_SLO_GUIDE.md`
- **RequestFingerprintDeduper**: identical request content-hash dedup window (distinct from IdempotencyStore) — see `docs/guides/REQUEST_FINGERPRINT_DEDUPER_GUIDE.md`
- **ContextWindowFitAdvisor**: offline fit bands (fits/tight/overflow) from estimated_tokens vs model_context_limit — see `docs/guides/CONTEXT_WINDOW_FIT_GUIDE.md`

## Run With Real Providers

After installing in your virtual environment, create `.env` from
[`.env.example`](.env.example) if you don't already have one. Set the keys for
the providers you want to use, stop any mock server on port 8000, then run:

```bash
PYTHONPATH=src uvicorn api.main:app --host 127.0.0.1 --port 8000
```

Unlike the demo, this entrypoint uses real adapters and can incur charges.
`GET /health` reports whether each adapter has a key, not whether the provider
accepted it. See [configuration](CONFIGURATION.md#provider-credentials)
before deploying beyond loopback.

## Quality Gates

```bash
ruff check src/ tests/ scripts/
mypy src/
pytest tests/ -v
```

## Docker Compose

```bash
docker compose up --build
```

Services:

- Router: `http://localhost:8000`
- Prometheus: `http://localhost:9090`
- Grafana: `http://localhost:3000`

## Routing Strategies

Select a strategy with `X-Router-Strategy`:

- `rule-based`: domain and complexity priority matrix
- `classifier`: logistic-regression-style complexity and domain features
- `cost-optimal`: minimizes estimated cost subject to quality floor
- `latency-aware`: penalizes providers with poor rolling p95 latency
- `reliability-aware`: routes to the highest-quality model whose provider circuit is closed, and orders the fallback chain healthy-providers-first
- `weighted-blend`: selects the model with the highest tunable composite of normalized quality, cost, and latency (weights via `NEXUS_BLEND_*`)
- `budget-aware`: selects the highest-quality model whose estimated per-request cost stays within a hard ceiling (`NEXUS_REQUEST_COST_CEILING_USD`); the dual of `cost-optimal`
- `provider-family-cost-ceiling`: selects the highest-quality domain-eligible model whose estimated cost stays within the ceiling for its provider family (`openai` / `anthropic` / `google` / `moonshot`); default via `NEXUS_PROVIDER_FAMILY_COST_CEILING_USD`, with cross-family fallback when nothing fits — OpenRouter/LiteLLM-style family budgets for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-session`: consistent-hashes `session_id` onto one domain-eligible model, so every turn in a session routes to the same model (context/prompt-cache affinity) while distinct sessions spread across the pool
- `sticky-tenant-hash`: consistent-hashes `metadata.tenant_id` (then `user_id` / `sticky_key` fallbacks) onto one domain-eligible model per tenant with healthy ring failover — distinct from `sticky-session`, which pins only `session_id` for conversational affinity across GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
- `value`: selects the model with the best quality-per-dollar ratio, maximizing spend efficiency with no threshold to tune
- `canary`: rolls a configurable traffic fraction (`NEXUS_CANARY_WEIGHT`) onto a canary model (`NEXUS_CANARY_MODEL`) while the rest stays on a stable model (`NEXUS_CANARY_STABLE_MODEL`); health-gated, so a canary whose provider circuit is open is paused and all traffic falls back to the stable model
- `canary-tier-blend`: blends canary traffic with complexity-tier affinity — on the canary slice prefer the canary when it matches the inferred tier, else canary; off-slice or when unhealthy prefer tier match, else highest quality (`NEXUS_CANARY_*`)
- `shadow-traffic-mirror`: cost-optimal primary routing (`NEXUS_QUALITY_FLOOR`) with a deterministic `request_id` slice (`NEXUS_SHADOW_TRAFFIC_PERCENT`, default `5`) that annotates a shadow mirror model from a different provider for dual-run telemetry — LiteLLM/OpenRouter-style shadow comparison without changing the returned primary
- `canary-cost-blend`: blends cost exploration with healthy-provider minimization — default picks the cheapest healthy model, while `NEXUS_CANARY_COST_BLEND_PERCENT` (default `10`) explores the next-cheaper healthy tier via deterministic `request_id` hashing; distinct from `canary-tier-blend`
- `token-cost-anomaly-shed`: sheds to cheaper healthy models when the top quality pick's projected cost/1k exceeds the rolling mean times `NEXUS_TOKEN_COST_ANOMALY_RATIO` (default `2.0`); falls back to quality ranking when no cheaper healthy option exists — LiteLLM/OpenRouter-style spend spike guardrails for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `multi-region-latency-hedge`: stays on highest-quality primary-region models but hedges to the lowest-p50 secondary-region candidate when the primary provider p50 exceeds `NEXUS_LATENCY_HEDGE_MS` (default `500`) — regional latency escape hatch for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `adaptive-timeout-hedge`: keeps the highest-quality eligible model unless its rolling provider p95 exceeds the fastest observed eligible p95 by `NEXUS_ADAPTIVE_TIMEOUT_HEDGE_RATIO` (default `1.5`), then hedges to the fastest observed alternative for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `token-bucket-tenant`: maintains independent tenant request-token buckets (`NEXUS_TOKEN_BUCKET_TENANT_RATE`, default `5`/s); in-budget requests keep quality-first routing while over-budget requests shed to the cheapest domain-eligible GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 model
- `region-carbon-blend`: blends regional carbon intensity with rolling provider p95 latency via `NEXUS_REGION_CARBON_BLEND_WEIGHT` (default `0.5`; `0` = latency only, `1` = carbon only) for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-weight-decay`: exponentially decays provider selection weight after failures (`NEXUS_PROVIDER_WEIGHT_DECAY_FACTOR`, default `0.5`) and recovers slowly on success (`NEXUS_PROVIDER_WEIGHT_RECOVER`, default `0.1`) for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `retry-after-respect`: skips providers still inside a Retry-After cooldown (`NEXUS_RETRY_AFTER_DEFAULT_SECONDS`, default `30`) and falls back to the next healthy provider for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `latency-slope-shed`: sheds the quality leader when its EWMA latency slope exceeds `NEXUS_LATENCY_SLOPE_THRESHOLD_MS` (default `25` ms/step; window via `NEXUS_LATENCY_SLOPE_WINDOW`, default `10`) to a lower-latency / cheaper healthy model for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `latency-budget`: selects the highest-quality model whose provider rolling p95 latency stays within a hard SLA (`NEXUS_LATENCY_SLA_MS`); the latency-domain dual of `budget-aware`, trading quality for speed only when the SLA requires it
- `prompt-length-tier-shed`: sheds frontier-tier models when `prompt_tokens_estimate` exceeds `NEXUS_PROMPT_LENGTH_TIER_TOKENS` (default `8000`) and picks the best mid/economy alternative; short prompts keep pure quality ranking — LiteLLM/OpenRouter-style length tier shedding for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `retry-budget-aware-failover`: prefers highest-quality healthy models while `metadata.retry_remaining` (or `NEXUS_RETRY_BUDGET_DEFAULT`, default `3`) is > 1, then failovers to lowest-latency healthy model on the last attempt — LiteLLM/OpenRouter-style retry-budget routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `cache-hit-sticky-warm-pool`: consistent-hashes a long prompt prefix (min `NEXUS_CACHE_HIT_STICKY_MIN_CHARS`, default `64`) onto one domain-eligible model with healthy ring failover so provider prompt caches stay warm across GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
- `embedding-cache-key-namespace`: consistent-hashes `{NEXUS_EMBEDDING_CACHE_NAMESPACE_PREFIX}:{tenant}` (default prefix `embed`) onto one domain-eligible model with healthy ring failover so embedding/cache keys stay isolated across tenants for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
- `carbon-aware-preference`: prefers lower carbon-intensity providers under `NEXUS_CARBON_AWARE_MAX_INTENSITY` (default `400`) for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-concurrency-lease`: prefers providers with remaining per-tenant in-flight headroom (`NEXUS_TENANT_CONCURRENCY_LEASE`, default `8`) using `InflightStats` keyed by tenant/session — LiteLLM/Portkey-style tenant fairness for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-error-budget-shed`: prefers healthy domain-eligible providers whose rolling `SuccessStats` error rate stays under `NEXUS_PROVIDER_ERROR_BUDGET_RATE` (default `0.15`); when every provider is over budget it falls back to lowest error rate, then quality, for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
- `region-latency-p99-shed`: prefers region-matching domain-eligible providers whose rolling `LatencyStats` p99 stays under `NEXUS_REGION_LATENCY_P99_MS` (default `3000`); when every regional provider is hot it falls back to lowest p99, then quality — LiteLLM/OpenRouter-style regional tail shedding for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-canary-cost`: pins tenants via consistent hashing on `metadata.tenant_id` (with user/session fallbacks) and blends a deterministic `request_id` explore slice (`NEXUS_STICKY_CANARY_COST_PERCENT`, default `10`) toward cheaper healthy models while keeping sticky affinity off-slice — LiteLLM/Portkey-style sticky cost canaries for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `queue-depth-fairness`: prefers domain-eligible providers whose live `InflightStats` queue depth stays under `NEXUS_QUEUE_DEPTH_SOFT_CAP` (default `4`); when every provider is saturated it falls back to lowest depth, then quality — LiteLLM/Portkey-style queue fairness for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-quota-fair-share`: tracks the last `NEXUS_PROVIDER_QUOTA_LOOKBACK` selections (default `100`) and prefers eligible providers below equal request share, shedding over-share providers while preserving quality/cost tie-breaks for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-spend-telemetry`: prefers lower-spend providers once soft USD spend telemetry exceeds `NEXUS_PROVIDER_SPEND_SOFT_USD` (default `10`) for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 fleets
- `semantic-cache-ttl-affinity`: pins cacheable requests to providers with warm TTL under `NEXUS_SEMANTIC_CACHE_TTL_SECONDS` (default `300`) for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `circuit-breaker-half-open-probe`: prefers healthy closed providers and allows only limited concurrent probes into half-open/recovering providers (`NEXUS_CIRCUIT_HALF_OPEN_PROBE_BUDGET`, default `2`) — LiteLLM/Portkey-style half-open probe budgeting for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `latency-slo-shed`: sheds providers whose rolling p95 exceeds `NEXUS_LATENCY_SLO_MS` (default `2000`) when faster alternatives exist; prefers highest quality among under-SLO candidates and falls back to lowest latency when every provider is hot — LiteLLM/OpenRouter-style latency SLO shedding for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `adaptive-timeout`: selects the highest-quality model whose risk-adjusted provider p95 fits an adaptive timeout budget derived from request urgency, recent latency, and success/error signals; prefers faster models under realtime pressure and allows slower higher-quality models when comfortable
- `complexity-tier`: treats the classifier complexity score as a required quality target and picks the cheapest model meeting it — a catalog-adaptive quality-for-cost escalation ladder with no thresholds to tune (falls back to the top-quality model when the target is unreachable)
- `round-robin`: load-balances across every provider offering a domain-eligible model (routing each to that provider's best eligible model), spreading rate-limit pressure instead of converging on one provider; balanced by a stable `request_id` hash so routing stays deterministic and replayable
- `cascade`: routes the primary attempt to the cheapest domain-eligible model and orders the fallback chain by ascending cost, so a failure escalates one price/capability rung at a time instead of jumping to the top-quality model — minimizing expected spend on the common first-attempt-succeeds path with no thresholds to tune
- `epsilon-greedy`: with probability `NEXUS_EPSILON` explores by picking uniformly among domain-eligible models (stable second hash of `request_id`); otherwise exploits the highest-quality eligible model — a replayable bandit policy so under-prioritized catalog entries still get live traffic
- `adaptive-exploration`: like `epsilon-greedy`, but epsilon decays from `NEXUS_ADAPTIVE_EXPLORATION_BASE` (default `0.2`) toward `NEXUS_ADAPTIVE_EXPLORATION_MIN` (default `0.02`) as `SuccessStats` total successes grow — explore more while cold, exploit more as GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic proves out
- `geo-region`: prefers models whose `supported_regions` include the request region (GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 catalog priors)
- `region-tier-affinity`: prefers models matching both request geo region and complexity-mapped tier (frontier/mid/economy), then tier, then region, then quality — no extra `NEXUS_*` knobs
- `soft-family-budget`: deprioritizes provider families whose rolling observed spend exceeds a soft budget (`NEXUS_SOFT_FAMILY_BUDGET_USD`, window via `NEXUS_SOFT_FAMILY_BUDGET_WINDOW_SECONDS`); prefers highest-quality models from under-budget families and falls back to the cheapest other family when every family is hot — OpenRouter/LiteLLM-style family spend steering for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-region-failover`: pins `session_id` to a model inside the first healthy preferred region (request `region` first, then `NEXUS_STICKY_REGION_FAILOVER_PREFERENCES`), failovers to the next region when the preferred pool is unhealthy, and keeps sticky affinity when healthy — geo-residency plus session stickiness for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `region-failover-hysteresis`: like sticky-region-failover but waits for `NEXUS_REGION_FAILOVER_HYSTERESIS_SUCCESSES` (default `3`) consecutive preferred-region successes before flapping back after a failover for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `token-budget`: selects the highest-quality domain-eligible model whose `context_window` fits `prompt_tokens_estimate + max_tokens` within the request `token_budget` (and whose maximum input holds the prompt); fallbacks are other fitting models, and when nothing fits it routes to the model with the most prompt room after reserving `max_tokens`
- `slo-aware`: selects the highest-quality domain-eligible model whose provider rolling success rate meets `NEXUS_AVAILABILITY_SLO`; falls back to the highest success-rate model when nothing meets the SLO
- `semantic-cache`: on `metadata.cache_hit`, prefers the cheapest domain-eligible model; on miss, falls through to cost-optimal under the quality floor
- `least-busy`: selects the highest-quality domain-eligible model on the provider with the lowest current in-flight load; load ties prefer higher quality, then lower estimated cost
- `prompt-prefix-cache`: hashes long shared system-prompt prefixes to sticky provider/model buckets, improving OpenRouter/LiteLLM-style KV-cache affinity for GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1; short prefixes fall back to cost-optimal
- `concurrency-cap`: skips providers whose live in-flight count is at or above `NEXUS_CONCURRENCY_CAP`, then selects the highest-quality remaining model for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic
- `prompt-prefix-cache`: hashes long shared system-prompt prefixes to sticky provider/model buckets, improving OpenRouter/LiteLLM-style KV-cache affinity for GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1; short prefixes fall back to cost-optimal
- `soft-rate-limit`: prefers healthy providers with fewer recent 429/rate-limit observations, so GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic backs away from quota pressure before hard circuit breakers trip
- `cost-latency-pareto`: keeps non-dominated cost/latency candidates (Pareto front on estimated spend and rolling provider p95), then breaks ties by quality — LiteLLM/Portkey-style multi-objective routing across GPT-6, Claude Opus 5.5, Gemini 4, and Kimi K3.1
- `token-bucket-burst`: maintains per-provider token buckets (`NEXUS_TOKEN_BUCKET_CAPACITY`, `NEXUS_TOKEN_BUCKET_REFILL_PER_SEC`) and prefers providers with burst quota for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic; when every bucket is empty it falls back to the highest remaining fraction, then cost
- `model-tier-rate-limit`: infers frontier/mid/economy tiers from model names and applies tier-specific soft RPM ceilings per provider (`NEXUS_TIER_FRONTIER_RPM`, `NEXUS_TIER_MID_RPM`, `NEXUS_TIER_ECONOMY_RPM`); prefers providers under their tier limit for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic and falls back to the least-saturated provider
- `failover-priority`: walks an explicit ordered model preference list and picks the first healthy provider (LiteLLM-style ordered failover)
- `provider-health-score-blend`: blends circuit availability, rolling success rate, inverse p95 latency, model quality, and inverse estimated cost; open circuits are skipped whenever a healthy provider exists (`NEXUS_HEALTH_BLEND_*`)
- `health-cost-latency`: ternary blend of rolling provider success rate, inverse estimated cost, and inverse p95 latency for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic (`NEXUS_HCL_*`)
- `provider-hourly-cost-ceiling`: skips providers whose rolling hourly estimated spend exceeds `NEXUS_PROVIDER_HOURLY_COST_CEILING_USD` (default `5.0`), preferring highest quality under ceiling — distinct from `provider-family-cost-ceiling` for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `quality-weighted-sticky`: sticky-session hashing with hash-ring bucket weights proportional to `quality_score` (higher quality gets larger sticky share) — distinct from uniform `sticky-session` and `sticky-tenant-hash` for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `token-rpm-ceiling`, `provider-circuit-probe`, `carbon-latency-blend`: tracks estimated prompt tokens per provider over a rolling 60-second window and sheds requests that would exceed `NEXUS_TOKEN_RPM_CEILING` (default `100000`) to the next eligible provider for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `adaptive-concurrency-cap`: scales per-provider in-flight caps by rolling success rate and inverse p95 latency (`NEXUS_ADAPTIVE_CONCURRENCY_BASE_CAP`, `NEXUS_ADAPTIVE_CONCURRENCY_MIN_CAP`, `NEXUS_ADAPTIVE_CONCURRENCY_LATENCY_MS`) so unhealthy backends shed load while quality-first routing continues for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-token-fair-share`: fair-share prompt-token budget per provider in a rolling 60-second window (`NEXUS_PROVIDER_TOKEN_FAIR_SHARE_CEILING`, default `100000`) with round-robin weighted by remaining quota for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-budget-cascade`: tracks per-tenant rolling spend, keeps quality-first choices while projected spend fits `NEXUS_TENANT_BUDGET_CASCADE_SOFT`, sheds to cheaper providers up to `NEXUS_TENANT_BUDGET_CASCADE_HARD`, then fails closed with a clear rationale for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-error-budget-reset`: temporarily sheds providers above `NEXUS_PROVIDER_ERROR_BUDGET_RESET_FRACTION` and automatically restores them after `NEXUS_PROVIDER_ERROR_BUDGET_RESET_SECONDS`, distinct from cumulative `provider-error-budget-shed`, for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-region-warmup`: sends each new session's first `NEXUS_STICKY_REGION_WARMUP_REQUESTS` requests to a warmup region, then pins the session to its requested or hash-selected region to prevent cold-start flaps for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-quota-burst`: keeps tenant traffic quality-first below `NEXUS_TENANT_QUOTA_BURST_SOFT`, admits a bounded rolling burst on cheaper fallbacks up to `NEXUS_TENANT_QUOTA_BURST_HARD`, then sheds before dispatch for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-tail-latency-hedge`: keeps the quality leader until its rolling provider p95 exceeds `NEXUS_PROVIDER_TAIL_LATENCY_HEDGE_MS`, then hedges to the fastest observed healthy provider alternative — distinct from p50 region hedging for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-session-migrate`: preserves a session's model pin while its provider meets `NEXUS_STICKY_SESSION_MIGRATE_SUCCESS_THRESHOLD`, then performs one controlled migration to a healthier provider and keeps the new pin for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-cold-start-bias`: prefers the least-observed healthy provider until each reaches `NEXUS_PROVIDER_COLD_START_TARGET` selections inside `NEXUS_PROVIDER_COLD_START_LOOKBACK`, then returns to quality-first routing — LiteLLM/Portkey-style exploration-gap coverage for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-fair-queue`: computes per-tenant request-count deficits over `NEXUS_TENANT_FAIR_QUEUE_LOOKBACK`, preserving highest-quality healthy routes for at/below-share tenants and moving above-share tenants to a cost-efficient relief lane — distinct from provider queue-depth and provider-quota fairness for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-region-drain`: preserves healthy session region pins but evacuates pins listed in `NEXUS_STICKY_REGION_DRAIN_REGIONS` to the first healthy non-draining preferred region, keeping the alternate pin after the drain — Envoy/service-mesh-style operational drain for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-canary-shadow-split`: keeps primary traffic on `NEXUS_PROVIDER_CANARY_PRIMARY_PROVIDER` while a deterministic tenant/request slice (`NEXUS_PROVIDER_CANARY_SHADOW_PERCENT`) identifies a healthy different-provider shadow candidate and records comparison counts for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `sticky-model-pin-expire`: keeps each session on a healthy model for `NEXUS_STICKY_MODEL_PIN_TTL_SECONDS`, then expires the process-local pin and re-evaluates current provider health and quality before creating a fresh pin for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-priority-lanes`: maps configured or per-request tenants into high, normal, and low lanes, preserving quality when capacity is available while using fastest-healthy or cost-efficient relief routes under provider-health or lane-quota pressure for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `request-class-qos`: maps `metadata.request_class` or `metadata.qos_class` to interactive (lowest observed healthy latency + quality), batch (quality-first mid-cost), or bulk (cheapest healthy) policies for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `deadline-aware-pick`: reads `metadata.deadline_ms` or `metadata.remaining_ms` and picks the fastest healthy model when remaining budget is below `NEXUS_DEADLINE_AWARE_THRESHOLD_MS`, otherwise staying quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-success-floor`: skips providers whose rolling success rate is below `NEXUS_PROVIDER_SUCCESS_FLOOR`, preferring highest quality above the floor and emergency-retaining the highest-success provider when every candidate is below for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-warmup-weight`: blends quality with a per-request `metadata.provider_warmup` score (defaulting to `0.5` when omitted) using `NEXUS_PROVIDER_WARMUP_BLEND` for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tenant-soft-isolation`: tracks each tenant's rolling request rate and demotes tenants above `NEXUS_TENANT_SOFT_ISOLATION_RPM` to the cheapest healthy domain-compatible model instead of frontier routing, without rejecting the request, for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `model-capability-gate`: filters candidates to those whose capability set covers every capability in `metadata.required_capabilities` (for example `vision`, `tools`, `long_context`), using a per-request `metadata.model_capabilities` override or the built-in known-model map, and emergency-retains the highest-quality healthy candidate when none match for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `structured-output-prefer`: when `metadata.requires_json` or `metadata.structured_output` is truthy, prefers candidates advertising json/structured capability (from `metadata.structured_models`, `metadata.model_capabilities` / the known-model map with `json`/`structured`/`json_mode`, or a `gpt-5`/`gpt-6`/`claude`/`gemini`/`kimi` name heuristic), ranking by structured support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `long-context-prefer`: when `metadata.min_context_tokens` is a positive int (or `metadata.long_context` is truthy with default threshold `100000`), prefers candidates whose context window meets the threshold (from `metadata.model_context_windows`, the known-model map / catalog, or a `gpt-5`/`gpt-6`/`claude`/`gemini`/`kimi` name heuristic), ranking by context then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `streaming-prefer`: when `metadata.stream` or `metadata.requires_streaming` is truthy, prefers candidates advertising streaming capability (from `metadata.streaming_models`, `metadata.model_capabilities` / the known-model map, or a `gpt-5`/`gpt-6`/`claude`/`gemini`/`kimi` name heuristic), ranking by streaming support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `provider-exclusion`: filters `metadata.excluded_providers` and `metadata.excluded_models` (comma-separated string or list) out of the healthy domain-eligible pool, then quality-first selects; emergency-retains the highest-quality eligible model when every candidate is excluded for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `prompt-injection-risk-shed`: reads `metadata.prompt_injection_risk` and demotes requests at or above `NEXUS_PROMPT_INJECTION_RISK_THRESHOLD` to the cheapest healthy domain-compatible model instead of frontier routing, without rejecting the request, for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `thinking-model-prefer`: when `signals.complexity_score` or `metadata.complexity_score` is at or above `NEXUS_THINKING_COMPLEXITY_THRESHOLD`, prefers thinking/reasoning models (from `metadata.thinking_models` or names containing `o1`/`o3`/`reasoning`/`thinking`/`sonnet`/`opus`), ranking by thinking membership then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `tool-calling-prefer`: when `metadata.requires_tools` is truthy or `metadata.tools` is non-empty, prefers candidates advertising tool/function calling (from `metadata.tool_capable_models`, `metadata.model_capabilities` / the known-model map, or a `gpt-5`/`gpt-6`/`claude`/`gemini`/`kimi` name heuristic), ranking by tool support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `multimodal-input-prefer`: when the messages carry images, or `metadata.has_images` or `metadata.has_audio` is truthy, prefers candidates advertising vision/multimodal capability (from `metadata.multimodal_models`, `metadata.model_capabilities` / the known-model map, or a `gpt-5`/`gpt-6`/`claude`/`gemini`/`kimi-k3`/`vision` name heuristic), ranking by multimodal support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `audio-input-prefer`: when `metadata.requires_audio`, `metadata.audio_input`, or `metadata.audio` is truthy, prefers candidates advertising audio capability (from `metadata.audio_models`, `metadata.model_capabilities` / the known-model map, or an `audio`/`realtime`/`gpt-4o-audio`/`gemini` name heuristic), ranking by audio support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `web-search-prefer`: when `metadata.requires_web_search`, `metadata.web_search`, or `metadata.online` is truthy, prefers candidates advertising web_search capability (from `metadata.web_search_models`, `metadata.model_capabilities` / the known-model map, or a `search`/`online`/`browse` name heuristic), ranking by web-search support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `computer-use-prefer`: when `metadata.requires_computer_use`, `metadata.computer_use`, or `metadata.cua` is truthy, prefers candidates advertising computer_use capability (from `metadata.computer_use_models`, `metadata.model_capabilities` / the known-model map, or a `computer`/`cua`/`operator` name heuristic), ranking by computer-use support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `image-gen-prefer`: when `metadata.requires_image_gen`, `metadata.image_gen`, or `metadata.image_generation` is truthy, prefers candidates advertising `image_gen` capability (from `metadata.image_gen_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `code-execution-prefer`: when `metadata.requires_code_execution`, `metadata.code_execution`, or `metadata.code_interpreter` is truthy, prefers candidates advertising `code_execution` capability (from `metadata.code_execution_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `video-input-prefer`: when `metadata.requires_video`, `metadata.video_input`, or `metadata.has_video` is truthy, prefers candidates advertising `video` capability (from `metadata.video_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `pdf-input-prefer`: when `metadata.requires_pdf` / `metadata.pdf_input` / `metadata.has_pdf` is truthy, prefers candidates advertising `pdf` capability (from `metadata.pdf_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `batch-api-prefer`: when `metadata.requires_batch` / `metadata.batch_api` / `metadata.use_batch` is truthy, prefers candidates advertising `batch` capability (from `metadata.batch_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `reasoning-effort-prefer`: when `metadata.requires_reasoning_effort` / `metadata.reasoning_effort` / `metadata.effort_control` is truthy, prefers candidates advertising `reasoning_effort` capability (from `metadata.reasoning_effort_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `transcription-prefer`: when `metadata.requires_transcription` / `metadata.transcription` / `metadata.speech_to_text` / `metadata.stt` is truthy, prefers candidates advertising `transcription` capability (from `metadata.transcription_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `moderation-prefer`: when `metadata.requires_moderation` / `metadata.moderation` / `metadata.content_moderation` is truthy, prefers candidates advertising `moderation` capability (from `metadata.moderation_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `predicted-outputs-prefer`: when `metadata.requires_predicted_outputs` / `metadata.predicted_outputs` / `metadata.prediction` is truthy, prefers candidates advertising `predicted_outputs` capability (from `metadata.predicted_outputs_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `prompt-caching-prefer`: prefers `prompt_caching`-capable models when signaled via metadata (requires_prompt_caching, prompt_caching, cache_prompt); quality-first otherwise. GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1.
- `fine-tune-prefer`: capability-prefer routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1.
- `embeddings-prefer`: capability-prefer routing for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1.
- `responses-api-prefer` — prefer `responses_api`-capable models when requested
- `file-search-prefer` — prefer `file_search`-capable models when requested
- `vector-store-prefer` — prefer `vector_store`-capable models when requested
- `realtime-api-prefer`: when `metadata.requires_realtime` / `metadata.realtime_api` / `metadata.websocket_streaming` is truthy, prefers candidates advertising `realtime_api` capability (from `metadata.realtime_api_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `mcp-prefer`: when `metadata.requires_mcp` / `metadata.mcp_servers` / `metadata.model_context_protocol` is truthy, prefers candidates advertising `mcp` capability (from `metadata.mcp_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `logprobs-prefer`: when `metadata.requires_logprobs` / `metadata.logprobs` / `metadata.top_logprobs` is truthy, prefers candidates advertising `logprobs` capability (from `metadata.logprobs_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `parallel-tool-prefer`: when `metadata.requires_parallel_tool_calls` / `metadata.parallel_tool_calls` / `metadata.parallel_tools` is truthy, prefers candidates advertising `parallel_tool_calls` capability (from `metadata.parallel_tool_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `deep-research-prefer`: when `metadata.requires_deep_research` / `metadata.deep_research` / `metadata.o_deep_research` is truthy, prefers candidates advertising `deep_research` capability (from `metadata.deep_research_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `agents-api-prefer`: when `metadata.requires_agents_api` / `metadata.agents_api` / `metadata.openai_agents` is truthy, prefers candidates advertising `agents_api` capability (from `metadata.agents_api_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `webhook-prefer`: when `metadata.requires_webhook` / `metadata.webhook_callbacks` / `metadata.async_webhook` is truthy, prefers candidates advertising `webhook` capability (from `metadata.webhook_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `memory-tool-prefer`: when `metadata.requires_memory_tool` / `metadata.memory_tool` / `metadata.agent_memory` is truthy, prefers candidates advertising `memory_tool` capability (from `metadata.memory_tool_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `background-mode-prefer`: when `metadata.requires_background_mode` / `metadata.background_mode` / `metadata.background_agent` is truthy, prefers candidates advertising `background_mode` capability (from `metadata.background_mode_models`, `metadata.model_capabilities` / the known-model map, or a name heuristic), ranking by support then quality then cost; otherwise quality-first for GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1
- `feedback-aware`: Thompson sampling over `Beta(1 + positives, 1 + negatives)` of the caller's `POST /v1/feedback` ratings for the request's domain, among the models `rule-based` would try (minus open circuits and models the engine would refuse for price or budget), with a draw seeded by the request id; below `NEXUS_FEEDBACK_MIN_SAMPLES` (default `20`) it is a `rule-based` cold start — see `docs/guides/FEEDBACK_LOOP_GUIDE.md`
- `ab`: deterministic request-id buckets across two model arms

## Documentation

| Document | Description |
|----------|-------------|
| [Architecture](ARCHITECTURE.md) | System design and component overview |
| [Configuration](CONFIGURATION.md) | All configuration options |
| [Responses API guide](docs/guides/RESPONSES_API_GUIDE.md) | OpenAI Responses API compatibility (`POST /v1/responses`), streaming events, supported fields |
| [Anthropic Messages API guide](docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md) | Anthropic Messages API compatibility (`POST /v1/messages`, `count_tokens`), streaming events, supported fields, error mapping, limitations |
| [Models API guide](docs/guides/MODELS_API_GUIDE.md) | OpenAI-compatible model discovery (`GET /v1/models`) with pricing, limits, capabilities, and live health |
| [Embeddings API guide](docs/guides/EMBEDDINGS_API_GUIDE.md) | OpenAI-compatible embeddings (`POST /v1/embeddings`) with OpenAI and Google models: limits, prices, why the model is never switched, errors |
| [Prompt-cache billing guide](docs/guides/PROMPT_CACHE_BILLING_GUIDE.md) | How cached and cache-write tokens are priced and reported: worked example, price table, client fields, `GET /v1/spend` savings, limits |
| [Tool calling guide](docs/guides/TOOL_CALLING_GUIDE.md) | OpenAI tool / function calling on `POST /v1/chat/completions` across OpenAI (Responses API), Anthropic, Gemini, and Kimi, capability-aware routing, streaming, errors, limitations |
| [Structured outputs guide](docs/guides/STRUCTURED_OUTPUTS_GUIDE.md) | `response_format` with JSON schemas or JSON mode: curl and pydantic examples, support by provider, portable schemas, streaming, caching, errors, limits |
| [Image input guide](docs/guides/IMAGE_INPUT_GUIDE.md) | `image_url` parts: curl and SDK examples, limits, what each provider receives, token estimate, privacy, errors |
| [Claude Code gateway guide](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md) | Anthropic tool use on `POST /v1/messages` for Claude Code and agent loops: setup, model mapping, what works, tool-use reference, streaming events, errors, safety, comparison with claude-code-router and LiteLLM |
| [Feedback loop guide](docs/guides/FEEDBACK_LOOP_GUIDE.md) | Request feedback API, Wilson/normal summaries, and `feedback-aware` Thompson-sampling routing |
| [Virtual keys guide](docs/guides/VIRTUAL_KEYS_GUIDE.md) | Admin-issued gateway keys with per-key budgets and windows, model allowlists, RPM limits, expiry, rotation, and revocation, enforced on every model endpoint |
| [Budget alerts guide](docs/guides/BUDGET_ALERTS_GUIDE.md) | Soft budgets and threshold alerts for virtual keys, delivered once per window as signed Standard Webhooks with retries, history, a test event, and an SSRF guard |
| [Gateway guardrails guide](docs/guides/GATEWAY_GUARDRAILS_GUIDE.md) | Block or record requests and answers by content: rules file, checks, streaming, audit events, offline test command, limits |
| [Prompt registry guide](docs/guides/PROMPT_REGISTRY_GUIDE.md) | Durable SQLite versioned prompt templates (`/v1/prompts`), environment labels & instant rollback, dry-run rendering, and first-class `prompt_id` execution on `/v1/chat/completions` with SHA-256 audit provenance |
| [Use cases](docs/guides/USE_CASES.md) | Three end-to-end scenarios (cost control, OpenAI SDK migration with tenant guards, regulated domains) with real output |
| [Advisor catalog](docs/ADVISOR_CATALOG.md) | Every advisor entry with its guide and module |
| [Epsilon-greedy guide](docs/guides/EPSILON_GREEDY_GUIDE.md) | Explore/exploit routing walkthrough |
| [Adaptive-exploration guide](docs/guides/ADAPTIVE_EXPLORATION_GUIDE.md) | Decaying epsilon explore/exploit walkthrough |
| [Token-budget guide](docs/guides/TOKEN_BUDGET_GUIDE.md) | Context-window-aware quality routing |
| [Geo-region guide](docs/guides/GEO_REGION_GUIDE.md) | Region/residency-aware model selection |
| [Region-tier-affinity guide](docs/guides/REGION_TIER_AFFINITY_GUIDE.md) | Combined geo-region and complexity-tier affinity routing |
| [Soft-family-budget guide](docs/guides/SOFT_FAMILY_BUDGET_GUIDE.md) | Rolling soft spend budgets per provider family |
| [Sticky-region-failover guide](docs/guides/STICKY_REGION_FAILOVER_GUIDE.md) | Session stickiness with ordered region failover |
| [Region-failover-hysteresis guide](docs/guides/REGION_FAILOVER_HYSTERESIS_GUIDE.md) | Region failover with recovery hysteresis |
| [Sticky-tenant-hash guide](docs/guides/STICKY_TENANT_HASH_GUIDE.md) | Per-tenant consistent hashing with healthy failover |
| [Embedding-cache-key-namespace guide](docs/guides/EMBEDDING_CACHE_KEY_NAMESPACE_GUIDE.md) | Tenant-isolated embedding/cache sticky namespace routing |
| [Semantic-cache-ttl-affinity guide](docs/guides/SEMANTIC_CACHE_TTL_AFFINITY_GUIDE.md) | Warm semantic-cache TTL sticky routing |
| [Tenant-concurrency-lease guide](docs/guides/TENANT_CONCURRENCY_LEASE_GUIDE.md) | Per-tenant in-flight concurrency lease routing |
| [Provider-error-budget-shed guide](docs/guides/PROVIDER_ERROR_BUDGET_SHED_GUIDE.md) | Rolling provider error-budget shedding |
| [Region-latency-p99-shed guide](docs/guides/REGION_LATENCY_P99_SHED_GUIDE.md) | Regional p99 tail-latency shedding |
| [Sticky-canary-cost guide](docs/guides/STICKY_CANARY_COST_GUIDE.md) | Sticky tenant affinity with cost canary blend |
| [Queue-depth-fairness guide](docs/guides/QUEUE_DEPTH_FAIRNESS_GUIDE.md) | Soft queue-depth fairness across providers |
| [Provider-quota-fair-share guide](docs/guides/PROVIDER_QUOTA_FAIR_SHARE_GUIDE.md) | Rolling equal-share provider quota routing |
| [Provider-token-fair-share guide](docs/guides/PROVIDER_TOKEN_FAIR_SHARE_GUIDE.md) | Rolling token fair-share routing weighted by remaining quota |
| [Tenant-budget-cascade guide](docs/guides/TENANT_BUDGET_CASCADE_GUIDE.md) | Per-tenant rolling spend cascade with a hard fail-closed ceiling |
| [Circuit-breaker-half-open-probe guide](docs/guides/CIRCUIT_BREAKER_HALF_OPEN_PROBE_GUIDE.md) | Half-open recovery probe budget routing |
| [SLO-aware guide](docs/guides/SLO_AWARE_GUIDE.md) | Availability-SLO quality routing |
| [Adaptive-timeout guide](docs/guides/ADAPTIVE_TIMEOUT_GUIDE.md) | Timeout-adaptive quality routing |
| [Adaptive-timeout-hedge guide](docs/guides/ADAPTIVE_TIMEOUT_HEDGE_GUIDE.md) | Relative p95 hedge from a quality-first provider choice |
| [Token-bucket-tenant guide](docs/guides/TOKEN_BUCKET_TENANT_GUIDE.md) | Per-tenant request budget with cheapest-model shedding |
| [Region-carbon-blend guide](docs/guides/REGION_CARBON_BLEND_GUIDE.md) | Carbon intensity blended with latency scoring |
| [Provider-weight-decay guide](docs/guides/PROVIDER_WEIGHT_DECAY_GUIDE.md) | Exponential provider weight decay with slow recovery |
| [Retry-after-respect guide](docs/guides/RETRY_AFTER_RESPECT_GUIDE.md) | Honor provider Retry-After cooldowns |
| [Semantic-cache guide](docs/guides/SEMANTIC_CACHE_STRATEGY_GUIDE.md) | Cache-hit cheapest / miss cost-optimal routing |
| [Least-busy guide](docs/guides/LEAST_BUSY_GUIDE.md) | Live in-flight load-aware routing |
| [Prompt-prefix-cache guide](docs/guides/PROMPT_PREFIX_CACHE_STRATEGY_GUIDE.md) | Sticky system-prompt prefix affinity for provider KV-cache hits |
| [Concurrency-cap guide](docs/guides/CONCURRENCY_CAP_GUIDE.md) | Per-provider in-flight saturation cap routing |
| [Adaptive-concurrency-cap guide](docs/guides/ADAPTIVE_CONCURRENCY_CAP_GUIDE.md) | Health-derived dynamic in-flight cap routing |
| [Soft-rate-limit guide](docs/guides/SOFT_RATE_LIMIT_GUIDE.md) | Soft 429/rate-limit pressure avoidance |
| [Cost/latency Pareto guide](docs/guides/COST_LATENCY_PARETO_GUIDE.md) | Multi-objective non-dominated cost + latency routing |
| [Token-bucket-burst guide](docs/guides/TOKEN_BUCKET_BURST_GUIDE.md) | Bursty per-provider token-bucket quota routing |
| [Model-tier-rate-limit guide](docs/guides/MODEL_TIER_RATE_LIMIT_GUIDE.md) | Tier-specific soft RPM routing by model name |
| [Failover-priority guide](docs/guides/FAILOVER_PRIORITY_GUIDE.md) | Ordered healthy-provider failover |
| [Provider-health score blend guide](docs/guides/PROVIDER_HEALTH_SCORE_BLEND_GUIDE.md) | LiteLLM/Portkey-style health-aware blended routing |
| [Health/cost/latency guide](docs/guides/HEALTH_COST_LATENCY_GUIDE.md) | Ternary health, cost, and latency blend routing |
| [Provider-family cost-ceiling guide](docs/guides/PROVIDER_FAMILY_COST_CEILING_GUIDE.md) | Per-provider-family spend ceilings for multi-provider budgets |
| [Canary-tier-blend guide](docs/guides/CANARY_TIER_BLEND_GUIDE.md) | Canary rollout with complexity-tier affinity |
| [Latency-SLO-shed guide](docs/guides/LATENCY_SLO_SHED_GUIDE.md) | Latency SLO shedding with under-SLO quality preference |
| [Shadow-traffic-mirror guide](docs/guides/SHADOW_TRAFFIC_MIRROR_GUIDE.md) | Cost-optimal primary with shadow mirror telemetry |
| [Canary-cost-blend guide](docs/guides/CANARY_COST_BLEND_GUIDE.md) | Cost exploration with next-cheaper healthy tier sampling |
| [Token-cost-anomaly-shed guide](docs/guides/TOKEN_COST_ANOMALY_SHED_GUIDE.md) | Rolling cost/1k anomaly shedding with quality fallback |
| [Quickstart](QUICKSTART.md) | Local setup and first request |
| [Safety](SAFETY.md) | Guardrails, fallback, and PII controls |
| [Contributing](CONTRIBUTING.md) | Development workflow and PR process |
| [Security](SECURITY.md) | Vulnerability reporting policy |
| [Changelog](CHANGELOG.md) | Version history |

## License

Apache-2.0 © [Francis1998](https://github.com/Francis1998)

*Last updated: 2026-12-31*
