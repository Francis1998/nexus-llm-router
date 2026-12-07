"""Repository integrity checks against documentation and config drift."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_required_documentation_exists() -> None:
    """Core documentation referenced by README should exist."""
    required_docs = [
        "README.md",
        "ARCHITECTURE.md",
        "CONFIGURATION.md",
        "QUICKSTART.md",
        "SAFETY.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CHANGELOG.md",
        "LICENSE",
    ]
    for doc_path in required_docs:
        assert (REPO_ROOT / doc_path).exists(), f"missing required doc: {doc_path}"


def test_readme_points_to_the_demo_and_operational_guidance() -> None:
    """Preserve the runnable entrypoint and check the guides that own the reference material."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for marker in ("OpenAI-compatible", "python scripts/support_budget_demo.py", "Apache-2.0"):
        assert marker in readme
    references = {
        "docs/guides/USE_CASES.md": ("Cut spend for a support assistant",),
        "QUICKSTART.md#run-with-real-providers": (
            "## Run with real providers",
            "PYTHONPATH=src uvicorn api.main:app",
        ),
        "CONFIGURATION.md#per-request-strategy-selection": (
            "## Per-Request Strategy Selection",
            "X-Router-Strategy",
            "RoutingStrategyName",
        ),
        "CONTRIBUTING.md#quality-gates": ("## Quality Gates", "ruff check", "mypy src/", "pytest"),
        "docs/guides/CLAUDE_CODE_GATEWAY_GUIDE.md": ("`tool_use`", "`tool_result`"),
        "docs/guides/BUDGET_ALERTS_GUIDE.md": ("`budget.threshold_crossed`", "Standard Webhooks"),
    }
    for target, markers in references.items():
        assert f"]({target})" in readme
        guide = (REPO_ROOT / target.partition("#")[0]).read_text(encoding="utf-8")
        for marker in markers:
            assert marker in guide, f"{target} lost {marker}"


def test_ci_targets_supported_python_versions() -> None:
    """CI should not test unsupported Python versions."""
    ci_config = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "3.10" not in ci_config
    assert "3.11" in ci_config
    assert "ruff check src/" in ci_config
    assert "mypy src/" in ci_config


def test_nexus_env_example_keys_are_documented() -> None:
    """Every NEXUS-prefixed environment example key should be documented."""
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    configuration_doc = (REPO_ROOT / "CONFIGURATION.md").read_text(encoding="utf-8")
    nexus_keys = {
        line.split("=", maxsplit=1)[0]
        for line in env_example.splitlines()
        if line.startswith("NEXUS_")
    }

    missing_keys = sorted(key for key in nexus_keys if key not in configuration_doc)
    assert missing_keys == []


def test_dockerfile_uses_production_dependencies() -> None:
    """Production image should not install dev extras."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert ".[dev]" not in dockerfile
    assert "pip install" in dockerfile


def test_quality_gates_count_matches_test_functions() -> None:
    """The contributor guide counts test functions before parametrization."""
    import ast

    test_count = sum(
        1
        for path in (REPO_ROOT / "tests").glob("test_*.py")
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    )
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert f"{test_count:,} test functions" in contributing


def test_readme_keeps_advisor_entries_in_catalog() -> None:
    """Advisor entries belong in docs/ADVISOR_CATALOG.md, not in the README."""
    import re

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    advisor_headings = re.findall(r"^### \w+Advisor[ \t]*$", readme, flags=re.MULTILINE)
    assert advisor_headings == [], (
        "add advisor entries to docs/ADVISOR_CATALOG.md (see CONTRIBUTING.md): "
        f"{advisor_headings[:3]}"
    )


def test_advisor_catalog_index_and_links_resolve() -> None:
    """Every catalog entry is indexed and every relative link or image exists."""
    import re

    catalog_path = REPO_ROOT / "docs" / "ADVISOR_CATALOG.md"
    catalog = catalog_path.read_text(encoding="utf-8")
    entries = re.findall(r"^### (\w+)[ \t]*$", catalog, flags=re.MULTILINE)
    indexed = re.findall(r"^\| \[(\w+)\]\(#", catalog, flags=re.MULTILINE)
    assert entries, "advisor catalog has no entries"
    assert sorted(entries) == sorted(indexed)

    targets = re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", catalog)
    missing = [
        target
        for target in targets
        if not target.startswith("http") and not (catalog_path.parent / target).exists()
    ]
    assert missing == []
