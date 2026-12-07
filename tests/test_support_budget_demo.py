"""Exercise the README's loopback demo without using the operator's stores."""

import json
import os
import subprocess  # noqa: S404
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("audit_setting", "provider_overrides"),
    [
        pytest.param("NEXUS_AUDIT_LOG_PATH", {}, id="uppercase"),
        pytest.param("nexus_audit_log_path", {}, id="lowercase-audit"),
        pytest.param("NeXuS_AuDiT_LoG_PaTh", {}, id="mixed-case-audit"),
        pytest.param("NEXUS_AUDIT_LOG_PATH", {"ReQuEsT_TiMeOuT_SeCoNdS": "0"}, id="mixed-timeout"),
    ],
)
def test_support_demo_matches_readme_and_preserves_existing_state(
    tmp_path: Path, audit_setting: str, provider_overrides: dict[str, str]
) -> None:
    """Run the published scenario, then ensure a rerun cannot replace its receipt."""
    operator_audit = tmp_path / "operator-audit.jsonl"
    sentinel = b'{"sentinel":"synthetic"}\n'
    operator_audit.write_bytes(sentinel)
    # Keep real operator paths and credentials out of the child even if isolation regresses.
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ} | {
        "PYTHONPATH": str(ROOT / "src"),
        "TMPDIR": str(tmp_path),
        audit_setting: str(operator_audit),
        **provider_overrides,
    }
    (tmp_path / ".env").write_text("NEXUS_AUTH_MODE=virtual_keys\n", encoding="utf-8")

    command = [
        sys.executable,
        str(ROOT / "scripts/support_budget_demo.py"),
        "--output",
        "demo-runs/support",
    ]
    first = subprocess.run(  # noqa: S603
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert operator_audit.read_bytes() == sentinel
    assert first.returncode == 0, first.stderr
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"```text\n{first.stdout}```" in readme

    receipt = tmp_path / "demo-runs/support/receipt.json"
    original = receipt.read_bytes()
    calls = json.loads(original)["calls"]
    audit = (receipt.parent / "migrations/audit-log.jsonl").read_text(encoding="utf-8")
    assert [json.loads(row)["request_id"] for row in audit.splitlines()] == [
        calls[step]["body"]["router"]["request_id"] for step in ("faq", "escalation")
    ]
    again = subprocess.run(  # noqa: S603
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert again.returncode == 2 and "already exists" in again.stderr
    assert receipt.read_bytes() == original
