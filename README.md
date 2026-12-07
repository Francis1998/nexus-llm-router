# Nexus LLM Router

[![CI](https://github.com/Francis1998/nexus-llm-router/actions/workflows/ci.yml/badge.svg)](https://github.com/Francis1998/nexus-llm-router/actions/workflows/ci.yml)

Nexus puts an OpenAI-compatible HTTP endpoint in front of GPT, Claude, Gemini
and Kimi. The gateway can pick a model for each request, try a fallback and
refuse a call that won't fit the budget. A completed request carries the model
and routing rationale back to the client.

## Run the support desk demo

Can a support team answer a FAQ, retry it, and escalate a coding ticket without
billing three times? From the repository root, run this with Python 3.11+.
It starts and stops its own loopback server. No provider keys or `.env` needed.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python scripts/support_budget_demo.py --output demo-runs/support
```

![Terminal recording: the FAQ is replayed, the coding ticket escalates, and a longer draft gets HTTP 402. Two audit rows remain.](assets/demo/support-budget.gif)

**Recorded result — mock providers, real routing and accounting:**

```text
FAQ: gpt-6-luna | LP objective minimized estimated cost $0.000005 with quality floor 0.72
Retry: same completion | 8 output tokens
Escalation: gpt-6.2-astra | complex code prompt favors GPT-6.2 Astra quality
Long draft: HTTP 402 | budget cap exceeded for support-demo
Spend: 2 completions | $0.000079 (mock)
Evidence: demo-runs/support/receipt.json + demo-runs/support/migrations/audit-log.jsonl
```

Match `calls.escalation.body.router.request_id` in `receipt.json` to `request_id`
in the audit log. Only the FAQ and escalation have rows; the retry and the
rejected draft do not. The billed amounts are simulated, not provider invoices.
Omit `--output` to repeat the demo in a new directory.

[Read the receipt](docs/guides/SUPPORT_DESK_DEMO.md#follow-the-receipt) ·
[Reproduce the GIF](docs/guides/SUPPORT_DESK_DEMO.md#record-the-terminal-demo)

## Make your first request

To try a prompt of your own, start the mock gateway in the same environment:

```bash
python scripts/serve_mock.py --port 8000
```

In another terminal, send a request and inspect `model` and `router.rationale`
in the JSON response:

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"What are your support hours?"}],"max_completion_tokens":8}'
```

### Use the OpenAI SDK

![Recorded OpenAI SDK session calling the local Responses API and reading streamed events from mock providers.](assets/demo/responses-api.gif)

Point the SDK's `base_url` at `http://127.0.0.1:8000/v1` to use
[`client.responses.create` and streaming](docs/guides/RESPONSES_API_GUIDE.md#official-openai-python-sdk).
For [Anthropic Messages](docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md), see
[Claude Code's tool loop](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md): the gateway
relays `tool_use` and `tool_result`; the client executes the tool. OpenAI clients
can use [Chat Completions tool calling](docs/guides/TOOL_CALLING_GUIDE.md).

## Where to go next

- **Connect a provider:** [Live gateway setup](QUICKSTART.md#run-with-real-providers),
  [model catalog and prices](docs/guides/MODELS_API_GUIDE.md#what-is-listed).
- **Choose a policy:** [Per-request strategies](CONFIGURATION.md#per-request-strategy-selection)
  and [end-to-end use cases](docs/guides/USE_CASES.md).
- **Operate the gateway:** [Request lifecycle](ARCHITECTURE.md#request-lifecycle),
  [budget and safety controls](SAFETY.md), [virtual keys](docs/guides/VIRTUAL_KEYS_GUIDE.md)
  and opt-in [signed budget alerts](docs/guides/BUDGET_ALERTS_GUIDE.md) for spending thresholds.
- **Explore the implementation:** [API surface](ARCHITECTURE.md#api-surface),
  [feature guides](docs/guides/) and the [offline advisor catalog](docs/ADVISOR_CATALOG.md).

[Contributing and quality gates](CONTRIBUTING.md#quality-gates) ·
[Security policy](SECURITY.md) · [Changelog](CHANGELOG.md) · [Apache-2.0 license](LICENSE)
