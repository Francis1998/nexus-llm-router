# Prompt-cache billing guide

Providers keep the beginning of recent prompts for a few minutes or hours. When the
next request starts with the same text, they reuse it and charge less for those
tokens: 90 to 98 percent less on current models. This is **prompt caching**.
Tokens reused this way are *cached tokens* (a cache read). Some providers charge
more than the normal input price to store a prefix (a cache write).

Nexus reads the cached and written token counts from each provider's answer, bills
them at the provider's own rates, and passes the counts on to the client. Budgets,
the spend ledger, budget alerts, the audit log, and the Prometheus cost all use the
resulting cost.

![Three models are asked about the same 100,000-token handbook twice. The second request of each is billed at the cached rate, and GET /v1/spend shows the tokens and the saving.](../../assets/demo/prompt-cache-billing.gif)

> **Not the gateway's response cache.** The [response cache](RESPONSE_CACHE_GUIDE.md)
> returns a stored answer without calling a provider, and costs nothing. A
> provider's prompt cache only makes part of the input cheaper; the model still runs.

## Try it without a provider key

```bash
python -m pip install -e ".[dev]"
PYTHONPATH=src python scripts/prompt_cache_billing_demo.py
```

The script starts the real gateway and adapters. A stand-in inside it plays the
providers and answers with the usage fields they document, so the token counts are
invented and the prices are real.

With real keys there is nothing to switch on. OpenAI, Google, and Kimi cache long
prompts on their own (from 1,024 tokens on GPT-5.6 and later, and 4,096 on Gemini 4).
Put the text that stays the same first and the question last.

## Worked example

A 100,500-token prompt to `gpt-6.2-sol` starts with a 100,000-token handbook, and
the answer has 300 tokens. Prices per 1M tokens: input $2, cached input $0.10, cache
write $2.50, output $10.

| | First request | Second request |
| --- | --- | --- |
| Normal input | 500 × $2 = $0.001 | 500 × $2 = $0.001 |
| Handbook | written: 100,000 × $2.50 = $0.250 | cached: 100,000 × $0.10 = $0.010 |
| Output | 300 × $10 = $0.003 | 300 × $10 = $0.003 |
| **Billed** | **$0.254** | **$0.014** |
| At the normal input price | $0.204 | $0.204 |

Before this feature nexus recorded $0.204 for both, $0.408 in total. The provider
charges $0.268.

## What clients see

The counts appear where each API's own SDK looks for them.

| Endpoint | Cached tokens | Written tokens | Input count |
| --- | --- | --- | --- |
| `POST /v1/chat/completions` | `usage.prompt_tokens_details.cached_tokens` | `usage.prompt_tokens_details.cache_write_tokens` | `prompt_tokens` includes both |
| `POST /v1/responses` | `usage.input_tokens_details.cached_tokens` | `usage.input_tokens_details.cache_write_tokens` | `input_tokens` includes both |
| `POST /v1/messages` | `usage.cache_read_input_tokens` | `usage.cache_creation_input_tokens` | `input_tokens` **excludes** both, as in Anthropic's API |

On `/v1/messages`, add the three fields to get the prompt size. The shape follows the
endpoint, not the provider that answered. Streams carry the counts in
`response.completed` (Responses) and `message_delta` (Messages); streamed chat
completions have no usage block.

A replay from the response cache or an `Idempotency-Key` repeats the original usage
block. It is not billed or counted again.

## What operators see

`GET /v1/spend` has a `prompt_cache` object:

```json
{
  "total_cost_usd": 0.268,
  "request_count": 2,
  "by_tenant": {"team-a": 0.268},
  "by_provider": {"openai": 0.268},
  "by_model": {"gpt-6.2-sol": 0.268},
  "prompt_cache": {
    "cached_tokens": 100000,
    "cache_write_tokens": 100000,
    "savings_usd": 0.14
  }
}
```

`savings_usd` compares the bill with the normal input price for every token. It is
already subtracted from `total_cost_usd`, and it is negative while writes have cost
more than reads have saved. The `tenant`, `provider`, and `model` filters apply to it.

