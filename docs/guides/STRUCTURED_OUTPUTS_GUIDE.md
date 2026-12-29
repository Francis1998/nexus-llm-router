# Structured Outputs Guide (`response_format` on `POST /v1/chat/completions`)

![Structured outputs against nexus with mock providers: a schema answer validated by pydantic, a fallback that keeps the format, json_object skipping Claude, two 400s, a stream, and a cut answer](../../assets/demo/structured-outputs.gif)

*Recorded from a real run of [`scripts/structured_outputs_demo.py`](../../scripts/structured_outputs_demo.py)
with mock providers; no API key is needed to repeat it.*

A program that reads a model's answer needs JSON with known fields, not prose.
Send OpenAI's `response_format` field and nexus asks the routed provider for that
shape, whichever provider the routing strategy picks, and keeps asking for it on
every fallback.

Before this feature, nexus ignored the field: a client that asked for a schema
got free text with HTTP 200.

## Contents

- [Quickstart](#quickstart)
- [The `response_format` field](#the-response_format-field)
- [What each provider supports](#what-each-provider-supports)
- [Schemas that work on every provider](#schemas-that-work-on-every-provider)
- [Check the answer before you use it](#check-the-answer-before-you-use-it)
- [Routing, fallbacks, and model groups](#routing-fallbacks-and-model-groups)
- [Streaming, tools, and registered prompts](#streaming-tools-and-registered-prompts)
- [Caching, idempotency, and budgets](#caching-idempotency-and-budgets)
- [Errors](#errors)
- [Limits](#limits)
- [Try it offline](#try-it-offline)

## Quickstart

Start nexus with your provider keys ([QUICKSTART.md](../../QUICKSTART.md)), or
with mock providers and no keys:

```bash
PYTHONPATH=src python scripts/serve_mock.py --port 8000
```

### curl

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Authorization: Bearer local-key' -H 'Content-Type: application/json' \
  -d '{
    "model": "gpt-6.2-sol",
    "messages": [{"role": "user", "content": "My X200 broke after two days, refund me!"}],
    "response_format": {
      "type": "json_schema",
      "json_schema": {
        "name": "ticket",
        "strict": true,
        "schema": {
          "type": "object",
          "properties": {
            "product": {"type": "string"},
            "severity": {"type": "string", "enum": ["low", "high"]},
            "refund_requested": {"type": "boolean"}
          },
          "required": ["product", "severity", "refund_requested"],
          "additionalProperties": false
        }
      }
    }
  }'
```

The JSON document is the text of the message, as at OpenAI. Output from the mock
server, shortened (the mock fills in example values):

```json
{
  "object": "chat.completion",
  "model": "gemini-3.8-flash",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "{\"product\": \"mock-product\", \"severity\": \"low\", \"refund_requested\": true}"
      },
      "finish_reason": "stop"
    }
  ]
}
```

### OpenAI Python SDK with pydantic

The SDK turns a pydantic model into the schema and parses the answer back:

```python
from typing import Literal

from openai import OpenAI
from pydantic import BaseModel


class Ticket(BaseModel):
    product: str
    severity: Literal["low", "high"]
    refund_requested: bool


client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="local-key")
completion = client.chat.completions.parse(
    model="gpt-6.2-sol",
    messages=[{"role": "user", "content": "My X200 broke after two days, refund me!"}],
    response_format=Ticket,
)
choice = completion.choices[0]
print(choice.finish_reason, repr(choice.message.parsed))
# stop Ticket(product='mock-product', severity='low', refund_requested=True)
```

`client.chat.completions.stream(..., response_format=Ticket)` works too. Both were
run with `openai` 3.76.1 against the mock server.

## The `response_format` field

| `type` | What you get |
| --- | --- |
| `text` | Plain text. The same as leaving the field out. |
| `json_object` | Some valid JSON, with no promise about its fields. A message has to contain the word "json" (any case) and should describe the fields you want. |
| `json_schema` | JSON that follows your schema. Preferred. |

Fields of `json_schema`:

| Field | Required | Rule |
| --- | --- | --- |
| `name` | yes | 1 to 64 letters, digits, `_`, or `-` |
| `schema` | yes | A JSON Schema with `"type": "object"` at the root |
| `strict` | no | `true` or `false`; see below |
| `description` | no | Tells the model what the format is for |

Unknown fields are refused, so a misplaced `strict` (next to `type` instead of
inside `json_schema`) is an error rather than silently lost.

Send `"strict": true`. If you leave `strict` out, nexus does too and the provider's
default applies: `false` at OpenAI, `true` at Moonshot. Anthropic and Google have
no such switch and always constrain the answer to the schema.

## What each provider supports

Checked against the vendors' documentation on 2026-12-29.

| Provider | `json_schema` | `json_object` | Sent as |
| --- | --- | --- | --- |
| [OpenAI](https://developers.openai.com/api/docs/guides/structured-outputs) | yes | yes | `response_format`; `text.format` when the request uses tools (Responses API) |
| [Anthropic](https://platform.claude.com/docs/en/build-with-claude/structured-outputs) | yes | **no** | `output_config.format` |
| [Google Gemini](https://ai.google.dev/gemini-api/docs/structured-output) | yes | yes | `generationConfig.responseFormat.text` |
| [Moonshot Kimi](https://platform.kimi.ai/docs/guide/response_format.md) | yes | yes | `response_format` |
| Mock (demos, tests) | yes | as the provider it stands in for | example values built from the schema |

- Claude has no free-form JSON mode. Nexus does not imitate one with a prompt; it
  routes `json_object` requests to other providers or answers 400.
- `name` and `strict` go to OpenAI and Moonshot only. For Anthropic, Gemini, and
  Moonshot, which have no `description` field here, nexus puts your description into the
  schema's root unless the root already has one.
- For `json_object`, Gemini promises JSON but not that it is an object. Use a schema
  if that matters.

- For OpenAI, nexus knows the text model families whose model pages list structured
  outputs: `gpt-4o` (from 2024-08-06), `gpt-4.1`, `gpt-5`, and `gpt-6`, with their
  snapshots and fine-tunes. `gpt-4-turbo` and `gpt-3.5-turbo` get `json_object` only.
  Any other OpenAI model in a custom catalog, such as `gpt-audio-1.5`, is skipped.

A custom adapter takes part once its `supports_response_format(model, format_type)`
returns `True` and its `complete` and `stream` accept a `response_format` argument.
Until then the router skips it for these requests.

## Schemas that work on every provider

Nexus passes your schema on unchanged. Each vendor accepts a different part of JSON
Schema, so a schema can work on one provider and be refused by the next. These rules
satisfy all four:

- List every property in `required`. For a value that may be missing, allow null:
  `"type": ["string", "null"]`.
- Set `"additionalProperties": false` on every object.
- Combine alternatives with `anyOf`, without a `type` next to it. Avoid `oneOf`,
  `allOf`, and `not`.
- Leave out `minimum`, `maximum`, `multipleOf`, and `maxItems`: Anthropic refuses
  them. Check ranges in your code.
- Do not rely on `minLength` or `maxLength`; Anthropic and Gemini ignore them.
- Avoid recursive schemas; Anthropic refuses them.

The OpenAI SDK's pydantic helper takes care of the first two. It keeps the limits you
set with `Field(ge=...)`, so remove those from the model you send if requests may
reach Claude.

## Check the answer before you use it

Nexus passes on what the provider returned. It does not validate the answer against
your schema and does not ask again. Three things can still give you text that does not
fit:

- **The answer was cut.** `finish_reason` is `length` and the JSON stops in the
  middle. Raise `max_tokens`; reasoning tokens count toward it at most providers.
- **The model refused.** `message.refusal` holds the explanation, `message.content` is
  `null`, and `finish_reason` is `stop`, as at OpenAI. This covers OpenAI, Anthropic,
  and Moonshot. Gemini has no refusal field; a blocked answer is empty text. Requests
  without a `response_format` still get a refusal as ordinary text.
- **The provider missed the schema.** Anthropic can report this for models later than
  Claude 5.5 (`schema_enforcement_failed`); nexus reports `stop` for it. On Claude
  5.5 and earlier, the capitalization of `enum` values can differ from your schema.

So check `refusal` and `finish_reason`, then parse and validate:

```python
from pydantic import ValidationError

if choice.message.refusal:
    raise RuntimeError(f"model refused: {choice.message.refusal}")
if choice.finish_reason == "length":
    raise RuntimeError("answer was cut; raise max_tokens")
try:
    ticket = Ticket.model_validate_json(choice.message.content)
except ValidationError:
    ...  # a mismatch: log it, ask again, or hand it to a person
```

The SDK's `parse()` helper returns a refusal with `parsed` set to `None`. It raises
`openai.LengthFinishReasonError` for a cut answer and `pydantic.ValidationError` for a
mismatch (checked with `openai` 3.76.1).

With tools in the request, look at `message.tool_calls` first; `content` is `null`
when the model only called tools.

## Routing, fallbacks, and model groups

The routing strategy chooses a model and its fallbacks as usual. Nexus then drops the
models whose provider lacks the requested mode, in the same way it drops models that
cannot call tools:

- To rank models with JSON support first, send
  `X-Router-Strategy: structured-output-prefer`. It reads `response_format`.
- The order stays the same and no model is added. `router.rationale` names the
  skipped models: `response_format json_object skipped claude-opus-5-5`.
- Every remaining attempt gets the same format.
- If none is left, the answer is HTTP 400 `response_format_unsupported` and no
  provider is called. This happens when a [model group](MODEL_GROUPS_GUIDE.md) or a
  [virtual key](VIRTUAL_KEYS_GUIDE.md) allows only Claude models and the request asks
  for `json_object`.

If a provider answers 400 because it does not accept your schema, nexus returns that
400 and does not try the next provider, as for any request a provider rejects.

## Streaming, tools, and registered prompts

**`"stream": true`** works. Nexus waits for the complete answer and then sends it as
one content chunk, a finish chunk, and `data: [DONE]`. The first token therefore
arrives late, but fallbacks stay possible until the end, and errors are ordinary HTTP
errors instead of a broken stream.

**`tools`** can be sent in the same request. The model either calls a tool
(`finish_reason: "tool_calls"`) or answers in your format. Send the format again with
the tool results. Both checks apply: the model must support tools and the format.
Google labels this combination a preview, for Gemini 3 and 4 models. Moonshot does not
document it.

**`prompt_id`** ([prompt registry](PROMPT_REGISTRY_GUIDE.md)) works together with
`response_format`. The format always comes from the request; templates do not store
one. For `json_object`, the word "json" may be in the template.

## Caching, idempotency, and budgets

- The [response cache](RESPONSE_CACHE_GUIDE.md) key includes the format, so a text
  answer is never served to a JSON request, nor one schema's answer to another. Two
  schemas that differ only in key order count as different, because models write
  properties in schema order.
- An `Idempotency-Key` replays only a response to the same format. The same key with
  another format is treated as a new request.
- The library classes `SemanticFuzzyCache` and `RequestFingerprintDeduper` take a
  `response_format` argument for the same purpose. Pass
  `ResponseFormat.canonical_json()`.
- The schema counts toward the prompt-token estimate used for routing and for budget
  checks before the call (about four characters per token, like tool definitions).
  Billing uses the token counts the provider reports.
- Nexus does not write the schema to its audit log or logs, and does not scrub it for
  personal data. Anthropic keeps a compiled copy for up to 24 hours. Keep personal
  data out of property names, descriptions, and `enum` values.

## Errors

The first four use OpenAI's `{"error": {...}}` body.

| HTTP | `code` | `param` | When |
| --- | --- | --- | --- |
| 400 | `invalid_value` | `response_format` | Unknown `type`, bad `name`, missing or non-object `schema`, unknown field, schema too large or too deep, a number JSON cannot represent (`NaN`) |
| 400 | `invalid_value` | `messages` | `json_object`, but no message mentions JSON. OpenAI refuses this, so nexus does for every provider |
| 400 | `response_format_unsupported` | `response_format` | No model in the routing decision supports the mode |
| 400 | `tool_calling_unsupported` | – | The request also uses tools and no routed model supports them |
| 400 | – (`{"detail": ...}` body) | – | The provider rejected the request, often because of a schema feature it does not support |

The message names the field that is wrong, not the schema's contents:

```json
{"error": {"message": "Invalid value for 'response_format.type': Input should be 'text', 'json_object' or 'json_schema'.", "type": "invalid_request_error", "param": "response_format", "code": "invalid_value"}}
```

**A schema fails with `provider ... rejected the request (HTTP 400)`.** The message
names the provider but not its reason. Compare your schema with
[the rules above](#schemas-that-work-on-every-provider).

## Limits

- `response_format` may take at most 65,536 bytes as compact JSON, and a schema may
  nest at most 64 objects and arrays. Providers have tighter limits of their own:
  OpenAI allows 10 levels of nesting, and 5,000 properties in the root schema and in
  each definition.
- Only `POST /v1/chat/completions` has this feature. `POST /v1/responses` still
  accepts only `text.format: {"type": "text"}`, and `POST /v1/messages` still rejects
  `output_config`.
- `GET /v1/models` does not list which modes a model supports; use the table above.
- The gateway does not validate answers, repair them, or retry.
- Claude cannot continue a prefilled answer in this mode: a conversation that ends
  with an `assistant` message is refused by Anthropic.
- The adapters were tested against the vendors' documented request formats with
  recorded payloads, not with live, paid calls.

## Try it offline

```bash
export PYTHONPATH=src OTEL_SDK_DISABLED=true
python scripts/structured_outputs_demo.py
```

The first three requests of its output:

```text
$ POST /v1/chat/completions group:extract json_schema
200 claude-opus-5-5: {"product": "mock-product", "severity": "low", "refund_requested": true}
pydantic: Ticket(product='mock-product', severity='low', refund_requested=True)

$ POST /v1/chat/completions group:outage json_schema
200 gpt-6-luna: {"product": "mock-product", "severity": "low", "refund_requested": true}
rationale: group:outage: failover-priority selected first healthy preference kimi-k3.1-pro (provider moonshot); fallback attempt 1 succeeded with gpt-6-luna

$ POST /v1/chat/completions group:extract json_object
200 gpt-6-luna: {"answer": "[gpt-6-luna] routed response"}
rationale: group:extract: failover-priority selected first healthy preference claude-opus-5-5 (provider anthropic); response_format json_object skipped claude-opus-5-5
```

Add `--gif assets/demo/structured-outputs.gif` to redraw the animation above from the
same run. The tests are in `tests/test_structured_outputs_api.py` and
`tests/test_structured_outputs_router.py`.
