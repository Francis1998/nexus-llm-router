# Response Cache Guide

![Response cache demo](../../assets/demo/response-cache.gif)

Exact-match response caching for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1 traffic. Closes the gap versus LiteLLM and Portkey response caching by
short-circuiting identical chat completions before provider dispatch.

## Why

Gateway fleets often repeat the same prompt (evals, retries, fan-out agents).
LiteLLM and Portkey already expose response caches; Nexus now keeps an
in-memory exact-match cache so duplicate
`model + messages + temperature + max_tokens + strategy` requests skip the
provider hop.

## How it works

1. Build a SHA-256 key from `model`, normalized messages, `temperature`,
   `max_tokens`, the effective routing strategy (`X-Router-Strategy`, or
   `NEXUS_DEFAULT_STRATEGY` when the header is absent), and a caller namespace
   (the API key fingerprint, `X-Tenant-Id`, and `user`).
2. On a hit, return the cached `RouterResponse` and increment
   `response_cache_hits_total` — the router engine is not called.
3. On a miss, route and dispatch normally, store the successful response, and
   increment `response_cache_misses_total`.
4. Entries expire after `NEXUS_RESPONSE_CACHE_TTL_SECONDS` (default `300`).

Tenant namespaces keep customer A from reading customer B's completions even
when prompts are identical. A hit replays the original `request_id`, so the
namespace also keeps cached answers with the caller allowed to rate them with
`POST /v1/feedback` (see the [feedback loop guide](FEEDBACK_LOOP_GUIDE.md)).

Every input that changes the generated answer is part of the key: a completion
truncated at `max_tokens=1` is never replayed for a `max_tokens=512` request, and
a response routed by `cost-optimal` is never replayed for a `rule-based` request.
Omitting `X-Router-Strategy` is equivalent to sending the default strategy, so
those requests share entries.

Tool-calling requests also key on the offered `tools`, `tool_choice`,
`parallel_tool_calls`, the assistant `tool_calls`, and each `tool_call_id`, so
an answer is never replayed for another tool set or another tool result, and a
cached tool-call answer replays its `tool_calls`. Keys of requests without
tools are unchanged (see the [tool calling guide](TOOL_CALLING_GUIDE.md)).

A `response_format` other than `text` is part of the key, so a text answer is never
replayed for a JSON request, or one schema's answer for another (see the
[structured outputs guide](STRUCTURED_OUTPUTS_GUIDE.md)).

Requests with images also key on the SHA-256, type, `detail`, and position of each image
(see the [image input guide](IMAGE_INPUT_GUIDE.md)).

## Configuration

```bash
NEXUS_RESPONSE_CACHE_ENABLED=true
NEXUS_RESPONSE_CACHE_TTL_SECONDS=300.0
```

## Example

```http
POST /v1/chat/completions
Content-Type: application/json

{
  "model": "gpt-6.2-astra",
  "temperature": 0,
  "user": "tenant-a",
  "messages": [{"role": "user", "content": "Summarize refund policy"}]
}
```

The second identical request returns the same completion without calling
OpenAI / Anthropic / Gemini / Moonshot.

## Gap vs LiteLLM / Portkey

| Capability | LiteLLM / Portkey | Nexus |
| --- | --- | --- |
| Exact-match response cache | Yes (Redis/in-memory) | Yes (in-memory + TTL) |
| Tenant namespace | Virtual keys / metadata | Optional tenant key |
| Semantic cache routing | Separate | Existing `semantic-cache` strategy |
| Metrics | Provider-specific | `response_cache_hits_total` / `misses` |
