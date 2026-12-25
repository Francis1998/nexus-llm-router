# Model Deprecation Guard Guide

Warn-or-block mapping from retired model aliases to current replacements for
GPT-6 / Claude Opus 5.5 / Gemini 4 / Kimi K3.1 traffic. Entries with a
provider retirement date block from that date on; entries the provider answers
with another model (Gemini 4 Argon → Gemini 4 Carbon from 2026-12-15) report
that model from that date and keep warning.

![Model deprecation guard demo](../../assets/demo/model-deprecation-guard.gif)

## Why

Clients and stored configs often keep sending legacy IDs (`gpt-4o`,
`claude-3-5-sonnet`, `gemini-1.5-pro`, `moonshot-v1-128k`). LiteLLM and
OpenRouter maintain alias tables; offline Nexus gateways need a local
**safety** guard that returns a structured verdict before dispatch.

Deprecation is a two-step lifecycle. A deprecated model still answers until
its retirement date; from then on requests to it fail at the provider. A
guard that only ever warns tells callers nothing new on the day their
requests start failing, so dated entries escalate to `block` on that day.

Some providers instead keep answering a deprecated ID with another model.
Google deprecated Gemini 4 Argon on 2026-12-01 and, from 2026-12-15, answers
every `gemini-4-argon` request with Gemini 4 Carbon at Carbon rates. Those
requests keep working, so the guard keeps warning and reports the serving model
as `routed_to` from that date.

## Distinct from

| Component | Role |
| --- | --- |
| `router.model_ids` | Canonical *current* catalog constants |
| `ProviderModelListSync` / capability catalog | Refresh known-good capabilities |
| `ModelDeprecationGuard` | Retired alias → replacement + `warn`\|`block` + retirement date + provider rerouting |

## How it works

1. Construct `ModelDeprecationGuard()` (loads a small curated seed map).
2. Call `check(model_id)` → `DeprecationVerdict` (`is_deprecated`,
   `replacement`, `severity`, `reason`, `retires_on`, `routed_to`,
   `routed_on`).
3. When `is_deprecated` and `severity == "warn"`, log / rewrite to `replacement`.
4. When `severity == "block"`, reject before provider dispatch. `reason` names
   the replacement, so it can go straight into the error message.
5. An entry with `retires_on` reports `block` on and after that date,
   whatever its own severity. Before it, the entry keeps its own severity:
   `warn` for every built-in entry, while an entry registered with
   `severity="block"` blocks immediately. The date comes from the `today`
   clock (default: the current UTC date). Pass `today=` to pin it in tests or
   to preview an upcoming retirement.
6. An entry with `routed_on` reports `routed_to` (the model the provider
   answers with) on and after that date, and `None` before it. Its severity
   does not change: the provider still answers. Built-in entries:
   `gemini-4-argon` → `gemini-4-carbon` from 2026-12-15, `gemini-2.5-pro` →
   `gemini-3.8-flash` and `gemini-2.5-flash` → `gemini-3.5-flash-lite` from
   2026-12-01.
7. Extend at runtime with `register()` (optionally with `retires_on=`, or
   `routed_to=` and `routed_on=` together) / `unregister()`.

