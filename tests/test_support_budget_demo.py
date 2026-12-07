"""Exercise the README's loopback demo without using the operator's stores."""

import subprocess  # noqa: S404
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_support_demo_matches_readme_and_preserves_existing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the published scenario, then ensure a rerun cannot replace its receipt."""
    operator_audit = tmp_path / "operator-audit.jsonl"
    operator_audit.write_text("existing operator record\n", encoding="utf-8")
    monkeypatch.setenv("NEXUS_AUDIT_LOG_PATH", str(operator_audit))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    (tmp_path / ".env").write_text("NEXUS_AUTH_MODE=virtual_keys\n", encoding="utf-8")

    command = [
        sys.executable,
        str(ROOT / "scripts/support_budget_demo.py"),
        "--output",
        "demo-runs/support",
    ]
    first = subprocess.run(  # noqa: S603
        command, cwd=tmp_path, capture_output=True, text=True, timeout=30, check=True
    )
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"```text\n{first.stdout}```" in readme
    assert operator_audit.read_text(encoding="utf-8") == "existing operator record\n"

    receipt = tmp_path / "demo-runs/support/receipt.json"
    original = receipt.read_bytes()
    again = subprocess.run(  # noqa: S603
        command, cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False
    )
    assert again.returncode == 2 and "already exists" in again.stderr
    assert receipt.read_bytes() == original
