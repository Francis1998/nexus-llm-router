# embeddings-prefer Guide

![demo](../../assets/embeddings-prefer.gif)

Prefer models that advertise `embeddings` when the request signals need it.
Works with GPT-6 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro catalogs.

> To create embeddings, use [`POST /v1/embeddings`](EMBEDDINGS_API_GUIDE.md). This page
> is about a strategy that picks **chat** models; it never returns vectors.

## Why

OpenAI Embeddings API and LiteLLM/Portkey embedding-model routing. Gap fill vs LiteLLM/OpenRouter embedding-model preference routing.

## Signals

Truthiness on any of:
- `metadata.requires_embeddings`
- `metadata.embeddings`
- `metadata.embedding`

Optional allowlist: `metadata.embeddings_models`.

> **HTTP note:** strategies read `RouterRequest.metadata`. `POST /v1/chat/completions`,
> `/v1/responses`, and `/v1/messages` do not forward request-body `metadata` to routing
> yet, so over HTTP this strategy takes its no-signal path. Set `metadata` on
> `RouterRequest` when embedding `NexusRouter`, as the demo does
> (`scripts/render_strategy_demos.py`).

## Capability resolution

1. Allowlist (if provided)
2. `metadata.model_capabilities` / known-model map looking for `embeddings`
3. Name heuristic tokens: 'embedding', 'embeddings', 'text-embedding'

When the signal is absent, selection stays quality-first.
