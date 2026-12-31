# Claude Code Gateway Guide (Anthropic tool use on `POST /v1/messages`)

![Anthropic tool use through nexus: tool_use, tool_result, streamed input_json_delta, count_tokens, and 400s](../../assets/demo/messages-tool-use.gif)

Nexus speaks the **Anthropic Messages API with client tool use**: `tools`,
`tool_choice`, assistant `tool_use` blocks, and user `tool_result` blocks, on
`POST /v1/messages` and `POST /v1/messages/count_tokens`, streaming included.
Point **Claude Code**, the official Anthropic SDKs, or any agent loop built on
the Messages format at nexus, and every turn is routed by nexus's strategies to
a tool-capable model of **any provider** (Claude Opus 5.5, GPT-6.2 Sol, Gemini 4
Neon, Kimi K3.1 Pro), behind one virtual key with budgets, rate limits, an
audit trail, and a spend ledger.

Nexus never executes a tool: it forwards the model's `tool_use` blocks to your
client and your `tool_result` blocks to the model, exactly like tool calling
on `/v1/chat/completions` ([Tool calling guide](TOOL_CALLING_GUIDE.md)), whose
provider translation and capability gate it reuses.

## Contents

- [Why](#why)
- [Prerequisites](#prerequisites)
- [Quickstart: Claude Code through nexus](#quickstart-claude-code-through-nexus)
- [Quickstart: the tool loop with curl](#quickstart-the-tool-loop-with-curl)
- [Mapping Claude Code's model ids to any provider](#mapping-claude-codes-model-ids-to-any-provider)
- [What works with Claude Code, and what does not](#what-works-with-claude-code-and-what-does-not)
- [Tool-use reference](#tool-use-reference)
- [Streaming](#streaming)
- [Errors](#errors)
- [How tool use interacts with other nexus features](#how-tool-use-interacts-with-other-nexus-features)
- [Configuration](#configuration)
- [Safety](#safety)
- [Limitations and roadmap](#limitations-and-roadmap)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [How the demo was recorded](#how-the-demo-was-recorded)
- [Tests](#tests)

## Why

Claude Code and the Claude Agent SDK talk to an Anthropic Messages endpoint
(`ANTHROPIC_BASE_URL`) and send `tools` on every request: without tool use, a
gateway cannot serve them at all. Until this release nexus rejected `tools` on
`/v1/messages` (its guide said "not usable for Claude Code or other agent
loops"), although `/v1/chat/completions` already routed tool calling to every
provider. Popular projects with the same goal close that gap:

| Capability | [claude-code-router](https://github.com/musistudio/claude-code-router) | [LiteLLM proxy](https://docs.litellm.ai/docs/anthropic_unified) | Nexus (this release) |
| --- | --- | --- | --- |
| Anthropic Messages endpoint for Claude Code | Local gateway on `:3456` ([README](https://github.com/musistudio/claude-code-router#how-it-works)) | `POST /v1/messages` for every provider ([Claude Code tutorial](https://docs.litellm.ai/docs/tutorials/claude_non_anthropic_models)) | `POST /v1/messages` (and `?beta=true`, as Claude Code calls it) |
| Client tools (`tool_use` / `tool_result`) on other providers | Yes, translated to OpenAI, Gemini, and other formats | Yes | Yes: OpenAI (Responses API), Anthropic, Gemini, Kimi, mock |
| Streaming tool calls | Yes, translated provider streams | Yes | Synthesized Anthropic events from one provider call ([Streaming](#streaming)) |
| Server tools (web search, code execution, ...) on other providers | Its own web-search and tool plugins | Provider-dependent | Refused with a 400 naming the tool (`Input tag '<type>'`, which Claude Code drops and retries without) |
| Model mapping | Router profiles, rewrites, prefixes | `model_list` aliases | Claude Code's `ANTHROPIC_DEFAULT_*_MODEL` variables, or `NEXUS_MESSAGES_MODEL_MAP` on the gateway |
| Per-developer keys, budgets, rate limits | Client keys with request and token limits | Virtual keys with budgets | Virtual keys (model allowlist, budget window, RPM), per-user budgets, tenant limits |
| Routing policy | Conditions on headers and bodies, ordered fallbacks | Load balancing and fallbacks | 100+ task-aware strategies (`X-Router-Strategy`), capability-gated for tools |
| Audit and spend | Request logs, cost estimates | Spend tracking | Durable audit log (tool names and counts, never inputs or results), SQLite spend ledger, feedback loop |
| `count_tokens` | — | Provider token-count APIs | Router estimate including tool definitions, no provider call |

"—" means the linked docs do not cover it. Claude Code's own requirements come
from its [gateway compatibility guide](https://code.claude.com/docs/en/llm-gateway-protocol):
`/v1/messages` (required) and `/v1/messages/count_tokens` (optional),
`ANTHROPIC_BASE_URL` plus `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY`, and
Anthropic's [tool-use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/overview)
and [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming)
formats (`tool_use` blocks, `input_json_delta`).

What nexus adds over a plain protocol bridge: every Claude Code turn goes
through the same routing strategies, capability gate, fallbacks, circuit
breakers, budgets, virtual keys, idempotency, audit log, and spend ledger as
the rest of the gateway, and the `nexus` block on each answer says which model
served it and why.

## Prerequisites

- nexus running with provider keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
  `GOOGLE_API_KEY`, `MOONSHOT_API_KEY`; see [QUICKSTART](../../QUICKSTART.md)),
  or fully offline with mock providers (`scripts/serve_mock.py`);
- for Claude Code: a recent Claude Code CLI (the variables below are from its
  current documentation);
- for team use: `NEXUS_AUTH_MODE=virtual_keys` and a virtual key per developer
  ([Virtual keys guide](VIRTUAL_KEYS_GUIDE.md)).

## Quickstart: Claude Code through nexus

1. Start nexus (real providers, or mock providers for a dry run) and, for team
   use, issue each developer a virtual key:

   ```bash
   export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY="$(openssl rand -hex 32)"
   PYTHONPATH=src uvicorn api.main:app --port 8000            # real providers
   PYTHONPATH=src python scripts/serve_mock.py --port 8000     # or: mock providers, no keys

   curl -s localhost:8000/v1/keys -H "Authorization: Bearer $NEXUS_MASTER_KEY" \
     -H 'content-type: application/json' \
     -d '{"alias": "alice-laptop", "models": ["gpt-6.2-sol", "gemini-3.8-flash"], "max_budget_usd": 25, "budget_duration": "30d"}'
   ```

   The response's `key` field is the secret (shown once). Without
   `NEXUS_AUTH_MODE=virtual_keys`, nexus serves any key and only fingerprints it.

2. Point Claude Code at nexus:

   ```bash
   export ANTHROPIC_BASE_URL=http://localhost:8000
   export ANTHROPIC_AUTH_TOKEN=<nexus virtual key>        # sent as Authorization: Bearer
   export CLAUDE_CODE_DISABLE_THINKING=1                   # nexus does not route extended thinking
   export CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1         # strips beta-only fields nexus rejects
   # Name models the key allows (or map Claude Code's ids on the gateway instead):
   export ANTHROPIC_MODEL=gpt-6.2-sol                      # main turns and subagents
   export ANTHROPIC_DEFAULT_HAIKU_MODEL=gemini-3.8-flash   # background requests
   claude
   ```

3. Watch the gateway: each Claude Code turn appears in the audit log
   (`NEXUS_AUDIT_LOG_PATH`) with the model that served it, the tool count, and
   the names of the tools the model called; `GET /v1/key/info` shows the key's
   spend.

Why the two `CLAUDE_CODE_DISABLE_*` variables: Claude Code sends
`thinking: {"type": "adaptive"}` to current models and to model ids it does not
recognize, and pre-release fields (`context_management`,
`output_config.format`, `defer_loading`, ...) with their beta headers. Nexus
answers those with a 400 naming the field rather than dropping them silently;
the two variables are Claude Code's documented switches for gateways that do
not forward them. Without `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`, recent
Claude Code versions still recover by themselves from the
`context_management: Extra inputs are not permitted` 400, but not from every
beta field.

## Quickstart: the tool loop with curl

Any client that speaks the Messages format runs the same loop. Real output of a
nexus started with mock providers and a model map
(`NEXUS_MESSAGES_MODEL_MAP='{"claude-opus-5-5": "gpt-6.2-sol"}' PYTHONPATH=src python scripts/serve_mock.py --port 8794`;
mock providers call the first tool with arguments built from its schema):

```bash
curl -s localhost:8794/v1/messages \
  -H 'content-type: application/json' -H 'x-api-key: sk-demo-local' \
  -H 'anthropic-version: 2023-06-01' \
  -d '{
    "model": "claude-opus-5-5",
    "max_tokens": 512,
    "tools": [{
      "name": "get_weather",
      "description": "Current weather for a city",
      "input_schema": {
        "type": "object",
        "properties": {
          "city": {"type": "string", "examples": ["Paris"]},
          "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}
        },
        "required": ["city", "unit"]
      }
    }],
    "messages": [{"role": "user", "content": "Plan a three-day family trip to Paris: check the weather in Paris first, then compare museum, river-cruise, and day-trip options by cost, crowds, and transit time, and analyze the trade-offs to recommend an itinerary with a phased backup plan for rain."}]
  }'
```

```json
{
  "id": "msg_b499535721da429e867e034ec569f1b0",
  "type": "message",
  "role": "assistant",
  "model": "gpt-6.2-sol",
  "content": [
    {
      "type": "tool_use",
      "id": "call_d8beb1ed7ce23e236e8edb06",
      "name": "get_weather",
      "input": {"city": "Paris", "unit": "celsius"}
    }
  ],
  "stop_reason": "tool_use",
  "stop_sequence": null,
  "usage": {"input_tokens": 63, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 16},
  "nexus": {
    "routing_strategy": "rule-based",
    "rationale": "explicit compatible model request honored",
    "cost_usd": 0.000079,
    "latency_ms": 0.2083750005112961,
    "request_id": "fd267fd75958407d914a730ae987b240"
  }
}
```

Run the tool yourself, then append the assistant turn **unchanged** and a user
turn with one `tool_result` per `tool_use` (echo each `id` exactly):

```json
{"role": "assistant", "content": [{"type": "tool_use", "id": "call_d8beb1ed7ce23e236e8edb06", "name": "get_weather", "input": {"city": "Paris", "unit": "celsius"}}]},
{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_d8beb1ed7ce23e236e8edb06", "content": "{\"city\": \"Paris\", \"temp\": 18, \"unit\": \"celsius\", \"sky\": \"clear\"}"}]}
```

The next answer (real output):

```json
{"id":"msg_e4f21827b21f4090af47a5edb6439528","type":"message","role":"assistant","model":"gpt-6.2-sol","content":[{"type":"text","text":"[gpt-6.2-sol] answer from tool results: get_weather returned {\"city\": \"Paris\", \"temp\": 18, \"unit\": \"celsius\", \"sky\": \"clear\"}"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":79,"output_tokens":16},"nexus":{"routing_strategy":"rule-based","rationale":"explicit compatible model request honored","cost_usd":0.000095,"latency_ms":0.15658298798371106,"request_id":"c9d82e7651bb4338af65c25cabdb93b6"}}
```

### The official Anthropic Python SDK

The SDK appends `/v1/messages` to `base_url`, so pass the server root. Replaying
the SDK's own content blocks works (nexus accepts the `caller` /
`toolset_name` fields they carry at their direct-call / `null` values):

```python
import json

import anthropic

client = anthropic.Anthropic(base_url="http://localhost:8000", api_key="<nexus key>")
tools = [{"name": "get_weather", "description": "Current weather for a city",
          "input_schema": {"type": "object", "properties": {"city": {"type": "string"}},
                           "required": ["city"]}}]
messages = [{"role": "user", "content": "What's the weather in Paris?"}]

while True:
    message = client.messages.create(model="claude-opus-5-5", max_tokens=1024,
                                     tools=tools, messages=messages)
    messages.append({"role": "assistant", "content": message.content})
    if message.stop_reason != "tool_use":
        break
    results = [
        {"type": "tool_result", "tool_use_id": block.id,
         "content": json.dumps(get_weather(**block.input))}  # your own function
        for block in message.content if block.type == "tool_use"
    ]
    messages.append({"role": "user", "content": results})

print(message.content[0].text, message.model, message.model_extra["nexus"]["rationale"])
```

`client.messages.stream(...)` works too: the SDK assembles `input_json_delta`
fragments into each `tool_use` block's `input` (verified with `anthropic`
2.17.0 against a live mock gateway, including inputs split into nine fragments
with quotes, backslashes, and non-ASCII text).

## Mapping Claude Code's model ids to any provider

Claude Code sends Anthropic model ids (`claude-opus-5-5`, `claude-haiku-5-5`, or
whatever its `opus` / `sonnet` / `haiku` aliases resolve to) for its main turns,
subagents, and background requests. Nexus treats `model` exactly as on every
endpoint: a **routing hint**. With the default `rule-based` strategy a catalog
id is honored unless a stronger rule claims the prompt first (medical and legal
prompts go to Claude Opus 5.5, complex code prompts to GPT-6.2 Astra, short
realtime prompts to Gemini 3.8 Flash); other strategies (`X-Router-Strategy`)
pick by cost, latency, quality, and so on. Three ways to choose providers:

| Approach | Where | Example | Effect |
| --- | --- | --- | --- |
| Claude Code model variables | each developer machine (or managed settings) | `ANTHROPIC_MODEL=gpt-6.2-sol`, `ANTHROPIC_DEFAULT_HAIKU_MODEL=gemini-3.8-flash` | Claude Code sends nexus catalog ids directly. Claude Code then treats them as unrecognized ids (assumes a 1M context and current-model features). |
| `NEXUS_MESSAGES_MODEL_MAP` | the gateway | `{"claude-opus-5-5": "gpt-6.2-sol", "claude-haiku-5-5": "gemini-3.8-flash"}` | Developers keep Claude Code's defaults; the gateway rewrites the ids for everyone, without touching any laptop. |
| Virtual-key allowlists | per key | `"models": ["gpt-6.2-sol", "gemini-3.8-flash"]` | Strategy picks outside the list are rerouted to an allowed model (best quality prior first), so a one-model list pins every turn. A request that names a catalog model outside the list is a 403, so combine it with one of the rows above. |

**Which model actually serves a turn.** The model id is a hint, and with
`rule-based` the domain and complexity rules run first. On mock providers, a
Claude Code-style request (its system prompt, `Bash` and `Read` tools, and a
one-line task such as "Fix the failing unit test ...") was claimed by the
"simple realtime prompt favors low latency" rule and served by Gemini 3.8 Flash
although it named `claude-opus-5-5`, mapped or not; long design-style prompts
honored the (mapped) id. For a deterministic provider per developer, issue the
developer's key with a model allowlist: every pick outside it is rerouted inside
it, and a one-model allowlist pins every turn. Map Claude Code's ids to allowed
models (or set the Claude Code model variables) so that its explicit ids are not
refused with a 403. `nexus.rationale` on each answer, and the audit log, show
which rule or reroute decided.

`NEXUS_MESSAGES_MODEL_MAP` (JSON object, up to 64 entries) applies to
`/v1/messages` and `/v1/messages/count_tokens` only. A mapped request is handled
exactly as if the client had named the target model: the virtual-key allowlist
checks the **target**, the strategy sees the target as `requested_model`, and
`message.model` reports the model that served the request. Targets must be
catalog models (`GET /v1/models`); a target outside the catalog is a 500
`api_error` naming the setting, so a typo never routes silently elsewhere.
Empty ids and chains (a target that is itself mapped) are rejected at startup.

To make the strategy rather than the client's id decide, send
`X-Router-Strategy` through Claude Code's custom headers, for example
`ANTHROPIC_CUSTOM_HEADERS="X-Router-Strategy: tool-calling-prefer"` (ranks
tool-capable models by quality, then cost).

## What works with Claude Code, and what does not

| Claude Code feature | Through nexus | Notes |
| --- | --- | --- |
| Agent loop: Read, Edit, Write, Bash, Grep, Glob, TodoWrite, subagents, MCP tools (client side) | Works | Client tools: nexus routes the definitions and the `tool_use` / `tool_result` turns; Claude Code runs every tool locally. |
| `POST /v1/messages?beta=true` | Works | The query string is ignored; `anthropic-version` and `anthropic-beta` headers are accepted and not forwarded. |
| Streaming | Works, synthesized | Tool turns arrive all at once after the provider answered ([Streaming](#streaming)); the terminal shows the turn when it is complete. |
| `POST /v1/messages/count_tokens` (`/context`) | Works, estimated | The router estimate (about four characters per token, tool definitions included), not a provider tokenizer count. |
| Mid-conversation `role: "system"` messages (sent to Claude Opus 5.5 and unrecognized ids) | Works | Placement rules as in the Anthropic API. Anthropic and Gemini upstreams receive the text appended to the system instruction; OpenAI and Kimi keep it in place. |
| Parallel tool calls | Works | Several `tool_use` blocks per turn; `disable_parallel_tool_use` is honored by OpenAI, Anthropic, and Kimi, and by keeping Gemini's first call. |
| `tool_choice` `auto` / `any` / `tool` / `none` | Works | See [the mapping](#tool_choice). |
| Extended thinking (`thinking: {"type": "adaptive"}`) | Not routed: 400 | Set `CLAUDE_CODE_DISABLE_THINKING=1`. |
| Pre-release fields (`context_management`, `output_config.format`, `defer_loading`, `strict` tools, ...) | Not routed: 400 | Set `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`. `output_config.effort` is accepted and ignored. |
| Anthropic server tools: web search, code execution, computer use, the advisor tool | Not routed: 400 | The 400 carries Anthropic's `Input tag '<type>'` wording, which Claude Code recognizes to drop the advisor tool and retry. Claude Code's WebSearch tool, which asks the API to run Anthropic's server-side web search, reports an error instead of results. |
| Pasted images and screenshots, PDFs | Not routed: 400 | `/v1/messages` takes no `image` or `document` blocks; [chat completions](IMAGE_INPUT_GUIDE.md) accept images. |
| Prompt caching (`cache_control`) | Accepted, not forwarded | Claude models bill every turn as uncached input. OpenAI, Google, and Kimi cache long prompts on their own: those turns bill at the cached rate and fill Claude Code's cache counters ([guide](PROMPT_CACHE_BILLING_GUIDE.md)). |
| Gateway model discovery (`CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`) | Not verified | `GET /v1/models` returns nexus's OpenAI-format list; nexus does not test it with Claude Code. |
| Rate-limit headers (`anthropic-ratelimit-unified-*`, `retry-after`) | Not sent | 429s carry the Anthropic error envelope only. |

## Tool-use reference

Everything not listed here (headers, `system`, `stop_sequences`, `metadata`,
`Idempotency-Key`, the `nexus` block) works as described in the
[Anthropic Messages API guide](ANTHROPIC_MESSAGES_API_GUIDE.md).

### Request fields

| Field | Type | Rules |
| --- | --- | --- |
| `tools` | array of client tools | At most **128**; an empty list counts as no tools. Names must be unique. |
| `tools[].type` | `"custom"` (default; `null` or omitted means the same) | Any other value is a server tool (`web_search_*`, `code_execution_*`, `computer_*`, `bash_*`, `text_editor_*`, `memory_*`, `tool_search_*`, `mcp_toolset`, ...): 400. |
| `tools[].name` | string | Required; must match `^[a-zA-Z0-9_-]{1,64}$` (the rule every provider accepts). |
| `tools[].description` | string | Optional; forwarded to every provider. |
| `tools[].input_schema` | JSON Schema object | Required; `"type": "object"`. Forwarded as the function parameters. |
| `tools[].cache_control`, `tools[].eager_input_streaming` | | Accepted and ignored (delivery hints). |
| `tools[].strict`, `defer_loading`, `input_examples`, `allowed_callers` | | Accepted only at their defaults (`false` / `null` / `["direct"]`); other values are a 400 (strict tool use, tool search, input examples, and programmatic tool calling are not routed). |
| `tool_choice` | object | See [below](#tool_choice). Omitted: the provider default (`auto`). |
| `max_tokens` | integer | At least **16** when the request offers tools or replays tool blocks (the OpenAI Responses API minimum, applied to every provider). |

#### `tool_choice`

| Anthropic `tool_choice` | Router (`/v1/chat/completions`) equivalent | Behavior |
| --- | --- | --- |
| `{"type": "auto"}` | `"auto"` | The model decides. Without tools: accepted, no effect. |
| `{"type": "any"}` | `"required"` | The model must call one of the tools. Without tools: 400. |
| `{"type": "tool", "name": "get_weather"}` | named function | The model must call that tool; it must be declared in `tools`. |
| `{"type": "none"}` | `"none"` | The model must not call tools (they stay declared). Accepts no other field. |
| `"disable_parallel_tool_use": true` (on `auto` / `any` / `tool`) | `parallel_tool_calls: false` | At most one call per turn. `false` keeps the provider default. |

### Message content blocks

| Block | Where | Fields | Becomes (router) |
| --- | --- | --- | --- |
| `text` | any message | `text`, `cache_control`, `citations` | message text (blocks joined with newlines). A `content` list holds block objects only. |
| `tool_use` | `assistant` | `id` (non-empty, unique within its turn), `name`, `input` (object of JSON values; `NaN` / `Infinity` are a 400), `cache_control`; `caller` only `{"type": "direct"}` / `null`; `toolset_name` only `null` | an entry of the assistant message's `tool_calls`, id kept verbatim |
| `tool_result` | `user`, before any other block | `tool_use_id`, `content` (string or `text` blocks; may be omitted), `is_error`, `cache_control`; `toolset_name` only `null` | a `tool` message answering that id; `is_error: true` prefixes the text with `Error: ` |
| `role: "system"` message | between turns | `content` string or `text` blocks | a system message at that position |

Pairing rules, checked before routing (the Anthropic API's rules, so the
outcome never depends on the routed provider):

- consecutive `user` (or `assistant`) entries form one turn, as the Anthropic
  API combines them, so calls or results may be split across entries;
- every `tool_use` of an assistant turn needs a `tool_result` in the **next**
  turn, which must be a `user` turn; results answer only calls of the
  previous turn, each once;
- `tool_use` ids are unique within their turn; a later turn may reuse an id
  (Kimi numbers calls per answer: `get_weather:0` in every tool turn);
- `tool_result` blocks come before any text in their message;
- a request with `tool_use` or `tool_result` blocks must define `tools`;
- a mid-conversation `system` message cannot be the first entry, must follow a
  `user` turn (a `tool_result` turn counts), and must end `messages` or precede
  an `assistant` turn;
- the last non-`system` message is a `user` turn (no assistant prefill).

A `tool_use` naming a tool that is no longer in `tools` is accepted, as in the
Anthropic API (Claude Code drops the tools of a disconnected MCP server while
earlier turns still name them).

### Response fields

| Field | Value |
| --- | --- |
| `content` | A `text` block when the model wrote text (always one when it called no tool, as before; whitespace-only text beside calls is omitted so the turn replays unchanged), then one `tool_use` block per call: `id` (the provider's id, verbatim), `name`, `input` (object; `{}` only if a call cut off at `max_tokens` left it incomplete; a finished call whose arguments are not a JSON object, including `NaN` / `Infinity` numbers, is a 502 instead). |
| `stop_reason` | `tool_use` when the model stopped to call tools, `max_tokens` when it hit the cap (even mid-call), `stop_sequence` when one of your `stop_sequences` cut the text (calls written after it are dropped), otherwise `end_turn`. |
| `usage` | Provider-reported `input_tokens` / `output_tokens`. |
| `nexus` | Routing strategy, rationale (including skipped non-tool-capable models), cost, latency, request id. |

Ids are the provider's own (`toolu_...` from Claude, `call_...` from GPT-6.x,
Kimi's `get_weather:0`) or, for Gemini and the mock provider, stable
`call_<24 hex>` ids derived from the request. A Gemini id can end with
`__thought__<signature>`: Gemini 3 and later reject a replayed call without its
thought signature, so nexus carries it in the id (LiteLLM's format) and restores
it on the next turn. **Echo every id unchanged.**

## Streaming

With `"stream": true`, a request that offers tools or replays tool blocks is
answered from **one non-streaming provider call** (as streamed tool calling on
`/v1/chat/completions` is): nexus waits for the complete answer, then sends
Anthropic's event sequence:

1. `message_start` (the routed `model`, `content: []`, provider-reported
   `input_tokens`, `output_tokens: 0`);
2. per content block, in order (text first, at index 0, then each `tool_use`):
   `content_block_start` (a `tool_use` block starts with `"input": {}`),
   `content_block_delta` events (one `text_delta` with the whole text, or
   `input_json_delta` events whose `partial_json` fragments of at most 64
   characters concatenate to the input's JSON and never split an escape
   sequence), and `content_block_stop`; one `ping` follows the first
   `content_block_start`;
3. `message_delta` (`stop_reason`, `stop_sequence`, provider-reported `usage`,
   and the `nexus` block), then `message_stop`.

Real output of the quickstart request with `"stream": true` (`curl -sN`):

```text
event: message_start
data: {"type": "message_start", "message": {"id": "msg_ef8f5db1223d40de91796299a1497655", "type": "message", "role": "assistant", "model": "gpt-6.2-sol", "content": [], "stop_reason": null, "stop_sequence": null, "usage": {"input_tokens": 63, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}}}

event: content_block_start
data: {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "call_d8beb1ed7ce23e236e8edb06", "name": "get_weather", "input": {}}}

event: ping
data: {"type": "ping"}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{\"city\": \"Paris\", \"unit\": \"celsius\"}"}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 0}

event: message_delta
data: {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": null}, "usage": {"input_tokens": 63, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 16}, "nexus": {"routing_strategy": "rule-based", "rationale": "explicit compatible model request honored", "cost_usd": 7.9e-05, "latency_ms": 0.1960420049726963, "request_id": "3f80e55c1e3e4bbd89c8501588d0202b"}}

event: message_stop
data: {"type": "message_stop"}
```

Why synthesized: provider tool streams differ widely (OpenAI Responses
`function_call_arguments.delta`, Anthropic `input_json_delta`, Gemini whole
`functionCall` parts), and a call is only useful once its input is complete.
Consequences:

- the first byte arrives when the provider has finished, so Claude Code shows a
  tool turn at once instead of token by token;
- Claude Code aborts a request after about **5 minutes** without a byte through a
  custom `ANTHROPIC_BASE_URL` (its body idle timeout counts the wait for
  response headers). For long generations (writing a large file with a slow
  model), raise `CLAUDE_STREAM_IDLE_TIMEOUT_MS` (up to 30 minutes on current
  versions) or set `API_FORCE_IDLE_TIMEOUT=0`, and keep `API_TIMEOUT_MS` above
  the longest turn you expect;
- routing errors are **HTTP errors before any event** (for example 400
  `tool_calling_unsupported`, 402, 429, 503), never an `error` event inside a
  200 stream; spend, audit, fallbacks, and budgets work exactly as for
  non-streaming requests.

Requests without tools and without tool blocks keep streaming provider chunks
as they arrive (see the [Anthropic Messages API guide](ANTHROPIC_MESSAGES_API_GUIDE.md#streaming)).

## Errors

Every error is an Anthropic envelope,
`{"type": "error", "error": {"type": "invalid_request_error", "message": "<field>: ..."}}`,
whose message starts with the offending field and names indices, ids, and tool
names, never tool inputs or results.

| HTTP / `error.type` | When |
| --- | --- |
| 400 `invalid_request_error` | Invalid tool definitions or `tool_choice`, server tools, tool blocks that do not pair up, misplaced `system` messages, `max_tokens` below 16 on a tool request, or **no tool-capable model** in the routing decision (`no model in the routing decision supports tool calling: ...`; nothing is dispatched). |
| 402 `billing_error` | The per-user budget guardrail or the virtual key's budget refused every candidate. |
| 403 `permission_error` | The virtual key may not use the requested (or mapped) model. |
| 429 `rate_limit_error` | Per-key router rate limit, virtual-key RPM, or `X-Tenant-Id` bucket. |
| 500 `api_error` | Gateway errors, including a `NEXUS_MESSAGES_MODEL_MAP` target outside the catalog. |
| 502 `api_error` | The model finished a tool call whose arguments are not a JSON object, `NaN` and `Infinity` included (`the routed model returned a tool call (number 1 of 2) whose arguments are not a JSON object ...`); nexus never turns it into a `tool_use` with other input, does not cache it, ignores such an entry that `/v1/chat/completions` cached under the same key, and a retry routes again. |
| 503 `overloaded_error` | Every provider attempt failed. |

Real error bodies (mock providers):

```text
{"type":"error","error":{"type":"invalid_request_error","message":"messages.1.content.0: unexpected `tool_use_id` found in `tool_result` blocks: call_d8beb1ed7ce23e236e8edb06. Each `tool_result` block must have a corresponding `tool_use` block in the previous message."}}
{"type":"error","error":{"type":"invalid_request_error","message":"messages.1: `tool_use` ids were found without `tool_result` blocks immediately after: toolu_1. Each `tool_use` block must have a corresponding `tool_result` block in the next message."}}
{"type":"error","error":{"type":"invalid_request_error","message":"tool_choice.name: tool 'get_time' is not defined in `tools`."}}
{"type":"error","error":{"type":"invalid_request_error","message":"tools.0.type: Input tag 'web_search_20250305' found using 'type' does not match any of the expected tags: 'custom'. 'web_search_20250305' is an Anthropic server tool (web search); nexus /v1/messages routes client tools only, so server tools (web search, web fetch, code execution, computer use, bash, text editor, memory, tool search, MCP toolsets) are not supported."}}
```

Other validation messages start like this:

```text
tools.0.name: String should match pattern '^[a-zA-Z0-9_-]{1,64}$'
tools.0.input_schema.type: Input should be 'object'
tools: Tool names must be unique; duplicated: get_weather.
tool_choice.type: 'any' requires at least one tool in `tools`; send tools or drop `tool_choice`.
messages.1.content.0: requests which include `tool_use` or `tool_result` blocks must define tools.
messages.2.content.1: `tool_result` blocks must come before any other content in a user message.
messages.3.content.0.id: `tool_use` ids must be unique; 'toolu_1' repeats.
messages.2.role: a mid-conversation `system` message must immediately follow a `user` turn and either end `messages` or be followed by an `assistant` turn.
max_tokens: requests that use tools need at least 16 output tokens (the OpenAI Responses API minimum, applied to every provider); got 15.
```


## How tool use interacts with other nexus features

| Feature | Behavior on `/v1/messages` tool requests |
| --- | --- |
| Routing strategies, fallbacks, circuit breakers | Unchanged, restricted to tool-capable attempts: models whose capability data lacks `tools` are skipped and named in `nexus.rationale` ([capability-aware routing](TOOL_CALLING_GUIDE.md#capability-aware-routing)). A fallback can continue a conversation another provider started. |
| Virtual keys | Model allowlist (checked against the requested or mapped model), budget window (402), RPM limit (429), expiry and revocation (401), exactly as on the other endpoints. |
| Per-user budgets, spend ledger | `metadata.user_id` is the budget subject, as before (Claude Code sends a per-session id there, so per-user budgets apply per session; use virtual-key budgets for per-developer limits). The pre-dispatch estimate counts tool definitions and earlier calls. |
| `Idempotency-Key` | Replays the stored `message`, `tool_use` blocks included; ignored for streams. |
| Response cache | Keys include tools, `tool_choice`, `disable_parallel_tool_use`, `tool_use` blocks, and `tool_result` contents, so a turn is never replayed for another tool set or result. The cache is shared with `/v1/chat/completions`; an entry Messages cannot render (a call with undecodable arguments) is a miss. |
| Audit log | `tool_count` (tools offered) and `tool_call_names` (tools the model called), never inputs or results. Lines of tool-free requests are unchanged. |
| Logs | `routing_response` adds `tools_offered` and `tool_calls` (names). |
| Feedback loop | `nexus.request_id` of a tool turn can be rated on `POST /v1/feedback` like any request. |
| PII scrubbing (`NEXUS_ENABLE_PII_SCRUBBING`) | Scrubs replayed tool inputs and tool results leaf by leaf before dispatch, `is_error` results included (the `Error: ` prefix is kept, the rest is scrubbed as JSON). A result with several text blocks is joined and scrubbed as text: the email pattern catches `\u0040`-escaped addresses there, but other JSON escapes in text are not decoded (see [SAFETY.md](../../SAFETY.md#pii-scrubbing)). |
| `POST /v1/messages/count_tokens` | Validates tools like `/v1/messages`, applies `NEXUS_MESSAGES_MODEL_MAP` for the key check, and counts tool definitions and replayed calls. |

Real audit line of the streamed quickstart turn (mock providers):

```json
{"request_id":"3f80e55c1e3e4bbd89c8501588d0202b","chosen_model":"gpt-6.2-sol","provider":"openai","routing_strategy":"rule-based","rationale":"explicit compatible model request honored","latency_ms":0.1960420049726963,"token_cost":0.000079,"input_tokens":63,"output_tokens":16,"state":"RESPONDED","api_key_id":"key_534c5604f303b8a9","tenant_id":null,"domain":"general","tool_count":1,"tool_call_names":["get_weather"]}
```

## Configuration

| Setting | Default | Effect |
| --- | --- | --- |
| `NEXUS_MESSAGES_MODEL_MAP` | `{}` | JSON object mapping `/v1/messages` model ids to catalog models, for example `{"claude-opus-5-5": "gpt-6.2-sol", "claude-haiku-5-5": "gemini-3.8-flash"}`. Up to 64 entries; non-empty ids; no chains. |
| `NEXUS_AUTH_MODE`, `NEXUS_MASTER_KEY` | `open` | `virtual_keys` admits only issued keys ([Virtual keys guide](VIRTUAL_KEYS_GUIDE.md)). |
| `NEXUS_DEFAULT_STRATEGY` | `rule-based` | Strategy when `X-Router-Strategy` is absent; the tool gate applies to every strategy. |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `MOONSHOT_API_KEY` | unset | Providers the router can use. |
| `REQUEST_TIMEOUT_SECONDS` | `30` | Provider timeout, also for the single call behind a streamed tool turn; raise it for long Claude Code turns. |

Claude Code side (its [environment variables](https://code.claude.com/docs/en/env-vars)):
`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` (or `ANTHROPIC_API_KEY`, sent as
`x-api-key`), `CLAUDE_CODE_DISABLE_THINKING=1`,
`CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`, optionally `ANTHROPIC_MODEL` /
`ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL`, `ANTHROPIC_CUSTOM_HEADERS`, and
`CLAUDE_STREAM_IDLE_TIMEOUT_MS`.

## Safety

- **Nexus never executes tools.** Claude Code (or your client) runs every tool
  and decides what needs your approval; nexus only forwards definitions, calls,
  and results.
- **Tool inputs and results never reach logs or the audit trail.** Only tool
  counts and called tool names are recorded; error messages name indices, ids,
  and tool names. File contents Claude Code sends in `tool_result` blocks and
  shell commands in `tool_use` inputs therefore stay out of nexus's records.
- **They do reach the routed provider.** Choose which providers may see your
  code with virtual-key model allowlists, `NEXUS_MESSAGES_MODEL_MAP`, or the
  providers you configure; enable `NEXUS_ENABLE_PII_SCRUBBING` to scrub
  replayed inputs and results.
- **Treat `tool_use` as untrusted model output.** Keep Claude Code's permission
  prompts on for side-effecting tools; a prompt-injected file can make any model
  request a harmful call.
- **No server-side execution.** Server tools (web search, code execution,
  computer use, MCP toolsets) are refused, so a request never makes nexus or a
  provider run code or browse on your behalf.
- **Mid-conversation system messages carry operator authority.** Nexus forwards
  them as system instructions; keep tool output and documents in `tool_result`
  blocks, as Anthropic advises.

See [SAFETY.md](../../SAFETY.md#tool-calling) for the gateway-wide policy.

## Limitations and roadmap

- **Synthesized streaming** for tool turns (one provider call, then the event
  sequence). *Roadmap:* incremental `input_json_delta` per provider, and keep-alive
  `ping` events while the provider call runs.
- **No extended thinking, no prompt-cache forwarding, no images or PDFs, no
  server tools** (web search, code execution, computer use, bash and text editor
  server tools, MCP toolsets), no strict tool use, tool search, input examples,
  or programmatic tool calling, and no mid-conversation tool changes
  (`tool_addition` / `tool_removal`). Each is a 400 naming the field (except
  `cache_control`, accepted and ignored).
- **`is_error` is carried as an `Error: ` prefix** on the result text: the
  router's tool-result format (OpenAI's) has no error flag.
- **Mid-conversation `system` messages keep their position only on OpenAI and
  Kimi.** The Anthropic and Gemini adapters (shared with `/v1/chat/completions`)
  append them to the system instruction, so there they also apply to earlier
  turns. *Roadmap:* forward them in place to Claude models that accept them.
- **Text and tool calls are not interleaved.** The router's answer format holds
  the text and the calls separately, so a turn renders as text first, then the
  calls; a stop sequence in the text drops all calls of the answer (in the usual
  text-first order a provider stopping there would never have written them).
- **Beta-only request fields are rejected**, so the Anthropic SDK's beta
  `client.beta.messages.tool_runner` (which sends a beta-only `thread` field) is
  not supported; `client.messages.create` / `stream` loops are.
- **`count_tokens` is an estimate**, and `usage` has no cache counters.
- **No Anthropic rate-limit headers** (`anthropic-ratelimit-unified-*`,
  `retry-after`) on 429s.
- *Roadmap:* function tools on `POST /v1/responses` through the same shared path.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `thinking: extended thinking is not supported by nexus /v1/messages` | Set `CLAUDE_CODE_DISABLE_THINKING=1`. |
| `context_management: Extra inputs are not permitted`, `output_config.format: ...`, `tools.N.defer_loading: ...` | Set `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`. |
| 403 `This API key may not use model 'claude-opus-5-5'` | The key's allowlist lacks Claude Code's default model. Map it (`NEXUS_MESSAGES_MODEL_MAP`) or set `ANTHROPIC_MODEL` / `ANTHROPIC_DEFAULT_*_MODEL` to allowed models. |
| Turns are served by another model than the one mapped or requested | The routing strategy decided (see `nexus.rationale`; `rule-based` sends short realtime prompts to Gemini 3.8 Flash and complex code prompts to GPT-6.2 Astra first). Restrict the key's allowlist to pin models. |
| 400 `no model in the routing decision supports tool calling` | No candidate lists the `tools` capability; check `nexus.capabilities` in `GET /v1/models` or use another strategy. |
| 400 `tool_use ids were found without tool_result blocks immediately after` | Answer every `tool_use` of a turn in the very next user message. |
| 400 `unexpected tool_use_id found in tool_result blocks` | Echo the ids of the **previous** assistant turn exactly; do not rewrite them. |
| WebSearch fails inside Claude Code | It is an Anthropic server tool; nexus refuses server tools. |
| Claude Code reports a timeout on a long turn | Synthesized streaming sends nothing until the provider answers; raise `CLAUDE_STREAM_IDLE_TIMEOUT_MS` and `REQUEST_TIMEOUT_SECONDS`. |
| `500 NEXUS_MESSAGES_MODEL_MAP maps ...` | A map target is not a catalog model; fix the setting (`GET /v1/models` lists the catalog). |
| A Gemini error about a missing thought signature | A client rewrote a tool id; echo ids unchanged. |

## FAQ

**Does nexus run Claude Code's tools?** No. Claude Code runs them locally;
nexus routes model turns.

**Can a Claude Code session span providers?** Yes. Each turn is routed on its
own; a GPT-6.2 Sol turn can follow a Claude Opus 5.5 turn, and ids are
translated per provider.

**Does `model` pin the provider?** It is a routing hint, as on every nexus
endpoint; `message.model` and `nexus.rationale` say what ran and why. Use
`NEXUS_MESSAGES_MODEL_MAP`, the Claude Code model variables, and virtual-key
allowlists to steer it.

**Why reject thinking and server tools instead of dropping them?** Dropping
them would silently change what the model does; a 400 naming the field, plus
Claude Code's documented switches, keeps the behavior explicit.

**Is the official Anthropic SDK required?** No. Any HTTP client works; the
tests drive the loop with plain httpx.

## How the demo was recorded

The GIF at the top is the real transcript of
[`scripts/messages_tool_use_demo.py`](../../scripts/messages_tool_use_demo.py)
against a live gateway with mock providers (no API keys, no network):

```bash
NEXUS_MESSAGES_MODEL_MAP='{"claude-opus-5-5": "gpt-6.2-sol"}' \
  PYTHONPATH=src python scripts/serve_mock.py --port 8794 &
PYTHONPATH=src python scripts/messages_tool_use_demo.py --base-url http://127.0.0.1:8794 \
  --gif assets/demo/messages-tool-use.gif
kill %1
```

The script calls `/v1/messages?beta=true` with `x-api-key` and
`anthropic-version` like Claude Code, offers `get_weather` under Claude Code's
default model id (served by GPT-6.2 Sol through the map), runs its own
`get_weather`, sends the `tool_result`, gets the final answer, streams the
first turn again to show the `tool_use` events, compares `count_tokens` with and
without the tool, and shows the 400s for an orphan `tool_result` and a server
tool. `--gif` renders the printed transcript with the shared demo-GIF helpers
([`scripts/create_demo_gif.py`](../../scripts/create_demo_gif.py),
[`scripts/feedback_loop_demo.py`](../../scripts/feedback_loop_demo.py)). The
server writes its audit log, spend ledger, and idempotency and feedback stores
to the default `migrations/` paths (git-ignored); set `NEXUS_AUDIT_LOG_PATH`,
`NEXUS_SPEND_LEDGER_PATH`, `NEXUS_IDEMPOTENCY_PATH`, and `NEXUS_FEEDBACK_PATH`
to keep them elsewhere.

## Tests

Offline (mock and fake HTTP providers, no API keys):

```bash
python -m pytest tests/test_anthropic_messages_tools.py \
  tests/test_anthropic_messages_tools_providers.py tests/test_anthropic_messages_api.py -q
```

- [`tests/test_anthropic_messages_tools.py`](../../tests/test_anthropic_messages_tools.py):
  every validation error above; the round trip with parallel calls and an
  `is_error` result; `tool_choice` `auto` / `any` / `tool` / `none` and
  `disable_parallel_tool_use`; SDK-replayed fields; mid-conversation `system`
  messages; stop sequences and `max_tokens` with calls; the streamed event
  sequence and `partial_json` re-assembly (escape-safe fragments); the capability
  gate and HTTP errors on streams; explicit model ids; virtual-key allowlists,
  budgets (402), and rate limits (429) on tool requests; idempotent replays and
  cache keys; a multi-turn agent loop over plain httpx with spend, audit, logs,
  and feedback checked; `count_tokens` with tools; and `NEXUS_MESSAGES_MODEL_MAP`.
- [`tests/test_anthropic_messages_tools_providers.py`](../../tests/test_anthropic_messages_tools_providers.py):
  the two-turn loop through the real OpenAI (Responses API), Anthropic, Gemini
  (thought signature carried in the id), and Kimi adapters with fake HTTP
  answers in each provider's format.