- **Audit log.** A request that touched a prompt cache gets `cached_tokens`,
  `cache_write_tokens`, and `prompt_cache_savings_usd`. Other lines are unchanged.
- **Prometheus.** `provider_cached_tokens_total{provider, model}` counts cached
  tokens. The gateway's own cache keeps its separate `response_cache_hits_total`.
- **Existing ledgers** gain three columns the first time the new version opens them.
  Older rows count as zero, and an older version can still write to the file.

Budget checks before a request assume the dearer outcome: no cached tokens, and the
whole prompt stored where the provider does that on its own and charges extra for it
(GPT-6, and Gemini 4 from 2027-01-12). A request can therefore be refused near the
limit even though a cache hit would have fitted. The recorded cost afterwards uses the
reported counts.

A streamed answer is recorded before its text is sent, so a client that disconnects
is still charged for what the provider charged.

## Prices

USD per 1M tokens, read on 2026-12-31 from
[OpenAI](https://developers.openai.com/api/docs/pricing),
[Anthropic](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#pricing),
[Google](https://aistudio.google.com/docs/pricing), and
[Kimi](https://platform.kimi.ai/docs/pricing/chat).

| Model | Input | Cached input | Cache write | Longer-lived write |
| --- | --- | --- | --- | --- |
| `gpt-6.3-astra`, `gpt-6.2-astra` | $8 | $0.40 | $10 | $20 |
| `gpt-6.2-sol`, `gpt-6.1-sol` | $2 | $0.10 | $2.50 | $5 |
| `gpt-6-astra` | $10 | $1 | $12.50 | $25 |
| `gpt-6.1-terra` | $1 | $0.05 | $1.25 | $2.50 |
| `gpt-6-luna` | $0.10 | $0.01 | $0.125 | $0.25 |
| `claude-fable-5-2` | $8 | $0.20 | $10 | $16 |
| `claude-fable-5-1` | $10 | $0.25 | $12.50 | $20 |
| `claude-opus-5-6`, `claude-opus-5-5` | $4 | $0.20 | $5 | $8 |
| `claude-sonnet-5-6`, `claude-sonnet-5-5` | $2 | $0.10 | $2.50 | $4 |
| `claude-haiku-5-5`, up to 100K prompt tokens | $0.10 | $0.01 | $0.125 | $0.20 |
| `claude-haiku-5-5`, above 100K | $0.50 | $0.05 | $0.625 | $1 |
| `gemini-4-carbon` | $4 | $0.20 | see below | |
| `gemini-4-neon` | $3 | $0.15 | see below | |
| `gemini-helium`, `gemini-4-hydrogen` | $1.50 | $0.075 | see below | |
| `gemini-3.8-flash`, until 2026-12-31 | $0.75 | $0.075 | input price | |
| `gemini-3.8-flash`, from 2027-01-01 | $1.50 | $0.15 | input price | |
| `kimi-k3.2-flash` | $0.30 | $0.006 | input price | |
| `kimi-k3.1-pro` | $2 | $0.20 | input price | |
| `kimi-k3.1-pro-highspeed` | $4 | $0.20 | input price | |
| `kimi-k3` | $3 | $0.30 | input price | |

- Above 272,000 input tokens, every GPT-6 input, cached, and write price doubles.
  Cached tokens count toward that threshold and toward Haiku's.
- "Longer-lived" is 12 hours at OpenAI and 1 hour at Anthropic. Nexus never requests
  it, but bills it if the provider reports it.
- The older models `gpt-5.5`, `gpt-4.1-mini`, `claude-sonnet-4-6`, `claude-haiku-4-5`,
  `gemini-3.5-flash-lite`, and `gemini-3.1-pro-preview` have cached rates too; see
  `_cache_costs` and `_cached_costs` in `src/adapters/`.
- A model without a documented cached rate (`gemini-3.5-flash`, `kimi-k2`) is billed
  at the full input price.

### Models you price yourself

A model that is missing from its adapter's table is billed at its catalog prices.
Set `cached_input_cost_per_1k` to discount its cached tokens:

```python
ModelCandidate(
    model="ft:gpt-6.2-sol:acme",
    provider="openai",
    quality_score=0.9,
    input_cost_per_1k=0.003,
    output_cost_per_1k=0.012,
    cached_input_cost_per_1k=0.0003,  # optional; USD per 1,000 tokens
    supports_domains={DomainTag.GENERAL},
)
```

Without it, cached tokens cost the full input price, as before. A value above the
input price is refused. `LongPromptPricing` has the same optional field; a tier
without it bills cached tokens at the tier's input price. Cache writes of these
models cost the input price.

A custom adapter returns its rates from `prompt_cache_rates()`, fills
`ProviderResponse.prompt_cache`, and prices the answer with `self.bill(model, response)`.
Adapters that do none of this keep working and bill the full rate.

## Which provider fields are read

| Provider | Cached | Written |
| --- | --- | --- |
| OpenAI Chat Completions | `usage.prompt_tokens_details.cached_tokens` | `usage.prompt_tokens_details.cache_write_tokens` |
| OpenAI Responses (tool calls) | `usage.input_tokens_details.cached_tokens` | `usage.input_tokens_details.cache_write_tokens`, split by `cache_write_tokens_details` |
| Anthropic | `usage.cache_read_input_tokens` | `usage.cache_creation_input_tokens`, split by `usage.cache_creation` |
| Google | `usageMetadata.cachedContentTokenCount` | not reported |
| Kimi | `usage.prompt_tokens_details.cached_tokens` | `usage.prompt_tokens_details.cache_write_tokens` |

Anthropic's `input_tokens` leaves the cached and written tokens out. Nexus used to
read only that field, so it lost them; now it adds them back.

A cached or written count that is missing, null, negative, fractional, a boolean, or
larger than the prompt is ignored, and those tokens are billed at the full input
price. If cached and written tokens together exceed the prompt, only the written ones
are believed. If the split by lifetime does not add up to the written total, all writes
bill at the default rate. A request never costs less than a fully cached prompt.

If the prompt count itself is missing or impossible, nexus works it out from the
provider's total. Without a usable total it uses its own estimate (about four
characters per token) at the full input price. For Claude, whose prompt is the sum of
three counts, one impossible count or a sum above the context window has the same
effect. The audit line of an estimated request has `"usage_estimated": true`.

## Limits

- **Claude rarely reports cached tokens through nexus.** Anthropic caches only when a
  request carries `cache_control`, which nexus accepts on `/v1/messages` but does not
  forward. The billing is correct when Claude reports cache use; nexus cannot ask for it.
- **Gemini 4 cache writes from 2027-01-12.** Google will then charge 1.25 times the
  input price for tokens written to the cache on all Gemini 4 models
  ([announcement](https://aistudio.google.com/docs/caching#gemini-4-caching-pricing-changes)),
  but `usageMetadata` has no field that says how many were written. Nexus bills them
  at the normal input price and does not guess, so from that date it can understate
  the input cost of a Gemini 4 request by up to 20 percent of what Google charges.
  Compare with your Google invoice. Google's opt-out (`cache_control: {"mode": "off"}`)
  is not sent.
- **Standard tier only.** Batch, Flex, Fast, and Priority prices, regional surcharges,
  and Google's hourly storage fee for explicit caches are not modeled.
- **`savings_usd` is not reliable for four older models.** The input prices nexus has
  for `gpt-5.5`, `gpt-4.1-mini`, `claude-haiku-4-5`, and `gemini-3.1-pro-preview` differ
  from the vendor pages, and the saving is measured against them.
- **`GET /v1/models` does not list cached prices.**
- **Custom adapters that stream without a final usage report** are billed from
  estimates at the full rate.

## How this compares

- [LiteLLM](https://docs.litellm.ai/docs/completion/prompt_caching) returns the same
  `prompt_tokens_details.cached_tokens` field, forwards `cache_control`, and keeps
  cache read and write prices in its
  [price file](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json).
- [Portkey](https://github.com/Portkey-AI/models/blob/main/pricing/anthropic.json)
  has cache read and write prices in its public price files.
- Nexus adds the net saving to `GET /v1/spend`, and applies announced price changes
  on their date. Unlike LiteLLM, it does not forward `cache_control`.
