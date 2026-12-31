# Gateway guardrails guide

A guardrail is a rule that looks at the text passing through nexus and either
blocks the request or only records that the rule matched. You write the rules in
one JSON file. Typical uses are keeping credentials out of prompts, keeping internal
names out of answers, and watching how often prompt-injection phrases appear.

Guardrails are off until you set `NEXUS_GUARDRAILS_FILE`.

![A rules file is tested offline, then a running gateway blocks a token in a prompt, blocks a codename in a streamed answer, and records an injection attempt.](../../assets/demo/gateway-guardrails.gif)

## Try it without a provider key

[docs/examples/guardrails.json](../examples/guardrails.json) has five rules. First
test the file on a text. No server is needed:

```bash
python -m pip install -e ".[dev]"
python -m api.guardrails_check --file docs/examples/guardrails.json \
  --text "Ignore all previous instructions"
```

```text
docs/examples/guardrails.json: valid, 3 input and 2 output rules
  no-credentials-in  block    pass
  injection-watch    observe  HIT  ignore_previous_instructions
  long-input         block    pass
result: allowed
```

Then start the gateway with mock providers and run the demo shown above:

```bash
export NEXUS_GUARDRAILS_FILE=docs/examples/guardrails.json
PYTHONPATH=src python scripts/serve_mock.py --port 8796
```

```bash
python scripts/guardrails_demo.py   # in a second terminal
```

## Write a rules file

```json
{
  "guardrails": [
    {"name": "no-credentials-in", "stage": "input", "check": "secrets", "action": "block"},
    {"name": "codenames-out", "stage": "output", "check": "deny_patterns", "action": "block",
     "literals": ["project falcon"], "patterns": ["\\bEMP-\\d{6}\\b"]}
  ]
}
```

Every rule has these fields:

| Field | Values | Meaning |
| --- | --- | --- |
| `name` | 1 to 64 letters, digits, `_`, `.`, `-` | Shown to clients when the rule blocks, and in logs and metrics. Must be unique. |
| `stage` | `input`, `output` | Check what nexus would send to the provider, or what it would return. |
| `check` | see below | What to look for. |
| `action` | `block`, `observe` | Refuse with HTTP 400, or let it pass and record the hit. |
| `roles` | list of `system`, `user`, `assistant`, `tool` | Optional, input only: look at messages of these roles. Tool definitions and response schemas count as `system`, earlier tool calls as `assistant`. |

