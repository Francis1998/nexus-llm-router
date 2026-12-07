# Quickstart

## 1. Install

From the repository root with Python 3.11 or newer:

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
```

## 2. Route two tickets without keys

```bash
python scripts/support_budget_demo.py --output demo-runs/support
python -m json.tool --json-lines demo-runs/support/migrations/audit-log.jsonl
```

The demo sends real HTTP requests to a loopback server backed by mock providers.
It records a FAQ, its retry, an escalation and a budget refusal in `receipt.json`.
Only the two settled completions have audit rows. See the [reviewer's
walkthrough](docs/guides/SUPPORT_DESK_DEMO.md) to join them by request ID.
Omit `--output` for another run without replacing your evidence.

## 3. Try the API interactively

Start a mock gateway in one terminal; the requests below go in a second terminal.
This server uses the ordinary configured stores (`migrations/` by default), not
the completed demo's directory. No `.env` or provider keys are needed.

```bash
python scripts/serve_mock.py --port 8000
```

Health:

```bash
curl http://localhost:8000/health
```

Chat completion:

```bash
curl -s http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer local-key" \
  -H "X-Router-Strategy: classifier" \
  -d '{"messages":[{"role":"user","content":"Design a robust async retry policy."}],"max_completion_tokens":128,"user":"demo"}'
```

OpenAI Responses API (works with `client.responses.create(...)` in the OpenAI SDKs):

```bash
curl -s http://localhost:8000/v1/responses \
  -H "Content-Type: application/json" \
  -H "X-Router-Strategy: cost-optimal" \
  -d '{"instructions":"Be terse.","input":"Summarize our refund policy.","max_output_tokens":128}'
```

Anthropic Messages API (works with `anthropic.Anthropic(base_url="http://localhost:8000")`; text and client tool use):

```bash
curl -s http://localhost:8000/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: <your-nexus-key>" \
  -d '{"model":"claude-haiku-5-5","max_tokens":128,"system":"Be terse.","messages":[{"role":"user","content":"Summarize our refund policy."}]}'
```

Anthropic tool use, the request shape Claude Code sends (the answer carries a
`tool_use` block and `stop_reason: "tool_use"`; reply with a `tool_result`):

```bash
curl -s http://localhost:8000/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: <your-nexus-key>" \
  -d '{"model":"claude-opus-5-5","max_tokens":256,"tools":[{"name":"get_weather","input_schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}],"messages":[{"role":"user","content":"What is the weather in Paris?"}]}'
```

Run Claude Code through nexus on any provider (see
[docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md](docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md)
for model mapping and virtual keys):

```bash
ANTHROPIC_BASE_URL=http://localhost:8000 ANTHROPIC_AUTH_TOKEN=<your-nexus-key> \
  CLAUDE_CODE_DISABLE_THINKING=1 CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 \
  ANTHROPIC_MODEL=gpt-6.2-sol claude
```

For SDK calls, streaming and supported fields, see the [OpenAI SDK
example](docs/guides/RESPONSES_API_GUIDE.md#official-openai-python-sdk) and
[Anthropic Messages guide](docs/guides/ANTHROPIC_MESSAGES_API_GUIDE.md).
To opt into networked inference instead, [run the live gateway](#run-with-real-providers).

Rate an answer, then let feedback steer routing (`router.request_id` comes from
the chat completion; send the same API key and `X-Tenant-Id` as that request):

```bash
curl -s http://localhost:8000/v1/feedback \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer local-key" \
  -d '{"request_id":"<router.request_id>","value":true,"comment":"Clear and correct."}'
curl -s "http://localhost:8000/v1/feedback/summary?group_by=model" -H "Authorization: Bearer local-key"
```

Send `X-Router-Strategy: feedback-aware` to route by that feedback once enough
has been collected; see [docs/guides/FEEDBACK_LOOP_GUIDE.md](docs/guides/FEEDBACK_LOOP_GUIDE.md).

Give each team its own key, budget, and model list (virtual keys). Restart with
a master key and enforcement on, issue a key, and call with it:

```bash
export NEXUS_MASTER_KEY=$(openssl rand -hex 32) NEXUS_KEY_HASH_PEPPER=$(openssl rand -hex 32)
NEXUS_AUTH_MODE=virtual_keys PYTHONPATH=src python scripts/serve_mock.py --port 8000 &
curl -s http://localhost:8000/v1/keys \
  -H "Authorization: Bearer $NEXUS_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"alias":"search-team","models":["gpt-6.2-sol"],"max_budget_usd":5,"budget_duration":"1d","rpm_limit":60}'
