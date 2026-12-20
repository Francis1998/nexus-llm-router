# Named model groups

Give clients one name, `group:support`, and keep the preferred model and its
fallbacks in the gateway. A second group, `group:review`, can insist on one
model. If that model is unavailable or unaffordable, the gateway refuses the
request rather than trying another model in the catalog.

![A short support answer uses GPT, a larger request falls back to Kimi, and a single-model review group refuses the same larger request. Only two calls settle.](../../assets/demo/model-groups.gif)

## Reproduce the recording without keys

From the repository root, with Python 3.11 or later:

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
PYTHONPATH=src python scripts/model_groups_demo.py
```

The [recorder](../../scripts/model_groups_demo.py) sends HTTP requests through
FastAPI's in-process client with mock adapters, a temporary ledger and a
`$0.001` budget. It checks the results, prints the request summaries and
rewrites the GIF above. Only the provider replies, usage and settled prices
are simulated. The budget forecast uses catalog prices.

## Start a gateway and choose a group

In a clean development checkout, start the mock server with two groups:

```bash
export NEXUS_MODEL_GROUPS='{"support":["gpt-6.3-astra","kimi-k3.1-pro"],"review":["gpt-6.3-astra"]}'
NEXUS_BUDGET_CAP_USD=0.001 python scripts/serve_mock.py --port 8000
```

In a second terminal, send the same ticket with different output limits:

```bash
route() {
  curl -sS http://127.0.0.1:8000/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"group:$1\",\"max_tokens\":$2,\"messages\":[{\"role\":\"user\",\"content\":\"Summarize the ticket.\"}]}" \
    -w '\nHTTP %{http_code}\n'
}
route support 8
route support 64
route review 64
route missing 8
curl -sS http://127.0.0.1:8000/v1/spend
```

| Request | Expected result on a fresh mock server |
| --- | --- |
| `support 8` | 200, `gpt-6.3-astra`. The preferred model fits. |
| `support 64` | 200, `kimi-k3.1-pro`. The higher output forecast rules out GPT. |
| `review 64` | 402. GPT is the only member; Kimi is not an option. |
| `missing 8` | 400. An unknown group never becomes an automatic routing hint. |

Check `model` and `router.rationale` in the Chat response. Match
`router.request_id` to the JSONL row in `migrations/audit-log.jsonl`. The
successful rows show `RESPONDED`, the group in `rationale` and the serving
model in `chosen_model`. `GET /v1/spend` shows two new completions under
the concrete IDs in `by_model`, not under `group:support`. The interactive
server uses the normal persistent stores, so earlier runs can affect totals.

## Use the same name from other clients

Set the SDK's `model` field to `group:support`; no custom header is needed.
For example, these use the Responses and Anthropic Messages APIs on the same
mock server:

```bash
curl -sS http://127.0.0.1:8000/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"group:support","input":"List the next steps.","max_output_tokens":16}'
curl -sS -N http://127.0.0.1:8000/v1/messages \
  -H 'Content-Type: application/json' \
  -d '{"model":"group:support","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"List the next steps."}]}'
```

`stream: true` works on all three APIs. Fallback stops after the first text
chunk. Tool requests still require a tool-capable member; the gateway won't
borrow one from another group. `/v1/messages/count_tokens` checks the group
and key without dispatching or charging.

## Configure and operate a pool

- `NEXUS_MODEL_GROUPS` is a JSON object, default `{}`. Use case-sensitive
  names of 1–64 ASCII letters, digits, dots, underscores or hyphens, starting
  with a letter or digit. Omit `group:` from the configuration keys.
- Specify **one to four distinct IDs** from the active catalog: one preferred
  model and up to three fallbacks. Check `GET /v1/models` with an unrestricted
  credential. Groups aren't extra catalog models. Empty lists, duplicates,
  nested groups and unknown or former IDs fail startup. `group:` is reserved
  even when no groups are configured. Neither side of `NEXUS_MESSAGES_MODEL_MAP`
  can use that prefix.
- A group selects [failover-priority](FAILOVER_PRIORITY_GUIDE.md) instead of
  the default strategy, including its domain preferences. Omit
  `X-Router-Strategy` or set it to `failover-priority`; any other explicit
  strategy, including one inherited from a registered prompt, returns 400.
  Ordinary requests still use their usual strategies and global priority list.
- The router picks the first eligible member whose provider circuit permits
  traffic. The [health scoreboard](FALLBACK_SCOREBOARD_GUIDE.md) can reorder
  the remaining members. Price, budget, circuit and tool checks still apply.
  Provider failures with no successful fallback return 503; client request
  rejections such as an upstream 400 stop the chain. See [failure semantics](../../SAFETY.md#failure-semantics)
  for streaming errors and other statuses.
- For live traffic, configure credentials for the selected providers and
  [start the normal gateway](../../README.md#run-with-real-providers) with
  the same group JSON and your own budget, not the demo cap. Change a pool
  by editing that JSON and restarting every worker. Roll back by restoring
  the previous JSON and restarting. Migrate callers before removing a name.

## Restrict a key and understand retries

In [virtual-key mode](VIRTUAL_KEYS_GUIDE.md), send `Authorization: Bearer
<issued-key>` on the examples. Put **concrete IDs**, not group names, in the
key's `models` list. A key allowing only `kimi-k3.1-pro` goes straight to
Kimi for `group:support` and gets 403 for `group:review`. A key that also
allows Claude still can't reach Claude through either group. A group is a
caller-selected route, not an access control: use the key allowlist to
restrict callers who omit it.

An unknown group or strategy conflict returns 400 (`invalid_model_group` on
Responses); no overlap returns 403 (`no_eligible_model`). Both happen before
RPM consumption, idempotency replay or streaming. Chat returns `detail`;
Messages uses its Anthropic error envelope.

Group cache entries and `Idempotency-Key` replays are scoped to the group
name and ordered eligible members in addition to the normal caller scope.
Reusing a key with the same eligible pool can replay a settled result. A
different group, reordering the eligible members, or removing one from the
key's allowlist changes the scope and **can cause a new billable request**.
Finish in-flight retries before changing a pool across workers.
