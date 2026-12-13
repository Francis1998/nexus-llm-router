"""Run a real versioned Prompt Registry demo and render ``assets/demo/prompt-registry.gif``.

Executes real HTTP calls against the FastAPI application (with mock providers
and an isolated temp SQLite database), captures the verbatim terminal transcript,
and renders the animated demo GIF via ``scripts/render_transcript_gif.py``.

Usage::

    PYTHONPATH=src:scripts python scripts/prompt_registry_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from create_demo_gif import save_gif  # noqa: E402
from render_transcript_gif import FRAME_MS, parse_transcript, render_frames  # noqa: E402

import api.main as main  # noqa: E402
from adapters.base import BaseProviderAdapter  # noqa: E402
from adapters.mock import MockProviderAdapter  # noqa: E402
from adapters.registry import AdapterRegistry  # noqa: E402
from cache.response_cache import ResponseCache  # noqa: E402
from router.config import RouterSettings  # noqa: E402
from router.engine import NexusRouter  # noqa: E402
from router.prompt_registry import PromptRegistry  # noqa: E402
from safety.gateway_guards import GatewayGuardService  # noqa: E402
from safety.idempotency import IdempotencyStore  # noqa: E402
from safety.spend_ledger import SpendLedger  # noqa: E402
from safety.tenant_rate_limiter import TenantRateLimiter  # noqa: E402


def run_demo() -> list[str]:
    """Execute a live Prompt Registry session and return transcript lines."""
    lines: list[str] = []
    with tempfile.TemporaryDirectory(prefix="nexus-prompt-demo-") as tmp:
        tmp_path = Path(tmp)
        settings = RouterSettings(
            _env_file=None,
            audit_log_path=str(tmp_path / "audit-log.jsonl"),
            spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
            idempotency_path=str(tmp_path / "idempotency.sqlite3"),
            feedback_path=str(tmp_path / "feedback.sqlite3"),
            prompts_path=str(tmp_path / "prompts.sqlite3"),
            response_cache_enabled=False,
        )
        adapters: dict[str, BaseProviderAdapter] = {
            name: MockProviderAdapter(name)
            for name in ("openai", "anthropic", "google", "moonshot")
        }
        registry = AdapterRegistry(adapters)
        router = NexusRouter(settings, registry)
        guards = GatewayGuardService(
            idempotency_store=IdempotencyStore(settings.idempotency_path),
            tenant_rate_limiter=TenantRateLimiter(capacity=60, refill_per_second=1.0),
        )
        ledger = SpendLedger(settings.spend_ledger_path)
        prompts = PromptRegistry(settings.prompts_path)

        main.get_settings = lambda: settings  # type: ignore[assignment]
        main.get_adapter_registry = lambda: registry  # type: ignore[assignment]
        main.get_router = lambda: router  # type: ignore[assignment]
        main.get_response_cache = lambda: ResponseCache(enabled=False)  # type: ignore[assignment]
        main.get_gateway_guards = lambda: guards  # type: ignore[assignment]
        main.get_spend_ledger = lambda: ledger  # type: ignore[assignment]
        main.get_prompt_registry = lambda: prompts  # type: ignore[assignment]

        client = TestClient(main.app)

        # 1. Register v1 bound to gpt-6.3-astra and label production
        lines.append(
            "$ curl -s -X POST localhost:8000/v1/prompts -d '{\"id\":\"support-triage\","
            "\"model\":\"gpt-6.3-astra\",\"labels\":[\"production\"],...}'"
        )
        r1 = client.post(
            "/v1/prompts",
            json={
                "id": "support-triage",
                "description": "Triage customer support escalations",
                "tags": ["support"],
                "messages": [
                    {"role": "system", "content": "Respond in {{tone}} style."},
                    {
                        "role": "user",
                        "content": (
                            "Design a multi-region failover strategy for {{customer}} after "
                            "incident {{issue}}: compare active-active, active-passive, and "
                            "pilot-light architectures, analyze cost, latency, and consistency "
                            "trade-offs, and recommend one with a phased rollout plan."
                        ),
                    },
                ],
                "defaults": {"tone": "concise"},
                "model": "gpt-6.3-astra",
                "strategy": "rule-based",
                "labels": ["production"],
            },
        )
        assert r1.status_code == 201
        d1 = r1.json()
        lines.append(
            f"HTTP 201 | prompt=support-triage v1 | labels={d1['prompt']['labels']} "
            f"| vars={d1['version']['variables']} | digest={d1['version']['digest'][:12]}"
        )

        # 2. Call /v1/chat/completions using prompt_id (resolves production -> v1)
        lines.append(
            "$ curl -s -X POST localhost:8000/v1/chat/completions -d '{\"prompt_id\":"
            "\"support-triage\",\"prompt_variables\":{\"customer\":\"Acme\",\"issue\":\"503\"}}'"
        )
        c1 = client.post(
            "/v1/chat/completions",
            json={
                "prompt_id": "support-triage",
                "prompt_variables": {"customer": "Acme", "issue": "EU gateway 503"},
            },
        )
        assert c1.status_code == 200
        lines.append(
            f"HTTP 200 | model={c1.json()['model']} | X-Nexus-Prompt-Version="
            f"{c1.headers['x-nexus-prompt-version']} | digest="
            f"{c1.headers['x-nexus-prompt-digest'][:12]}"
        )

        # 3. Publish immutable v2 bound to claude-opus-5-5 and promote to production
        lines.append(
            "$ curl -s -X POST localhost:8000/v1/prompts/support-triage/versions "
            "-d '{\"model\":\"claude-opus-5-5\",\"labels\":[\"production\"],...}'"
        )
        r2 = client.post(
            "/v1/prompts/support-triage/versions",
            json={
                "messages": [
                    {"role": "system", "content": "Write an executive {{tone}} incident brief."},
                    {
                        "role": "user",
                        "content": (
                            "Design a multi-region failover strategy for {{customer}} after "
                            "incident {{issue}}: compare active-active, active-passive, and "
                            "pilot-light architectures, analyze cost, latency, and consistency "
                            "trade-offs, and recommend one with a phased rollout plan."
                        ),
                    },
                ],
                "defaults": {"tone": "compliance-ready"},
                "model": "claude-opus-5-5",
                "strategy": "rule-based",
                "labels": ["production"],
            },
        )
        assert r2.status_code == 201
        d2 = r2.json()
        lines.append(
            f"HTTP 201 | prompt=support-triage v2 | labels={d2['prompt']['labels']} "
            f"| digest={d2['version']['digest'][:12]}"
        )

        # 4. Same caller payload now runs v2 on claude-opus-5-5 with zero client changes
        lines.append(
            "$ curl -s -X POST localhost:8000/v1/chat/completions -d '{\"prompt_id\":"
            "\"support-triage\",\"prompt_variables\":{\"customer\":\"Globex\",\"issue\":\"lag\"}}'"
        )
        c2 = client.post(
            "/v1/chat/completions",
            json={
                "prompt_id": "support-triage",
                "prompt_variables": {"customer": "Globex", "issue": "Replica lag"},
            },
        )
        assert c2.status_code == 200
        lines.append(
            f"HTTP 200 | model={c2.json()['model']} | X-Nexus-Prompt-Version="
            f"{c2.headers['x-nexus-prompt-version']} | digest="
            f"{c2.headers['x-nexus-prompt-digest'][:12]}"
        )

        # 5. Instant zero-deploy rollback of production back to v1
        lines.append(
            "$ curl -s -X PUT localhost:8000/v1/prompts/support-triage/labels/production "
            "-d '{\"version\":1}'"
        )
        rb = client.put("/v1/prompts/support-triage/labels/production", json={"version": 1})
        assert rb.status_code == 200
        lines.append(f"HTTP 200 | rolled back | labels={rb.json()['labels']}")

        # 6. Inspect durable audit log provenance
        lines.append(
            "$ jq -c '{model:.chosen_model,prompt:.prompt_id,v:.prompt_version,"
            "digest:.prompt_digest[0:12]}' migrations/audit-log.jsonl"
        )
        audit_rows = [
            json.loads(row)
            for row in (tmp_path / "audit-log.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        for row in audit_rows:
            compact = {
                "model": row["chosen_model"],
                "prompt": row["prompt_id"],
                "v": row["prompt_version"],
                "digest": row["prompt_digest"][:12],
            }
            lines.append(json.dumps(compact, separators=(",", ":")))

    return lines


def main_cli() -> int:
    """Run the demo, print the transcript, and save ``assets/demo/prompt-registry.gif``."""
    transcript = run_demo()
    for line in transcript:
        print(line)
    output = ROOT / "assets" / "demo" / "prompt-registry.gif"
    steps = parse_transcript(transcript)
    frames = render_frames(
        steps,
        "nexus-llm-router: Versioned Prompt Registry (/v1/prompts -> /v1/chat/completions)",
        width=860,
        rows=20,
        type_steps=3,
        font_size=13,
    )
    save_gif(output, frames, FRAME_MS)
    print(f"Saved {output} ({len(frames)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
