"""Integration tests for ``/v1/prompts`` and ``prompt_id`` on ``/v1/chat/completions``."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import api.main as main
from adapters.base import BaseProviderAdapter
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry
from cache.response_cache import ResponseCache
from router.config import RouterSettings
from router.engine import NexusRouter
from router.prompt_registry import PromptRegistry
from router.schemas import AuditRecord
from safety.gateway_guards import GatewayGuardService
from safety.idempotency import IdempotencyStore
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter
from safety.virtual_keys import KeyRateLimiter, VirtualKeyStore

MASTER_SECRET = "nexus-master-secret-for-prompt-registry-tests"  # noqa: S105
MASTER_HEADERS = {"Authorization": f"Bearer {MASTER_SECRET}"}


class _Harness:
    def __init__(self, client: TestClient, audit_path: Path, settings: RouterSettings) -> None:
        self.client = client
        self.audit_path = audit_path
        self.settings = settings

    def audit_records(self) -> list[AuditRecord]:
        if not self.audit_path.exists():
            return []
        return [
            AuditRecord.model_validate_json(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


HarnessFactory = Callable[..., _Harness]


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HarnessFactory:
    """Build an isolated FastAPI TestClient wired to mock providers and a fresh prompt DB."""

    def _build(*, auth_mode: str = "open") -> _Harness:
        settings = RouterSettings(
            _env_file=None,
            audit_log_path=str(tmp_path / "audit-log.jsonl"),
            spend_ledger_path=str(tmp_path / "spend-ledger.sqlite3"),
            idempotency_path=str(tmp_path / "idempotency.sqlite3"),
            feedback_path=str(tmp_path / "feedback.sqlite3"),
            prompts_path=str(tmp_path / "prompts.sqlite3"),
            virtual_keys_path=str(tmp_path / "virtual-keys.sqlite3"),
            auth_mode=auth_mode,  # type: ignore[arg-type]
            master_key=SecretStr(MASTER_SECRET) if auth_mode == "virtual_keys" else None,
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
        vk_store = VirtualKeyStore(settings.virtual_keys_path)
        vk_limiter = KeyRateLimiter()

        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr(main, "get_adapter_registry", lambda: registry)
        monkeypatch.setattr(main, "get_router", lambda: router)
        monkeypatch.setattr(main, "get_response_cache", lambda: ResponseCache(enabled=False))
        monkeypatch.setattr(main, "get_gateway_guards", lambda: guards)
        monkeypatch.setattr(main, "get_spend_ledger", lambda: ledger)
        monkeypatch.setattr(main, "get_prompt_registry", lambda: prompts)
        monkeypatch.setattr(main, "get_virtual_key_store", lambda: vk_store)
        monkeypatch.setattr(main, "get_key_rate_limiter", lambda: vk_limiter)
        return _Harness(TestClient(main.app), Path(settings.audit_log_path), settings)

    return _build


def _sample_prompt(model: str = "gpt-6.3-astra") -> dict[str, Any]:
    return {
        "id": "support-triage",
        "description": "Triage customer support escalations",
        "tags": ["support", "triage"],
        "messages": [
            {"role": "system", "content": "Respond in {{tone}} style for {{tier}} accounts."},
            {
                "role": "user",
                "content": (
                    "Design a multi-region failover strategy for {{customer}} after incident "
                    "{{summary}}: compare active-active, active-passive, and pilot-light "
                    "architectures, analyze cost, latency, and consistency trade-offs, and "
                    "recommend one with a phased rollout plan."
                ),
            },
        ],
        "defaults": {"tone": "concise", "tier": "enterprise"},
        "model": model,
        "strategy": "rule-based",
        "max_tokens": 256,
        "temperature": 0.2,
        "labels": ["production"],
        "changelog": "Initial release",
    }


def test_prompt_lifecycle_render_chat_promotion_rollback_and_audit(
    gateway: HarnessFactory,
) -> None:
    """Full lifecycle: create v1, dry-run render, execute chat, publish v2, promote, rollback."""
    app = gateway()

    created = app.client.post("/v1/prompts", json=_sample_prompt())
    assert created.status_code == 201, created.text
    v1_data = created.json()
    v1_digest = v1_data["version"]["digest"]
    assert v1_data["prompt"]["labels"] == {"production": 1}
    assert v1_data["version"]["variables"] == ["customer", "summary", "tier", "tone"]

    # List with tag filter + retrieve detail.
    listed = app.client.get("/v1/prompts", params={"tag": "support"})
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    detail = app.client.get("/v1/prompts/support-triage")
    assert detail.status_code == 200
    assert len(detail.json()["versions"]) == 1

    # Dry-run render previews resolved messages and defaults without writing audit rows.
    preview = app.client.post(
        "/v1/prompts/support-triage/render",
        json={"variables": {"customer": "Acme", "summary": "EU gateway 503"}},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["version"] == 1
    assert preview.json()["label"] == "production"
    assert preview.json()["digest"] == v1_digest
    assert preview.json()["messages"][0]["content"] == (
        "Respond in concise style for enterprise accounts."
    )
    assert app.audit_records() == []

    # Execute /v1/chat/completions directly via prompt_id (omitting messages).
    chat_v1 = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Acme", "summary": "EU gateway 503"},
        },
    )
    assert chat_v1.status_code == 200, chat_v1.text
    assert chat_v1.json()["model"] == "gpt-6.3-astra"
    assert chat_v1.headers["x-nexus-prompt-id"] == "support-triage"
    assert chat_v1.headers["x-nexus-prompt-version"] == "1"
    assert chat_v1.headers["x-nexus-prompt-digest"] == v1_digest

    # Publish v2 bound to Claude Opus 5.5 under staging, then promote to production.
    v2_body = {
        "messages": [
            {"role": "system", "content": "Provide a compliance-safe {{tone}} briefing."},
            {
                "role": "user",
                "content": (
                    "Design a multi-region failover strategy for {{customer}} after incident "
                    "{{summary}}: compare active-active, active-passive, and pilot-light "
                    "architectures, analyze cost, latency, and consistency trade-offs, and "
                    "recommend one with a phased rollout plan."
                ),
            },
        ],
        "defaults": {"tone": "executive"},
        "model": "claude-opus-5-5",
        "strategy": "rule-based",
        "max_tokens": 384,
        "labels": ["staging"],
        "changelog": "Upgrade to Claude Opus 5.5 for executive briefings",
    }
    v2 = app.client.post("/v1/prompts/support-triage/versions", json=v2_body)
    assert v2.status_code == 201, v2.text
    v2_digest = v2.json()["version"]["digest"]

    promote = app.client.put("/v1/prompts/support-triage/labels/production", json={"version": 2})
    assert promote.status_code == 200
    assert promote.json()["labels"] == {"production": 2, "staging": 2}

    # Execute production (now v2) and verify caller model override works too.
    chat_v2 = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Globex", "summary": "Replica lag"},
        },
    )
    assert chat_v2.status_code == 200, chat_v2.text
    assert chat_v2.json()["model"] == "claude-opus-5-5"
    assert chat_v2.headers["x-nexus-prompt-version"] == "2"
    assert chat_v2.headers["x-nexus-prompt-digest"] == v2_digest

    # Instant rollback of production to v1.
    rollback = app.client.put("/v1/prompts/support-triage/labels/production", json={"version": 1})
    assert rollback.status_code == 200
    chat_rb = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Initech", "summary": "TLS expiry"},
            "model": "gemini-4-neon",
        },
    )
    assert chat_rb.status_code == 200
    assert chat_rb.json()["model"] == "gemini-4-neon"
    assert chat_rb.headers["x-nexus-prompt-version"] == "1"

    # Durable audit trail carries exact prompt provenance for every call.
    records = app.audit_records()
    assert [(r.prompt_id, r.prompt_version, r.prompt_digest) for r in records] == [
        ("support-triage", 1, v1_digest),
        ("support-triage", 2, v2_digest),
        ("support-triage", 1, v1_digest),
    ]


def test_prompt_streaming_and_error_handling(gateway: HarnessFactory) -> None:
    """Streaming requests emit provenance headers; invalid prompt payloads return OpenAI 400/404."""
    app = gateway()
    assert app.client.post("/v1/prompts", json=_sample_prompt()).status_code == 201

    # Reject unknown catalog model on create.
    bad_model = app.client.post("/v1/prompts", json=_sample_prompt(model="nonexistent-model"))
    assert bad_model.status_code == 400
    assert bad_model.json()["error"]["param"] == "model"

    # Reject prompt_variables without prompt_id.
    orphan = app.client.post(
        "/v1/chat/completions",
        json={
            "messages": [{"role": "user", "content": "Hi"}],
            "prompt_variables": {"customer": "Acme"},
        },
    )
    assert orphan.status_code == 400
    assert orphan.json()["error"]["param"] == "prompt_id"

    # Missing required template variable -> 400 prompt_variable_error.
    missing = app.client.post(
        "/v1/chat/completions",
        json={"prompt_id": "support-triage", "prompt_variables": {"customer": "Acme"}},
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "prompt_variable_error"

    # Unknown prompt -> 404 prompt_not_found.
    unknown = app.client.post("/v1/chat/completions", json={"prompt_id": "does-not-exist"})
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "prompt_not_found"

    # Streaming carries provenance headers and records audit provenance.
    streamed = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Acme", "summary": "Stream test"},
            "stream": True,
        },
    )
    assert streamed.status_code == 200
    assert streamed.headers["x-nexus-prompt-id"] == "support-triage"
    assert streamed.headers["x-nexus-prompt-version"] == "1"
    assert "data: [DONE]" in streamed.text

    # Delete label and delete prompt.
    del_lbl = app.client.delete("/v1/prompts/support-triage/labels/production")
    assert del_lbl.status_code == 200
    assert del_lbl.json()["labels"] == {}
    del_prompt = app.client.delete("/v1/prompts/support-triage")
    assert del_prompt.status_code == 200
    assert del_prompt.json() == {
        "object": "prompt.deleted",
        "id": "support-triage",
        "deleted": True,
    }


def test_virtual_keys_auth_and_model_allowlist_cannot_be_bypassed_by_prompt(
    gateway: HarnessFactory,
) -> None:
    """In virtual_keys mode, writes need master key and template models obey key allowlists."""
    app = gateway(auth_mode="virtual_keys")

    # Unauthenticated calls are refused before any prompt lookup (no 404 probing).
    assert app.client.get("/v1/prompts").status_code == 401
    assert app.client.post("/v1/prompts", json=_sample_prompt()).status_code == 401
    probe = app.client.post("/v1/chat/completions", json={"prompt_id": "missing-id"})
    assert probe.status_code == 401

    # Master key creates a prompt bound to gpt-6.3-astra and issues a Luna-only virtual key.
    assert (
        app.client.post("/v1/prompts", json=_sample_prompt(), headers=MASTER_HEADERS).status_code
        == 201
    )
    issued = app.client.post(
        "/v1/keys",
        json={"alias": "luna-only", "models": ["gpt-6-luna"]},
        headers=MASTER_HEADERS,
    )
    assert issued.status_code == 200, issued.text
    vk_headers = {"Authorization": f"Bearer {issued.json()['key']}"}

    # Virtual key can read and dry-run render prompts, but cannot mutate them.
    assert app.client.get("/v1/prompts", headers=vk_headers).status_code == 200
    assert (
        app.client.post(
            "/v1/prompts/support-triage/render",
            json={"variables": {"customer": "Acme", "summary": "Test"}},
            headers=vk_headers,
        ).status_code
        == 200
    )
    assert (
        app.client.put(
            "/v1/prompts/support-triage/labels/production",
            json={"version": 1},
            headers=vk_headers,
        ).status_code
        == 403
    )

    # Executing a prompt whose bound model (gpt-6.3-astra) is outside the key's allowlist -> 403!
    denied = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Acme", "summary": "Try bypass"},
        },
        headers=vk_headers,
    )
    assert denied.status_code == 403
    assert "gpt-6.3-astra" in json.dumps(denied.json())

    # Overriding model to an allowed model succeeds.
    allowed = app.client.post(
        "/v1/chat/completions",
        json={
            "prompt_id": "support-triage",
            "prompt_variables": {"customer": "Acme", "summary": "Allowed override"},
            "model": "gpt-6-luna",
        },
        headers=vk_headers,
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["model"] == "gpt-6-luna"
