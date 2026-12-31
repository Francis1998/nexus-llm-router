# Multimodal-Input-Prefer Routing Guide

Use `multimodal-input-prefer` to bias selection toward vision /
multimodal-capable models when a request carries images
([image input guide](IMAGE_INPUT_GUIDE.md)) or declares `metadata.has_images`
or `metadata.has_audio`, for GPT-6 / Claude Opus 5.5 / Gemini 4 /
Kimi K3.1.

![Multimodal input prefer demo](../../assets/multimodal-input-prefer.gif)

## When to use it

- Gateways that mirror OpenRouter multimodal routing and want
  vision-capable models preferred for image or audio inputs.
- Workloads that set `has_images` / `has_audio` upstream and still want
  quality-first routing when those flags are absent.
- Fleets that maintain a per-request `metadata.multimodal_models` allowlist
  or `metadata.model_capabilities` override for models whose vision support
  is not yet reflected in the built-in map.

## How it works

1. Look for images in the messages, then read `metadata.has_images` or
   `metadata.has_audio`. Truthy values are
   `true` / `1` / `yes` / `on`, or any other non-empty non-falsy token.
2. Filter domain-eligible candidates through provider circuit health
   (emergency-retain the full eligible pool when every circuit is open).
3. When multimodal input is present, resolve capability from
   `metadata.multimodal_models`, then `metadata.model_capabilities` /
   the built-in known-model map (`vision`, `audio`, or `multimodal`).
   When neither is present for a model, treat names containing `gpt-5`,
   `gpt-6`, `claude`, `gemini`, `kimi-k3`, or `vision` as multimodal-capable.
   A model that the router would skip for the images in the request (no `vision` in
   the live capability catalog, or a type its provider does not take) counts as not
   capable, whatever these sources say.
4. Rank by `(supports_multimodal desc, quality desc, cost asc)`.
5. When the multimodal signal is absent, route quality-first among
   healthy domain-eligible candidates.

## Quick start

```bash
export NEXUS_DEFAULT_STRATEGY=multimodal-input-prefer
```

Or select it per request:

```http
X-Router-Strategy: multimodal-input-prefer
```

```json
{
  "metadata": {
    "has_images": true,
    "multimodal_models": ["gemini-3.8-flash"],
    "model_capabilities": {
      "gemini-3.8-flash": "vision"
    }
  }
}
```

No additional `NEXUS_*` environment variables are required — selection is
driven entirely by request metadata.

> **HTTP note:** strategies read `RouterRequest.metadata`. `POST /v1/chat/completions`,
> `/v1/responses`, and `/v1/messages` do not forward request-body `metadata` to routing
> yet, so over HTTP this strategy takes its no-signal path. Set `metadata` on
> `RouterRequest` when embedding `NexusRouter`, as the demo does
> (`scripts/render_strategy_demos.py`).