# copy "key" from the response (it is shown only once), then:
curl -s http://localhost:8000/v1/key/info -H "Authorization: Bearer <key>"
```

Requests without an issued key now get 401, models outside the key's list 403,
an exhausted daily budget 402, and a revoked key (`DELETE /v1/keys/<id>`) 401;
see [docs/guides/VIRTUAL_KEYS_GUIDE.md](docs/guides/VIRTUAL_KEYS_GUIDE.md).

Get warned before a key's budget runs out (budget alerts, off by default). Run
the signature-verifying receiver from
[docs/guides/BUDGET_ALERTS_GUIDE.md](docs/guides/BUDGET_ALERTS_GUIDE.md#quickstart-with-a-local-receiver)
on port 8787, restart nexus with alerts pointed at it, and send a signed test
event (the two `ALLOW_*` opt-ins are for a local `http` receiver only):

```bash
export NEXUS_BUDGET_ALERT_WEBHOOK_SECRET=whsec_$(python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())")
NEXUS_AUTH_MODE=virtual_keys NEXUS_BUDGET_ALERTS_ENABLED=true \
NEXUS_BUDGET_ALERT_WEBHOOK_URLS='["http://127.0.0.1:8787/hooks/budget"]' \
NEXUS_BUDGET_ALERT_ALLOW_INSECURE_HTTP=true NEXUS_BUDGET_ALERT_ALLOW_PRIVATE_TARGETS=true \
PYTHONPATH=src python scripts/serve_mock.py --port 8000 &
curl -s -X POST http://localhost:8000/v1/alerts/test -H "Authorization: Bearer $NEXUS_MASTER_KEY"
```

Keys created with `"soft_budget_usd"` and `"alert_thresholds": [50, 80]` then
send `budget.threshold_crossed`, `budget.soft_limit_crossed`, and (on the
first 402) `budget.exhausted` once per budget window;
`GET /v1/keys/<id>/alerts` shows each alert's delivery status.

Tool calling: offer a function, get `choices[0].message.tool_calls` back
(`finish_reason: "tool_calls"`), run the function yourself, and send its result
as a `role: "tool"` message together with the assistant turn (nexus never
executes tools). With virtual keys enforced, send an issued key instead of
`local-key`:

```bash
TOOLS='[{"type":"function","function":{"name":"get_weather","description":"Current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string","examples":["Paris"]}},"required":["city"]}}}]'
curl -s http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer local-key" \
  -d '{"messages":[{"role":"user","content":"What is the weather in Paris?"}],"tools":'"$TOOLS"'}'
curl -s http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer local-key" \
  -d '{"messages":[{"role":"user","content":"What is the weather in Paris?"},{"role":"assistant","content":null,"tool_calls":[{"id":"<tool_calls[0].id>","type":"function","function":{"name":"get_weather","arguments":"{\"city\": \"Paris\"}"}}]},{"role":"tool","tool_call_id":"<tool_calls[0].id>","content":"{\"temp_c\": 18, \"sky\": \"clear\"}"}],"tools":'"$TOOLS"'}'
```

The same request works whichever provider the strategy picks (OpenAI through
the Responses API, Anthropic, Gemini, or Kimi), and streams with `"stream": true`;
see [docs/guides/TOOL_CALLING_GUIDE.md](docs/guides/TOOL_CALLING_GUIDE.md).

## 4. Run the quality gates

```bash
ruff check src/ tests/ scripts/
mypy src/
pytest tests/ -v
```

## Run with real providers

Stop the mock server on port 8000. Create `.env` from [`.env.example`](.env.example)
if you don't have one, then set the credentials for the providers you intend to use.

```bash
PYTHONPATH=src uvicorn api.main:app --host 127.0.0.1 --port 8000
```

This server uses the live adapters and can incur charges. `GET /health` checks
for configured credentials, not a successful upstream request. Read the
[provider settings](CONFIGURATION.md#provider-credentials) and
[access controls](SAFETY.md#virtual-keys) before exposing it beyond loopback.

For the local monitoring stack, `docker compose up --build` also starts
Prometheus (port 9090) and Grafana (3000) alongside the router (8000). Review
the [Compose file](docker-compose.yml) before use: the published ports and
anonymous Grafana admin access are intended for local development.
