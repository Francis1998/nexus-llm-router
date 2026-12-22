# Versioned Prompt Registry & Managed Templates Guide

`nexus-llm-router` includes a durable, SQLite-backed **Versioned Prompt Registry** (`/v1/prompts`) with immutable versions, environment labels (`production`, `staging`, `canary`), dry-run rendering, and first-class `prompt_id` execution on `POST /v1/chat/completions` with cryptographic SHA-256 audit provenance.

Teams can iterate on prompt templates, bind default models/strategies (such as `gpt-6.3-astra`, `claude-opus-5-5`, `gemini-4-neon`, or `kimi-k3.1-pro`), promote new versions across environments, and roll back instantly without redeploying application services.

![nexus-llm-router Versioned Prompt Registry demo](../../assets/demo/prompt-registry.gif)

*Recorded from a real run of `python scripts/prompt_registry_demo.py` against the FastAPI gateway with mock providers.*

## Why a Gateway-Owned Prompt Registry

- **Zero-deploy iteration & instant rollback**: Publish immutable versions (`v1`, `v2`, ...) and move environment labels (`production`, `staging`) atomically via `PUT /v1/prompts/{prompt_id}/labels/{label}`.
- **Cryptographic audit provenance**: Every completion executed via `prompt_id` records `prompt_id`, `prompt_version`, and its canonical SHA-256 `prompt_digest` in `migrations/audit-log.jsonl` and returns `X-Nexus-Prompt-Id`, `X-Nexus-Prompt-Version`, and `X-Nexus-Prompt-Digest` response headers.
- **Injection-safe single-pass substitution**: `{{variable}}` placeholders are replaced in a single regex pass, so user-supplied values containing `{{other_var}}` are never recursively expanded. Missing required variables and unknown variable keys fail fast with HTTP 400 (`prompt_variable_error`).
- **Full gateway governance**: Prompt-bound models and strategies still pass through virtual-key model allowlists, per-key and per-user USD budgets, rate limits, PII scrubbing, spend ledger accounting, and idempotency.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `NEXUS_PROMPTS_PATH` | `migrations/prompts.sqlite3` | SQLite database file storing prompts, immutable versions, and environment labels. |

In `NEXUS_AUTH_MODE=virtual_keys`:
- **Write operations** (`POST /v1/prompts`, `POST /v1/prompts/{id}/versions`, `PUT/DELETE /v1/prompts/{id}/labels/{label}`, `DELETE /v1/prompts/{id}`) require `NEXUS_MASTER_KEY`.
- **Read & dry-run render** (`GET /v1/prompts*`, `POST /v1/prompts/{id}/render`) admit any active virtual key or the master key.
- **Execution** (`POST /v1/chat/completions` with `prompt_id`) enforces the calling key's model allowlist against the resolved model (caller override or prompt default) so a template can never bypass a virtual key's restrictions.

## Quickstart

### 1. Register a Prompt (`v1`) and Pin `production`

```bash
curl -s -X POST http://localhost:8000/v1/prompts \
  -H "Content-Type: application/json" \
  -d '{
    "id": "support-triage",
    "description": "Triage incoming customer support escalations",
    "tags": ["support", "triage"],
    "messages": [
      {"role": "system", "content": "Respond in {{tone}} style for {{tier}} accounts."},
      {"role": "user", "content": "Triage incident for {{customer}}: {{issue}}"}
    ],
    "defaults": {"tone": "concise", "tier": "enterprise"},
    "model": "gpt-6.3-astra",
    "strategy": "rule-based",
    "max_tokens": 256,
    "temperature": 0.2,
    "labels": ["production"],
    "changelog": "Initial GPT-6.3 Astra triage template"
  }' | jq .
```

### 2. Dry-Run Render (Zero Spend)

Preview rendered messages, resolved defaults, and the version digest without calling any upstream provider:

```bash
curl -s -X POST http://localhost:8000/v1/prompts/support-triage/render \
  -H "Content-Type: application/json" \
  -d '{
    "variables": {"customer": "Acme", "issue": "EU gateway 503"}
  }' | jq .
```

### 3. Execute Directly on `POST /v1/chat/completions`

Callers send `prompt_id` and `prompt_variables` — `messages` is optional (any supplied `messages` are appended after the rendered template messages as follow-up turns):

```bash
curl -i -s -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "prompt_id": "support-triage",
    "prompt_variables": {"customer": "Acme", "issue": "EU gateway 503"}
  }'
```

The response carries provenance headers:

```text
X-Nexus-Prompt-Id: support-triage
X-Nexus-Prompt-Version: 1
X-Nexus-Prompt-Digest: <sha256-hex>
```