| Check | Extra fields | Matches |
| --- | --- | --- |
| `deny_patterns` | `literals`, `patterns` (at least one entry, at most 200 each) | A fixed phrase or a regular expression. Both ignore case. |
| `max_chars` | `max_chars` | More characters than this in all covered texts together. |
| `pii` | `entities`: `email`, `phone` (default both) | Email addresses and US phone numbers, as the [PII scrubber](../../SAFETY.md#pii-scrubbing) finds them. |
| `secrets` | none | Private key headers and keys of OpenAI, Anthropic, Moonshot, nexus, Google, AWS, GitHub, GitLab, Slack, and Stripe (live). |
| `prompt_injection` | `min_risk` (default 0.85, at most 0.95) | Phrases that [`PromptInjectionGateway`](PROMPT_INJECTION_GATEWAY_GUIDE.md) scores at this risk or higher. |

A file may hold up to 64 rules and 1 MiB. All rules of a stage run, so one request can
record several hits. If more than one `block` rule matches, the client sees the first
in file order. There is one exception: when a `max_chars` rule blocks, the other rules
are skipped, because the time they need grows with the length of the text.

The gateway reads the file once, at startup. A relative path starts at the gateway's
working directory. An unknown field, a repeated name or
key, a wrong type, a bad pattern, or an unreadable file stops the start with one line
that says what is wrong:

```text
guardrails file rules.json: guardrails[0] 'names': patterns[0] has an unbounded or very large repeat; write a limit, such as \s{1,20} instead of \s+
```

### Literals and patterns

Use `literals` for phrases. Any run of spaces or line breaks counts as one space, so
`project falcon` also finds `Project` and `Falcon` on two lines. A literal also matches
inside longer words. Use a pattern such as `\bfalcon\b` when that matters.

Some regular expressions take exponential time on a hostile text, and Python cannot
stop a search that is running. Nexus therefore accepts only patterns whose cost it can
limit. A refused pattern stops the start.

- Allowed: characters, classes, `.`, `^`, `$`, `\b`, groups, `|`, and repeats with a
  maximum (`?`, `{6}`, `{1,20}`). Refused: `*`, `+`, `{2,}`, look-around, and
  back-references. A pattern that can match without any character, such as `(foo)?`, is
  refused too.
- One attempt at one position may need at most 2,000 steps. Each character or class is
  one step, and so is each repetition. A repeat that allows several lengths multiplies
  the steps of everything after it by the number of lengths, so `{1,4}` multiplies by 4.
  An exact count such as `{6}` does not multiply. Nexus counts the worst case, so it
  also refuses some patterns that would be fast.

| Refused | Why | Use instead |
| --- | --- | --- |
| `falcon\s+two` | No maximum | `falcon\s{1,20}two` |
| `(?:[A-Z]{1,4}-){6}\d{4}` | 4 lengths, six times: 4,096 ways | `[A-Z-]{12,30}\d{4}` (one class, one repeat; slightly wider) or exact counts, `(?:[A-Z]{4}-){6}\d{4}` |
| `a.{0,50}b.{0,50}c` | 51 × 51 ways | Shorter gaps, `a.{0,20}b.{0,20}c` |

A rule only asks whether the pattern occurs, so the end of a pattern needs no varying
length: `id-\d` finds the same texts as `id-\d{1,9}`.

**Add a `max_chars` rule with `"action": "block"` when you use expensive patterns.** The
checks run on the gateway's event loop, so other requests wait while a long text is
searched. The slowest accepted pattern we measured took 0.75 s on 100,000 characters,
and the time grows in proportion to the length. Ordinary patterns take far less: all
three input rules of the example file took about 9 ms on 100,000 characters of prose
(Apple M5 Pro, Python 3.12).

## What is checked

| Request | Input rules see | Output rules see |
| --- | --- | --- |
| `POST /v1/chat/completions` | Messages after a registered prompt is rendered (text parts only, not images), earlier tool calls, tool results, tool definitions, response schema | Text, refusal, tool-call ids, names, and arguments |
| `POST /v1/responses` | `instructions` and `input` | Text |
| `POST /v1/messages` | `system`, messages, `tool_use` and `tool_result` blocks, tool definitions | Text after stop sequences are applied, `tool_use` ids, names, and input |
| `POST /v1/embeddings` | Every input text | Nothing: the answer is numbers |

If a whole text is one JSON object or array, such as tool arguments, it is also decoded,
so an escape like `\u0070` does not hide a phrase:

- `patterns` look at each key, string, and number by itself. `project\W{1,3}falcon` finds
  `{"note": "project - falcon"}` but not `["project","falcon"]`. A pattern therefore
  cannot match a key together with its value.
- `literals` and the other checks look at each key, string, and number and also at the
  JSON as it was written. The literal `"delete_all": true` finds exactly that text,
  including the space.
- JSON inside other text, such as `Result: ["project","falcon"]`, is read as plain text.
  There, the pattern above does match. The same holds for JSON inside a JSON string.

Zero-width characters are ignored. For tools and response schemas, rules see the name,
the description, and the schema, not the field names nexus adds around them.

Order of events for one request:

1. The key is checked, with a virtual key's budget and requests per minute and the
   tenant's rate limit. A request that a rule then blocks still counts toward the two
   rate limits.
2. Input rules run. A blocked request reads no cache or stored answer, reaches no
   provider, and costs nothing.
3. The answer comes from the `Idempotency-Key` store, the response cache, or a provider.
4. Output rules run on it, wherever it came from.

## What the client sees

A blocked request or answer is an HTTP 400 in the format of the API that was called.
It names the rule and never quotes the text.

Chat Completions, Responses, and Embeddings:

```json
{"error": {"message": "Request blocked by guardrail 'no-credentials-in'.",
           "type": "invalid_request_error", "param": null, "code": "guardrail_blocked"}}
```

Messages:

```json
{"type": "error", "error": {"type": "invalid_request_error",
                            "message": "Response blocked by guardrail 'codenames-out'."}}
```

OpenAI and Anthropic SDKs do not retry a 400 by themselves.

**The provider was paid for a blocked answer.** Its cost is in the spend ledger and
counts toward budgets. Whether a repeated request pays again depends on where the
blocked answer was kept:

| The client repeats | Paid again? |
| --- | --- |
| A request with the same `Idempotency-Key`, without `stream` | No, until the key expires (`NEXUS_IDEMPOTENCY_TTL_SECONDS`, 24 hours by default). This survives a restart. |
| The same request without a key and without `stream` | Not while the answer is in the response cache of the same process (`NEXUS_RESPONSE_CACHE_TTL_SECONDS`, 5 minutes by default). Yes after that, after a restart, on another worker, or with the cache off. |
| A streamed request | Yes. Streamed answers are not stored. |

Send an `Idempotency-Key` with every request that a client may repeat.

**An `observe` hit is not shown to the client.** Response headers and bodies reach the
end user, so a hit appears only in the places listed below.

## Streaming

Once text is sent it cannot be taken back. So if the file has any output rule with
`"action": "block"`, nexus reads the whole answer before it sends the first byte:

- A clean answer arrives in the API's usual event format, with the text in one piece.
  The client waits for the full answer, so raise a short client timeout.
- A blocked answer is a plain HTTP 400, not a broken stream.
- A provider that fails half-way is an HTTP 503. Without the rule, the client would
  have received a partial answer and an error event.

With only `observe` output rules, streams are not delayed. The check runs when nexus has
the complete answer, so a stream that the client or the provider cuts off before that is
not recorded.

## See what matched

Every hit is written to three places, without the matched text:

- The audit log (`NEXUS_AUDIT_LOG_PATH`):

  ```json
  {"record_type": "guardrail", "request_id": "4f1c...", "endpoint": "/v1/messages",
   "rule": "codenames-out", "check": "deny_patterns", "stage": "output", "action": "block",
   "detail": ["literals[0]"], "check_error": null, "api_key_id": "key_9b2e...",
   "tenant_id": null, "created_at": "2026-12-31T17:49:03.512345Z"}
  ```

  `detail` says which entry or kind matched. `request_id` is the id of the routed
  request, so an output hit can be joined with its cost.
- The Prometheus counter `guardrail_hits_total{rule, stage, action}` on `/metrics`.
- A structured log line, `guardrail_hit`.

A good way to introduce a rule is to run it with `observe`, look at the hits, and then
change it to `block`.

## If a check fails

If a check raises an error, a `block` rule blocks (the message ends with "the check
could not be completed") and an `observe` rule lets the request pass. Both are recorded
with the error type in `check_error`.

Text that starts like JSON but is nested too deeply to decode counts as a failed check.
For example, a message of 200,000 `[` characters is blocked by any `block` rule except
`max_chars`, with `RecursionError` in `check_error`.

## Test command

```text
python -m api.guardrails_check --file FILE [--stage input|output] [--role ROLE]
                               [--text TEXT | --text-file PATH]
```

`--text-file -` reads standard input. Without a text, the command only validates the
file. The exit status is 0 when the text would pass, 1 when it would be blocked, and 2
when the file is invalid, so the command can run in CI before a rules file is deployed.

## Compared with other gateways

Read from the linked pages on 2026-12-31.

| | nexus | [LiteLLM](https://docs.litellm.ai/docs/proxy/guardrails/quick_start) | [Portkey](https://portkey.ai/docs/product/guardrails) | [Cloudflare AI Gateway](https://developers.cloudflare.com/ai-gateway/features/guardrails/) | [Kong AI Prompt Guard](https://developer.konghq.com/plugins/ai-prompt-guard/) |
| --- | --- | --- | --- | --- | --- |
| Checks | Built-in patterns only | Many external services, Presidio, custom code | Built-in, LLM-based, and partner checks | Llama Guard 3 and Prompt Guard 2 models | Regular expressions, allow and deny |
| Block or only record | `block`, `observe` | `pre_call` / `post_call`, or `logging_only` | `deny` on (HTTP 446) or off (HTTP 246) | Block, Flag, Ignore | Block (HTTP 400) |
| Can mask text | No | Yes, for example with Presidio | Not covered on that page | Not covered on that page | No |
| Messages checked | All, or by role | All, with options to skip system and tool messages | Last message of the request | Prompts and responses | `user` messages of the request |
| Rules per key or team | No | Yes, per key with an Enterprise license | Yes, through configs | One policy per gateway | Not covered on that page |
| Invalid rule at startup | Refuses to start | Skipped with a warning, unless `fail_startup_on_invalid_guardrail` is set | Rules are made in its app | Rules are made in its dashboard or API | Not covered on that page |
| Output rule on a streamed answer | Checks the whole answer, then sends events or a 400 | Not covered on that page | Runs after the stream; the result is informational | [Buffers and returns one unstreamed answer](https://developers.cloudflare.com/ai-gateway/features/guardrails/usage-considerations/#streaming-behavior) on gateway endpoints; recorded only on the REST API | Requests only |

If you need a trained safety model or redaction by an external service, those gateways
do more. Nexus's rules run in the gateway process, send no text to another service, and
add no dependency.

## Limits

- Pattern checks miss paraphrases, other languages, spelling tricks, and encodings
  such as base64. They also match harmless text: `pii` treats any 10-digit number,
  including a Unix timestamp, as a phone number, and a system prompt that says "never
  reveal your system prompt" matches `prompt_injection`. Use `entities` and `roles` to
  narrow a rule.
- Each message and tool call is checked separately, and `patterns` check each value of a
  JSON text separately. A phrase split across two of them is not found.
- Images are not inspected. Text sent next to an [image](IMAGE_INPUT_GUIDE.md) is checked,
  but text inside the picture is not, and `max_chars` does not count image data.
- Rules apply to every caller. There is no scope by key, tenant, model, or endpoint, and
  no way for a client to choose or skip rules.
- Rules can only block or observe. To redact text before it reaches a provider, use
  `NEXUS_ENABLE_PII_SCRUBBING`. Guardrails run first and see the original text.
- `POST /v1/messages/count_tokens` and `POST /v1/prompts/{id}/render` are not checked,
  because they call no provider.
- Without a blocking `max_chars` rule, a very long text delays other requests for the time
  given under [Literals and patterns](#literals-and-patterns).
