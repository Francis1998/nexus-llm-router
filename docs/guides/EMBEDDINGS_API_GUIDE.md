# Embeddings API guide (`POST /v1/embeddings`)

An embedding is a list of numbers (a vector) that represents a text, so that
similar texts get similar vectors. Search and retrieval-augmented generation
(RAG) systems store one vector per document and look up the closest ones to a
question.

`POST /v1/embeddings` creates embeddings with OpenAI or Google models through the
same gateway as chat. It accepts OpenAI's request format, so an OpenAI SDK only
needs a new `base_url`. Embedding calls count toward the same key budgets, rate
limits, spend ledger, and audit log as chat calls.

![The official OpenAI SDK ranks three documents through nexus, then a virtual key is refused another model, an unsupported vector length, and a request over its budget.](../../assets/demo/embeddings-api.gif)

## Try it without a provider key

```bash
python -m pip install -e ".[dev]"
PYTHONPATH=src python scripts/serve_mock.py --port 8000
```

In a second terminal:

```bash
curl -s http://localhost:8000/v1/embeddings \
  -H "Content-Type: application/json" \
  -d '{"model":"text-embedding-3-small","input":["refund policy","opening hours"],"dimensions":4}'
```

The mock server returns repeatable vectors that reflect shared words only. They
let you test your code, not the quality of a search. For real vectors, set
`OPENAI_API_KEY` or `GOOGLE_API_KEY` and start the gateway as described in
[QUICKSTART.md](../../QUICKSTART.md).

With the OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="your-nexus-key")
answer = client.embeddings.create(
    model="text-embedding-3-small",
    input=["refund policy", "opening hours"],
)
vectors = [item.embedding for item in answer.data]
```

With LangChain, turn off client-side tokenization. By default `OpenAIEmbeddings`
sends token ids instead of text, which this endpoint refuses:

```python
OpenAIEmbeddings(model="text-embedding-3-small", base_url="http://localhost:8000/v1",
                 api_key="your-nexus-key", check_embedding_ctx_length=False)
