# A support shift on a $0.00105 budget

A support team wants a short FAQ reply, a better model for an engineering
escalation, and a retry that doesn't bill twice. Would there still be enough
budget to ask for a long draft? The gateway makes that decision; the demo
records what a client actually received.

Follow the [README quickstart](../../README.md#run-the-support-desk-demo), or, from an
installed checkout, run `python scripts/support_budget_demo.py --output demo-runs/support`.
The script brings up Uvicorn on a private loopback port, sends four
`POST /v1/chat/completions` requests and one `GET /v1/spend`, then stops the
server. All four upstream adapters are replaced by `MockProviderAdapter`.
There are no SDK credentials, external model calls, or handwritten ledger
entries. The demo ignores inherited router and provider settings regardless of capitalization,
so even `nexus_audit_log_path` cannot redirect its records. Omit `--output`
for a fresh run, or name a new directory; an existing directory is never overwritten.

## Follow the receipt

Open `demo-runs/support/receipt.json`. Each entry under `calls` carries the
actual input, route, status and response body, plus the strategy and idempotency
headers. IDs and latencies change per run.

| Call | What to inspect |
| --- | --- |
| `faq` | An 8-token Chat Completions cap and `X-Router-Strategy: cost-optimal`. GPT-6 Luna meets the configured quality floor at the lowest estimated cost. `choices[0].finish_reason` is `length`: the mock normally reports 16 output tokens. |
| `retry` | Same `Idempotency-Key` and the same completion `id`, routing `request_id`, and body as `faq`. This is a replay from the gateway, not a second cheap completion. |
| `escalation` | No strategy header and no requested model. The Python queue-worker ticket triggers the default `rule-based` complex-code rule: `gpt-6.2-astra`. The client sees the chosen model and the reason. |
| `long_draft` | Same FAQ and user, now with a 2,048-token cap and **no** idempotency key. This isn't the cached 8-token answer. No candidate fits the remaining budget, so the gateway returns HTTP 402 before dispatch. |
| `spend` | `request_count: 2`, `total_cost_usd: 0.000079`, attributed to the body’s `user` (`support-demo`). These are the two mock charges, not a measurement of real provider savings. |

**Why 402 with money left?** The mock bills one millionth of a USD per
reported token: the FAQ uses 7 input + 8 output, the escalation 48 + 16. The
two charges leave **$0.000971**. The budget guard forecasts with **catalog**
rates, not the mock flat rate. Even the cheap Luna draft (7 input and up to
2,048 output tokens) estimates **$0.0010247**. It would fit the original cap,
but not the remaining balance.

## Trace one decision into the implementation

1. In the receipt, copy `calls.escalation.body.router.request_id`. Match it
   to `request_id` in `demo-runs/support/migrations/audit-log.jsonl`:

   ```bash
   python -m json.tool --json-lines demo-runs/support/migrations/audit-log.jsonl
   ```

   The matching row has `domain: "code"`, `provider: "openai"`,
   `chosen_model: "gpt-6.2-astra"` and `state: "RESPONDED"`. `openai` names
   the chosen provider slot, not a live API call. The two rows contain no
   prompt text; the separate client receipt deliberately includes its synthetic inputs.
2. [`RequestAnalyzer`](../../src/router/analyzer.py) derives the signals.
   [`CostOptimalStrategy` and `RuleBasedStrategy`](../../src/router/strategies.py)
   choose a model and fallback chain. [`NexusRouter`](../../src/router/engine.py)
   prices and checks each candidate before calling its adapter.
3. [`RoutingStateMachine`](../../src/router/state.py) validates transitions in
   memory. [`AuditLog`](../../src/router/audit.py) appends the final successful
   record; it does **not** persist a state-change history or the refused
   request. Locally, `demo-runs/support/gateway.log` shows `routing_decision`,
   `routing_response` and the `provider_attempt_skipped` events for the refusal.
   The [SQLite spend ledger](SPEND_LEDGER_GUIDE.md) is the source of the spend
   response, not a total computed from this receipt.

Want the evidence without installing? Open a successful [CI
run](https://github.com/Francis1998/nexus-llm-router/actions/workflows/ci.yml)
for this version and download **support-budget-evidence** from its artifacts.
It contains the client receipt and the two audit records, not a database or credentials.

## Record the terminal demo

The [README recording](../../assets/demo/support-budget.gif) shows stdout from
the public command followed by a count of the audit rows it wrote. Only the
shell prompts and terminal window are drawn; the renderer doesn't supply any
answers, prices or IDs.

From the root of a fresh checkout with `.[dev]` installed and its virtual
environment active, run the following. `demo-runs/support` must not exist.

```bash
mkdir -p demo-runs
(
  printf '%s\n' '$ python scripts/support_budget_demo.py --output demo-runs/support'
  python scripts/support_budget_demo.py --output demo-runs/support || exit 1
  printf '%s\n' '$ wc -l < demo-runs/support/migrations/audit-log.jsonl'
  wc -l < demo-runs/support/migrations/audit-log.jsonl
) > demo-runs/support-session.txt &&
  python scripts/render_transcript_gif.py demo-runs/support-session.txt \
    assets/demo/support-budget.gif --title 'Nexus | Support desk | Mock providers' \
    --width 930 --rows 10 --type-steps 3 --font-size 20
```

`demo-runs/support-session.txt` is the plain-text recording. Its six demo
output lines should match the [text under the animation](../../README.md#run-the-support-desk-demo).
Request IDs and timing stay in the receipt and audit log, not in the animation.

## What this run does not verify

The [live adapter registry](../../src/adapters/registry.py) wires GPT to OpenAI,
Claude to Anthropic, Gemini to Google and Kimi to Moonshot. The demo exercises
the real gateway with their mock replacements, not those providers' availability,
answer quality or billing. On the live gateway, `/health` reports configured
credentials, not a successful network probe.

The cap here is per user **in this process**, not a distributed reservation.
The endpoint is in local `open` mode, and no key was presented. PII scrubbing
is off by default; use only synthetic prompts in a shareable receipt. Nexus
routes completions and can relay tool calls, but it never executes tools.
For a different boundary, try [virtual-key budgets and model allowlists](VIRTUAL_KEYS_GUIDE.md),
[tool calling](TOOL_CALLING_GUIDE.md), or the [other end-to-end use cases](USE_CASES.md).