**Resolution order**:
1. Explicit `prompt_version` (integer) — pins an exact immutable version.
2. Explicit `prompt_label` (e.g. `"staging"`) — resolves the version currently pinned to that label.
3. Neither supplied — resolves `"production"` if pinned, otherwise the latest published version.

**Override precedence**: Caller-supplied `model`, `X-Router-Strategy`, `max_tokens`/`max_completion_tokens`, and `temperature` override the prompt version's defaults; omitted fields inherit the prompt version's defaults.

### 4. Publish `v2`, Promote, and Roll Back Instantly

```bash
# Publish v2 to staging (bound to Claude Opus 5.5)
curl -s -X POST http://localhost:8000/v1/prompts/support-triage/versions \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [
      {"role": "system", "content": "Write an executive {{tone}} incident brief."},
      {"role": "user", "content": "Incident for {{customer}}: {{issue}}"}
    ],
    "defaults": {"tone": "compliance-ready"},
    "model": "claude-opus-5-5",
    "strategy": "rule-based",
    "labels": ["staging"],
    "changelog": "Upgrade executive briefs to Claude Opus 5.5"
  }' | jq .

# Promote v2 to production
curl -s -X PUT http://localhost:8000/v1/prompts/support-triage/labels/production \
  -H "Content-Type: application/json" \
  -d '{"version": 2}' | jq .

# Instant rollback to v1 if needed
curl -s -X PUT http://localhost:8000/v1/prompts/support-triage/labels/production \
  -H "Content-Type: application/json" \
  -d '{"version": 1}' | jq .
```

### Verify a Rollback Offline

From the repository root with the [development dependencies](../../CONTRIBUTING.md#development-setup) installed, run:

```bash
pytest -q tests/test_prompt_registry_api.py::test_prompt_lifecycle_render_chat_promotion_rollback_and_audit
```

The drill uses mock providers and a temporary SQLite file. It reopens the registry after promotion and again after rollback, without a running server, API keys, or access to your live store. Expect `1 passed` with these results after each reopen:

| After reopening | Default | Explicit requests |
| --- | --- | --- |
| Promote v2 | v2 | `prompt_version: 1` still uses v1 |
| Roll back to v1 | v1 | `prompt_label: "staging"` and `prompt_version: 2` each still use v2 |

To recover a deployment, **move `production` back to the known-good version** as in step 4. Do not delete the label: that would send unpinned traffic to the latest version. After a restart, check that `NEXUS_PROMPTS_PATH` points to the same persistent file and `GET /v1/prompts/support-triage` shows `production: 1`, `staging: 2`, and `latest_version: 2`.

For a fresh chat, match `router.request_id` to `request_id` in the audit log. Compare the three `X-Nexus-Prompt-*` headers with the row's prompt ID, version, and digest, and verify the digest against the published version. If a caller still gets v2, check for an explicit version or staging label before moving `production` again.

## API Reference

| Method & Path | Purpose | Auth (`virtual_keys` mode) |
| --- | --- | --- |
| `POST /v1/prompts` | Create prompt + immutable `v1` | Master key |
| `GET /v1/prompts` | List prompts (`?tag=`, `?limit=`, `?offset=`) | Any valid key |
| `GET /v1/prompts/{prompt_id}` | Prompt metadata, labels, and all versions | Any valid key |
| `POST /v1/prompts/{prompt_id}/versions` | Publish next immutable version `v(N+1)` | Master key |
| `GET /v1/prompts/{prompt_id}/versions/{version}` | Inspect one exact immutable version | Any valid key |
| `PUT /v1/prompts/{prompt_id}/labels/{label}` | Pin or roll back a label to `version` | Master key |
| `DELETE /v1/prompts/{prompt_id}/labels/{label}` | Remove an environment label | Master key |
| `POST /v1/prompts/{prompt_id}/render` | Dry-run render template with variables | Any valid key |
| `DELETE /v1/prompts/{prompt_id}` | Delete prompt, versions, and labels | Master key |

## Audit Log Provenance

Each routed completion using a registered prompt writes `prompt_id`, `prompt_version`, and `prompt_digest` into `migrations/audit-log.jsonl` (requests without `prompt_id` omit these fields so existing audit schemas remain unchanged):

```json
{"request_id":"...","chosen_model":"gpt-6.3-astra","provider":"openai","prompt_id":"support-triage","prompt_version":1,"prompt_digest":"..."}
```

## Regenerating the Demo GIF

```bash
PYTHONPATH=src:scripts python scripts/prompt_registry_demo.py
```