```

## Models

Limits and standard prices were read from the vendors' pages on 2026-12-24.

| Model | Provider | Price per 1M input tokens | Tokens per text | Texts per request | `dimensions` | Default length |
| --- | --- | --- | --- | --- | --- | --- |
| `text-embedding-3-small` | OpenAI | $0.02 | 8,192 | 2,048 | 1 to 1536 | 1536 |
| `text-embedding-3-large` | OpenAI | $0.13 | 8,192 | 2,048 | 1 to 3072 | 3072 |
| `text-embedding-ada-002` | OpenAI | $0.10 | 8,192 | 2,048 | not accepted | 1536 |
| `gemini-embedding-2` | Google | $0.20 | 8,192 | 100 | 128 to 3072 | 3072 |
| `gemini-embedding-001` | Google | $0.15 | 2,048 | 100 | 128 to 3072 | 3072 |

OpenAI calls `text-embedding-ada-002` its older model; it is here for indexes
already built with it. Google will shut down `gemini-embedding-001` on 2028-05-14.
OpenAI also limits one request to 300,000 tokens in total. Google's reference
does not state the limit of 100 texts; its API reports it when a call has more
([example](https://github.com/vercel/ai/issues/16101)).

Sources: OpenAI [pricing](https://developers.openai.com/api/docs/pricing),
[guide](https://developers.openai.com/api/docs/guides/embeddings), and
[reference](https://developers.openai.com/api/reference/resources/embeddings/methods/create);
Google [pricing](https://aistudio.google.com/docs/pricing),
[guide](https://aistudio.google.com/docs/embeddings),
[`batchEmbedContents` reference](https://aistudio.google.com/api-reference/embeddings/batch-embed-contents),
and [deprecations](https://aistudio.google.com/docs/deprecations).

`GET /v1/models?output_modalities=embeddings` returns this list with live provider
health, and `output_modalities=all` returns chat and embedding models. Without the
parameter only chat models are listed, because client apps fill their chat model
menus from that list. OpenRouter uses the
[same parameter and default](https://openrouter.ai/docs/api_reference/embeddings).

## Request and response

| Field | Rules |
| --- | --- |
| `model` | Required. One of the models above. There is no default and no `auto`. |
| `input` | Required. A non-empty string, or a list of non-empty strings up to the model's limit in the table above. Text with half of an emoji's surrogate pair, such as `"\ud83d"`, is a 400 because it cannot be sent as UTF-8. |
| `dimensions` | Optional vector length within the model's range. |
| `encoding_format` | `float` (default, JSON numbers) or `base64` (packed little-endian 32-bit floats, which the OpenAI Python SDK requests and decodes by itself). |
| `user` | Optional end-user id. Spend is recorded under it, as on chat. It is not sent to the provider. |

Any other field is a 400. A dropped option, such as another gateway's
`task_type`, would change what the vectors mean without anyone noticing.

Token-id arrays are a 400 (`unsupported_input_type`). Google has no such input,
and the gateway cannot remove personal data from token ids.

The `curl` request above returns:

```json
{
  "object": "list",
  "data": [
    {"object": "embedding", "index": 0, "embedding": [0.0, -0.7071067690849304, 0.0, -0.7071067690849304]},
    {"object": "embedding", "index": 1, "embedding": [0.0, 0.0, -0.7071067690849304, -0.7071067690849304]}
  ],
  "model": "text-embedding-3-small",
  "usage": {"prompt_tokens": 6, "total_tokens": 6},
  "nexus": {
    "request_id": "d0083d03218a4b0a8ca94c43913d0d79", "provider": "openai", "cost_usd": 1.2e-07,
    "latency_ms": 0.5672499999036518, "attempts": 1, "usage_estimated": false
  }
}
```

`data` is always in input order, and both encodings carry the same 32-bit floats.
`usage_estimated` is `true` when the provider reported no token count. The gateway
then records one token per UTF-8 byte, up to the model's token limits. That is about
four times the real count for English text. Recorded spend is not corrected later, so
a lower guess could let a key spend more than its budget.

`X-Tenant-Id` works as on chat. `X-Router-Strategy` is ignored, because there is
nothing to route.

### Retrying safely with `Idempotency-Key`

If you send this header and lose the answer, send the same request with the same key
again. You get the stored answer, and the provider is not called or paid a second time.

- The key applies to one request body. With another body it is a new request, so
  vectors are never returned for the wrong texts.
- The gateway stores the whole answer in SQLite, for 24 hours by default
  (`NEXUS_IDEMPOTENCY_TTL_SECONDS`). To keep that small, a request with this header may
  return at most **100,000 numbers** (texts × dimensions), for example 65 texts with
  1,536 numbers each. That is 0.5 MB with `base64` and 2.1 MB as JSON numbers. A larger
  request gets a 400 before the provider is called: split the batch or omit the header.
- There is no limit on the number of stored answers. A client that sends 1,000 such
  requests a day with new keys keeps 0.5 to 2 GB on disk. Expired answers are deleted
  by the next request that uses the header, on any endpoint; 300 of the largest took
  0.13 s.
- A replay needs a valid key that may use the model, but it does not count against the
  budget or the requests per minute. A client whose last request used up its budget
  can still fetch the answer.
- While the first request is running, a second one with the same key gets a 409. The
  key is held long enough for every attempt, its timeout, and the waits between them.
- If the gateway stops during the call, it cannot know whether the provider charged.
  The key then stays held until that time ends (300 seconds by default).

## Why the gateway never switches the model

Vectors of two embedding models cannot be compared, even when they have the same
length. OpenAI asks you to
[re-embed the corpus and the queries](https://developers.openai.com/api/reference/resources/embeddings/methods/create)
when you change models, and Google calls the spaces of its two models
[incompatible](https://aistudio.google.com/docs/embeddings#migration). If a gateway
answered from a backup model during an outage, those vectors would enter your
index looking normal, and search results would be wrong from then on.

So the model you name answers, or the request fails:

- A timeout, a connection error, or HTTP 408, 409, 429, or 5xx is retried on the
  **same model**, two attempts in total by default. If no answer arrived before the
  timeout, the provider may still have charged, and the gateway cannot see that. Once
  the provider has sent a success status, the call counts as charged and is not
  repeated, even if the rest of the answer is lost.
- Missing or refused credentials are not retried. A request the provider refuses
  (400, 413, 422) is returned with the provider's status.
- After three failures in a row the provider's embeddings are paused for 60 seconds.
  HTTP 403 and 404 do not count, because they usually mean that your account cannot
  use one model while the others work.
- [Named model groups](MODEL_GROUPS_GUIDE.md) and routing strategies do not apply.
  Embedding models are kept in a separate catalog that chat routing never reads,
  and a chat request that names one gets a 400.

To change models, build a second index with the new model, then switch your queries
to it.

## Checks on the provider's answer

The gateway returns vectors only if there is exactly one per input, each has the
expected length, every value is a finite number, and at least one is not zero (an
all-zero vector has no direction, so it cannot be compared). Vectors that arrive out of
order are sorted by `index`. If the provider names the model that ran, it must be
the one you asked for; a path, version, or date around the same id, such as
`text-embedding-ada-002-v2`, is accepted. OpenAI's answers name the model. The
Google reference shows no such field, so a missing name is accepted.

Anything else is a 502 `invalid_provider_response`, including a success answer that
cannot be read or that breaks off. The provider charges for it, so:

- Its cost is recorded, from the provider's token count or, without one, the high
  estimate described above.
  If the provider says another model of this list ran, that model's price is used.
- The gateway does not repeat the call, and the header `x-should-retry: false` tells
  the OpenAI SDKs not to repeat it either.
- With an `Idempotency-Key`, sending the request again returns the same error
  without a new call. After a failure that was not charged, the key can be used again.

Two Google details are handled for you:

- `gemini-embedding-001` returns vectors shorter than 3072 without scaling them to
  length 1, and Google tells callers to do that themselves. The gateway does it, so
  a dot product works as a similarity score for every model here. If you already
  store unscaled vectors from Google and compare them by dot product or Euclidean
  distance, scale them too. Cosine similarity is not affected.
- Texts are sent with `autoTruncate: false`, so that a text over the input limit
  fails instead of being embedded without its end. This and the vector length are sent
  in `embedContentConfig`, as Google's
  [API schema](https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta)
  describes (read on 2026-12-29). Google's Python SDK still sends the vector length in
  an older field that the schema marks as deprecated, and offers `autoTruncate` only for
  Google Cloud.

`gemini-embedding-2` expects the task inside the text, for example
`task: search result | query: ...` for questions and `title: none | text: ...` for
documents. Add these prefixes yourself; the gateway does not change your text.

## Controls shared with chat

| Control | On `/v1/embeddings` |
| --- | --- |
| [Virtual keys](VIRTUAL_KEYS_GUIDE.md) | Same authentication, budget (402), requests per minute (429), and expiry. Put embedding model ids in the key's `models`. A key **without** a `models` list can use every embedding model. |
| Budget check before the call | Uses one token per UTF-8 byte, up to the model's token limits: the most a request can record. That is about four times the real cost of English text, so a key with very little budget left is refused a little early. Spend is not reserved, so requests that run at the same time on one key can together exceed its budget, as on chat. |
| Spend ledger, `GET /v1/spend`, budget alerts | Settled cost by key, user, and model. |
| Audit log and logs | One audit line with `"record_type": "embedding"`: requested and billed model, number of texts, tokens, cost, attempts, and a SHA-256 of the texts. Failed calls are logged by error class and HTTP status only. No texts and no vectors. |
| Personal data scrubbing | `NEXUS_ENABLE_PII_SCRUBBING=true` replaces emails and phone numbers before the call. This changes the vectors, so use one setting for documents and queries. |
| Timeout | `REQUEST_TIMEOUT_SECONDS` for each attempt. |
| Circuit breaker (the pause after repeated failures) | Separate for each provider's embeddings, so an embeddings outage does not block chat. |
| Metrics | `router_cost_usd_total` and `provider_error_rate` by model; `router_requests_total` and `router_latency_seconds` with `strategy="embeddings"`. |

Someone who can read the audit log and guess a text exactly can confirm the guess
by hashing it. Protect the log if your texts are short and predictable.

The response cache does not store embeddings, and embedding requests cannot be
rated through `POST /v1/feedback`.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `NEXUS_EMBEDDING_MAX_ATTEMPTS` | `2` | Calls to the same model per request, 1 to 5. |
| `NEXUS_EMBEDDING_RETRY_BACKOFF_SECONDS` | `0.5` | Wait before the first retry; doubles each time. |

## Errors

Errors use OpenAI's `{"error": {"message", "type", "param", "code"}}` format.

| Status | `code` | Cause |
| --- | --- | --- |
| 400 | `invalid_value`, `missing_required_parameter`, `empty_array`, `array_above_max_length`, `unsupported_input_type` | The request is malformed; `param` names the field. |
| 400, 413, 422 | `provider_rejected_request` | The provider refused the request, for example a text over its token limit. |
| 401 | `invalid_api_key` | Missing or invalid key in `virtual_keys` mode. |
| 402 | `budget_exceeded` | The key's or user's budget does not cover the request. |
| 403 | `model_not_allowed` | The key may not use this model. |
| 404 | `model_not_found` | Not an embedding model of this gateway. |
| 409 | `idempotency_key_in_use` | A request with this `Idempotency-Key` is still running. |
| 429 | `rate_limit_exceeded` | Gateway, tenant, or key rate limit. |
| 500 | `response_recording_failed` | The provider answered, but the gateway could not record it. Not repeated, like the 502. |
| 502 | `invalid_provider_response` | The provider's answer does not match the request. |
| 503 | `routing_failed` | Every attempt failed, or the circuit is open. |

## How other gateways do it

| | [LiteLLM](https://docs.litellm.ai/docs/embedding/supported_embedding) | [OpenRouter](https://openrouter.ai/docs/api_reference/embeddings) | [Portkey](https://portkey.ai/docs/api-reference/inference-api/embeddings) | [Bifrost](https://docs.getbifrost.ai/api-reference/embeddings/create-embeddings) | nexus |
| --- | --- | --- | --- | --- | --- |
| Endpoint | `/embeddings` | `/api/v1/embeddings` | `/embeddings` | `/v1/embeddings` | `/v1/embeddings` |
| Token-id input | Yes | Where the provider supports it | Yes | OpenAI-compatible providers | No, 400 |
| Providers | Many | Many | Many | Many | OpenAI and Google |

Read from the linked pages on 2026-12-24. The others cover far more providers. Choose nexus when you want the listed models
under the same keys, budgets, and audit log as its chat traffic.

## Limits

- Text only. `gemini-embedding-2` also accepts images, audio, video, and PDF files;
  this endpoint does not.
- The provider calls are tested against the request and response shapes in the
  vendors' references. No call with a real provider key was made. Google's API accepts
  the names of the fields the gateway sends (it answers an unknown field with an error
  even without a valid key), but how each model applies them was not tested. If a model
  ignored the vector length, you would get a 502. If it ignored `autoTruncate`, a text
  that is too long would be cut without notice, so keep Google texts under the limit.
- The gateway does not count tokens with the provider's tokenizer, so a text that
  is too long is refused by the provider, not before the call.
- The Batch APIs, which cost half as much, are not used.
- Responses can be large. The largest one (2,048 vectors of 3072 numbers) is 34 MB
  with `base64` and 135 MB as JSON numbers; one such vector takes 16 KB in `base64`.
  Checking and writing it took 0.1 s and 1.5 s on a laptop. This runs beside other
  requests. Reading the provider's answer does not: it held them up for 0.06 s, both
  for the largest OpenAI answer and for 100 Google vectors. While an answer is written,
  it needs about twice its size in memory (70 MB and 270 MB for the largest), so several
  such requests at once can use up a small server's memory. A proxy in front of the gateway may refuse or
  cut off bodies of this size, so check its limits. To stay small, use `base64`, fewer
  texts per request, or shorter vectors.

## How this demo was recorded

Recorded on 2026-12-29 from a real run of `scripts/serve_mock.py` and
[`scripts/embeddings_api_demo.py`](../../scripts/embeddings_api_demo.py), which uses
the official OpenAI Python SDK. The verbatim output below was rendered with
`scripts/render_transcript_gif.py --rows 30 --type-steps 4 --font-size 13`.

```text
$ export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY=sk-master-demo-0123456789abcdef
$ PYTHONPATH=src python scripts/serve_mock.py --port 8794 &
$ curl -s "localhost:8794/v1/models?output_modalities=embeddings" -H "x-api-key: $NEXUS_MASTER_KEY" | jq -c '.data[] | [.id, .nexus.default_dimensions, .nexus.pricing.input_per_1m_tokens]'
["text-embedding-3-small",1536,0.02]
["text-embedding-3-large",3072,0.13]
["text-embedding-ada-002",1536,0.1]
["gemini-embedding-2",3072,0.2]
["gemini-embedding-001",3072,0.15]
$ uv run --quiet --no-project --with openai python scripts/embeddings_api_demo.py --base-url http://localhost:8794/v1
key 'search': models=['text-embedding-3-small'] budget=$0.000005
4 vectors x 512 dimensions, 41 tokens, $0.00000082

How many days until a refund is issued?
   0.56  A refund is issued within five days of the return.
   0.12  Shipping is free for orders over fifty dollars.
   0.00  The store opens at nine on weekdays.

other model   HTTP 403 model_not_allowed: This API key may not use model 'gemini-embedding-2'. Allowed models: text-embedding-3-small.
wrong length  HTTP 400 invalid_value: Invalid value for 'dimensions': 4096. text-embedding-3-small supports 1 to 1536.
over budget   HTTP 402 budget_exceeded: API key budget exceeded for vk_4f2282af39bc37db2b3658a4: text-embedding-3-small is estimated at $0.000030 and $0.000004 is left in the budget window
$ tail -n 1 migrations/audit-log.jsonl | jq '{chosen_model, input_count, input_sha256, dimensions, input_tokens, token_cost, state}'
{
  "chosen_model": "text-embedding-3-small",
  "input_count": 4,
  "input_sha256": "14d5cd5bb5872e7800a669ca358d6ae3dff72159b82ae0b72150dfd10535656b",
  "dimensions": 512,
  "input_tokens": 41,
  "token_cost": 8.200000000000001E-7,
  "state": "RESPONDED"
}
```