The router logs the verdict as `deprecated_model_requested` (model, severity,
replacement, `routed_to`, reason) whenever a request names a deprecated model,
reading dates from the router's clock. The log does not change routing, and
nexus never rejects a request on a verdict. To reject `block` verdicts or
rewrite to `replacement`, call the guard where your gateway resolves a client's
`model`. For `gemini-4-argon`, the one model that left the default catalog,
nexus already serves requests with `gemini-4-carbon`; see
[Former catalog models](../../CONFIGURATION.md#former-catalog-models).

## Example

```python
from datetime import date

from safety.model_deprecation import ModelDeprecationGuard

guard = ModelDeprecationGuard()
verdict = guard.check("gpt-4o")
assert verdict.is_deprecated
assert verdict.replacement == "gpt-6.2-sol"
assert verdict.severity == "warn"

# claude-sonnet-4-5 retires from the Claude API on 2026-11-30 (UTC).
day_before = ModelDeprecationGuard(today=lambda: date(2026, 11, 29))
retired = ModelDeprecationGuard(today=lambda: date(2026, 11, 30))
assert day_before.check("claude-sonnet-4-5").severity == "warn"
blocked = retired.check("claude-sonnet-4-5")
assert blocked.severity == "block"
assert blocked.retires_on == date(2026, 11, 30)
assert "migrate to claude-sonnet-5-5" in blocked.reason

guard.register("legacy-x", "kimi-k3.1-pro", severity="block")
assert guard.check("legacy-x").severity == "block"
guard.register("legacy-y", "gpt-6.2-sol", retires_on=date(2027, 3, 1))
assert guard.check("legacy-y").retires_on == date(2027, 3, 1)  # warn, then block

# Google answers gemini-4-argon with gemini-4-carbon from 2026-12-15 (UTC).
before = ModelDeprecationGuard(today=lambda: date(2026, 12, 14)).check("gemini-4-argon")
routed = ModelDeprecationGuard(today=lambda: date(2026, 12, 15)).check("gemini-4-argon")
assert (before.severity, before.routed_to) == ("warn", None)
assert (routed.severity, routed.routed_to) == ("warn", "gemini-4-carbon")
assert routed.replacement == "gemini-4-carbon"
assert routed.routed_on == date(2026, 12, 15)
```

To preview the verdicts on another date (the demo GIF above records a run on
2026-12-06 and one on 2026-12-15, rendered with `scripts/render_transcript_gif.py
--rows 24`):

```bash
PYTHONPATH=src python scripts/model_deprecation_demo.py --today 2026-12-06
PYTHONPATH=src python scripts/model_deprecation_demo.py --today 2026-12-15 gemini-4-argon gemini-2.5-pro gemini-2.5-flash
```

## Seed map (curated, small)

Lifecycle verified 2026-12-06.

| Deprecated | Replacement | Severity |
| --- | --- | --- |
| `gpt-4o` / `gpt-4o-mini` | `gpt-6.2-sol` / `gpt-6-luna` | warn |
| `claude-3-5-sonnet` (+ `-20241022`) | `claude-sonnet-5-5` | block (retired 2025-10-28) |
| `claude-sonnet-4-5` (+ `-20250929`) | `claude-sonnet-5-5` | block (retired 2026-11-30) |
| `claude-opus-4-5` (+ `-20251101`) | `claude-opus-5-5` | warn; block from 2027-01-22 |
| `gemini-4-argon` | `gemini-4-carbon` | warn; `routed_to` `gemini-4-carbon` from 2026-12-15 |
| `gemini-2.5-pro` | `gemini-4-carbon` | warn; `routed_to` `gemini-3.8-flash` from 2026-12-01 |
| `gemini-2.5-flash` | `gemini-3.5-flash-lite` | warn; `routed_to` `gemini-3.5-flash-lite` from 2026-12-01 |
| `gemini-1.5-pro` | `gemini-4-carbon` | warn |
| `moonshot-v1-128k` | `kimi-k3.1-pro` | warn |
| `kimi-k2`, `kimi-k2.6`, `kimi-k2.7-code` | `kimi-k3.1-pro` | warn |
| `kimi-k2.7-code-highspeed` | `kimi-k3.1-pro-highspeed` | warn |

Anthropic deprecated `claude-sonnet-4-5` on 2026-09-30 and `claude-opus-4-5` on
2026-11-23. They retire from the Claude API on 2026-11-30 (done) and
2027-01-22, and requests to them fail from then on; Sonnet 3.5 (`claude-3-5-sonnet-20241022`)
retired on 2025-10-28
([Model deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations)).
Each retirement covers the dated ID and its undated alias, and the guard lists
both. The dates are the Claude API's, which the nexus Anthropic adapter calls;
Amazon Bedrock and Google-managed Claude on Google Cloud set their own
schedules. `claude-sonnet-4-6` and `claude-haiku-4-5` are still active and pass
the guard.

Kimi closed the K2 series to new users on 2026-10-31 and plans to retire all K2
models by the end of December 2026
([Kimi pricing](https://platform.kimi.ai/docs/pricing/chat)), so K2 IDs now warn
with their K3.1 replacements. They have no exact retirement date, so they keep
warning until one is published and added.

Google deprecated Gemini 4 Argon on 2026-12-01: from 2026-12-15 it can no longer
be selected in AI Studio, and every API request to `gemini-4-argon` is answered
by Gemini 4 Carbon at Carbon rates, with the same API schema and rate limits
([Gemini changelog](https://aistudio.google.com/docs/changelog),
[deprecations](https://aistudio.google.com/docs/deprecations)). Carbon may spend
more thinking tokens; Google suggests Gemini 4 Neon for faster responses and
lower per-turn spend, which the reason mentions. Google also deprecated Gemini 2.5
Pro and 2.5 Flash: since 2026-12-01, requests for `gemini-2.5-pro` are served by
Gemini 3.8 Flash and requests for `gemini-2.5-flash` by Gemini 3.5 Flash-Lite, at
those models' rates
([Gemini pricing](https://aistudio.google.com/docs/pricing#gemini-2.5-pro)).
The guard points Gemini 1.5 and 2.5 Pro at the default catalog's pro model,
Gemini 4 Carbon, and Gemini 2.5 Flash at Flash-Lite. `gemini-2.5-flash-lite` is
not deprecated and passes the guard. Superseded models that
providers still serve are not flagged: `gpt-6-astra` and `gpt-6.1-sol`
(superseded by `gpt-6.2-astra` and `gpt-6.2-sol` on 2026-11-17),
`claude-fable-5-1` (superseded by `claude-fable-5-2`), `gemini-4-hydrogen`
(succeeded by `gemini-helium` on 2026-12-18), and `gemini-3.8-flash` (Google
recommends upgrading to `gemini-helium`) pass the guard unchanged.

## Gap vs LiteLLM / OpenRouter

| Capability | LiteLLM / OpenRouter | Nexus |
| --- | --- | --- |
| Alias / deprecation table | Yes (hosted) | `ModelDeprecationGuard` (local) |
| Warn vs block severity | Varies | Explicit `warn` \| `block` |
| Retirement date per model | LiteLLM `deprecation_date` in [`model_prices_and_context_window.json`](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json); OpenRouter `expiration_date` on [`GET /api/v1/models`](https://openrouter.ai/docs/overview/models) | `retires_on` on each entry and verdict; `block` from that date (UTC) |
| Provider-side rerouting | Operator-configured aliases (LiteLLM [`model_group_alias`](https://docs.litellm.ai/docs/routing)) | `routed_to` / `routed_on` on each entry and verdict; never escalates to `block` |
| Extensible register API | Config / dashboard | `register()` (with optional `retires_on`, `routed_to` / `routed_on`) / `unregister()` |
| Frontier traffic | Yes | GPT-6.2 Astra / Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro |
