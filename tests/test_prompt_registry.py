"""Unit tests for the durable SQLite versioned prompt template registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from router.prompt_registry import (
    InvalidPromptError,
    PromptAlreadyExistsError,
    PromptNotFoundError,
    PromptRegistry,
    PromptTemplateMessage,
    PromptVariableError,
    compute_prompt_digest,
    extract_variables,
)
from router.schemas import ChatMessage, RoutingStrategyName


def _messages() -> list[PromptTemplateMessage]:
    return [
        PromptTemplateMessage(role="system", content="You are a {{tone}} support triage agent."),
        PromptTemplateMessage(role="user", content="Ticket from {{customer}}: {{issue}}"),
    ]


def test_create_publish_promote_rollback_and_persist(tmp_path: Path) -> None:
    """Versions are immutable, labels promote/roll back atomically, and state persists."""
    db_path = tmp_path / "prompts.sqlite3"
    registry = PromptRegistry(db_path)

    summary, v1 = registry.create_prompt(
        "support-triage",
        _messages(),
        description="Classify and triage incoming customer tickets",
        tags=["support", "triage"],
        defaults={"tone": "concise"},
        model="gpt-6.3-astra",
        strategy=RoutingStrategyName.RULE_BASED,
        max_tokens=256,
        temperature=0.2,
        labels=["production"],
        changelog="Initial v1 template",
        created_by="platform-team",
    )
    assert summary.latest_version == 1
    assert summary.labels == {"production": 1}
    assert v1.variables == ("customer", "issue", "tone")
    assert len(v1.digest) == 64

    with pytest.raises(PromptAlreadyExistsError):
        registry.create_prompt("support-triage", _messages())

    summary_v2, v2 = registry.publish_version(
        "support-triage",
        [
            PromptTemplateMessage(
                role="system", content="You are an empathetic {{tone}} escalation specialist."
            ),
            PromptTemplateMessage(role="user", content="Customer {{customer}} reports: {{issue}}"),
        ],
        defaults={"tone": "thorough"},
        model="claude-opus-5-5",
        strategy=RoutingStrategyName.FAILOVER_PRIORITY,
        max_tokens=512,
        labels=["staging"],
        changelog="Switch escalation specialist to Claude Opus 5.5",
    )
    assert summary_v2.latest_version == 2
    assert summary_v2.labels == {"production": 1, "staging": 2}
    assert v2.digest != v1.digest

    # Default resolution follows the pinned ``production`` label (v1), not latest (v2).
    resolved, used_label = registry.resolve("support-triage")
    assert (resolved.version, used_label) == (1, "production")

    # Promote v2 to production, then immediately roll back to v1.
    promoted = registry.set_label("support-triage", "production", 2)
    assert promoted.labels["production"] == 2
    assert registry.resolve("support-triage")[0].version == 2

    rolled_back = registry.set_label("support-triage", "production", 1)
    assert rolled_back.labels["production"] == 1

    # Reopen from disk and verify v1 stayed bit-for-bit immutable.
    reopened = PromptRegistry(db_path)
    loaded_summary, versions = reopened.get_prompt("support-triage")
    assert loaded_summary.labels == {"production": 1, "staging": 2}
    assert [v.version for v in versions] == [2, 1]
    assert reopened.get_version("support-triage", 1).digest == v1.digest


def test_render_is_single_pass_and_never_reexpands_user_values(tmp_path: Path) -> None:
    """User-supplied values containing ``{{var}}`` must stay literal, preventing injection."""
    registry = PromptRegistry(tmp_path / "prompts.sqlite3")
    registry.create_prompt(
        "safe-render",
        [
            PromptTemplateMessage(
                role="user", content="Primary={{first}} Secondary={{second}}"
            )
        ],
    )

    rendered = registry.render(
        "safe-render",
        {"first": "literal {{second}} stays raw", "second": "SECRET"},
        extra_messages=[ChatMessage(role="user", content="Follow-up question.")],
    )

    assert [m.content for m in rendered.messages] == [
        "Primary=literal {{second}} stays raw Secondary=SECRET",
        "Follow-up question.",
    ]


def test_render_rejects_missing_and_unknown_variables(tmp_path: Path) -> None:
    """Missing required variables and misspelled extra variables raise PromptVariableError."""
    registry = PromptRegistry(tmp_path / "prompts.sqlite3")
    registry.create_prompt("strict-vars", _messages(), defaults={"tone": "calm"})

    with pytest.raises(PromptVariableError) as missing_exc:
        registry.render("strict-vars", {"customer": "Acme"})
    assert missing_exc.value.missing == ("issue",)

    with pytest.raises(PromptVariableError) as unknown_exc:
        registry.render(
            "strict-vars", {"customer": "Acme", "issue": "502", "typo_key": "oops"}
        )
    assert unknown_exc.value.unknown == ("typo_key",)


def test_resolve_rejects_both_version_and_label_and_handles_missing(tmp_path: Path) -> None:
    """Specifying both version and label fails; unlabeled prompt falls back to latest."""
    registry = PromptRegistry(tmp_path / "prompts.sqlite3")
    registry.create_prompt("unlabeled", [PromptTemplateMessage(role="user", content="Hi {{name}}")])
    registry.publish_version(
        "unlabeled", [PromptTemplateMessage(role="user", content="Hello {{name}}!")]
    )

    latest, label = registry.resolve("unlabeled")
    assert (latest.version, label) == (2, None)

    with pytest.raises(InvalidPromptError):
        registry.resolve("unlabeled", version=1, label="production")
    with pytest.raises(PromptNotFoundError):
        registry.resolve("unlabeled", label="production")
    with pytest.raises(PromptNotFoundError):
        registry.get_version("unlabeled", 99)


def test_validation_guards_and_digest_determinism(tmp_path: Path) -> None:
    """Bad ids/defaults fail loudly and identical payloads share the same SHA-256 digest."""
    registry = PromptRegistry(tmp_path / "prompts.sqlite3")
    with pytest.raises(InvalidPromptError):
        registry.create_prompt("Bad ID!", _messages())
    with pytest.raises(InvalidPromptError):
        registry.create_prompt("ok-id", _messages(), defaults={"undeclared": "x"})

    msgs = [PromptTemplateMessage(role="user", content="Hi {{ a }} and {{b}}")]
    assert extract_variables(msgs) == ("a", "b")
    d1 = compute_prompt_digest(msgs, {"a": "1"}, "gpt-6.3-astra", None, 128, 0.5)
    d2 = compute_prompt_digest(msgs, {"a": "1"}, "gpt-6.3-astra", None, 128, 0.5)
    assert d1 == d2
