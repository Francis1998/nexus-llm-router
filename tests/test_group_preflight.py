"""Preflight must use the real group policy without connecting to external services."""

import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from api.group_preflight import main

GPT = "gpt-6.3-astra"
KIMI = "kimi-k3.1-pro"
GEMINI = "gemini-4-carbon"


@pytest.fixture(autouse=True)
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    env = {
        "NEXUS_MODEL_GROUPS": json.dumps({"support": [GPT, KIMI, GEMINI]}),
        "OPENAI_API_KEY": "private-provider-value",
        "MOONSHOT_API_KEY": "private-provider-value",
        "GOOGLE_API_KEY": "private-provider-value",
        "NEXUS_AUTH_MODE": "virtual_keys",
        "NEXUS_MASTER_KEY": "private-master-value",
    }
    with (
        patch.dict(os.environ, env, clear=True),
        patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")),
        patch("sqlite3.connect", side_effect=AssertionError("unexpected database access")),
    ):
        yield
    assert not list(tmp_path.iterdir())


def test_empty_allowlist_preserves_group_order(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--models", "[]"]) == 0
    output = capsys.readouterr()
    assert output.out.strip() == f"group:support READY primary={GPT} fallbacks={KIMI},{GEMINI}"
    assert not output.err


def test_first_permitted_member_becomes_primary(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--models", json.dumps([GEMINI, KIMI])]) == 1
    assert capsys.readouterr().out.strip() == (
        f"group:support DEGRADED primary={KIMI} fallbacks={GEMINI} denied=1"
    )


def test_worst_status_wins_and_all_groups_are_reported(capsys: pytest.CaptureFixture[str]) -> None:
    os.environ["NEXUS_MODEL_GROUPS"] = json.dumps(
        {"review": [GEMINI], "draft": [GPT], "support": [GPT, KIMI]}
    )
    os.environ["OPENAI_API_KEY"] = " "
    assert main(["--models", json.dumps([GPT, KIMI])]) == 3
    assert capsys.readouterr().out.splitlines() == [
        "group:review NO_ROUTE primary=- fallbacks=- denied=1",
        "group:draft NO_ROUTE primary=- fallbacks=- missing=openai",
        f"group:support DEGRADED primary={KIMI} fallbacks=- missing=openai",
    ]


@pytest.mark.parametrize("members", [[GPT], [GPT, "gpt-6-luna"]])
def test_one_provider_cannot_cover_its_own_outage(members: list[str]) -> None:
    os.environ["NEXUS_MODEL_GROUPS"] = json.dumps({"only": members})
    assert main([]) == 1


@pytest.mark.parametrize(
    ("groups", "models"),
    [
        ("{}", "[]"),
        ("private-malformed", "[]"),
        (json.dumps({"x": [GPT, GPT]}), "[]"),
        (json.dumps({"x": [GPT, "private-unknown"]}), json.dumps([GPT])),
        (json.dumps({"x": [GPT]}), '["private-unknown"]'),
        (json.dumps({"x": [GPT]}), "private-malformed"),
        (json.dumps({"x": [GPT]}), "null"),
    ],
)
def test_invalid_inputs_are_not_echoed(
    groups: str, models: str, capsys: pytest.CaptureFixture[str]
) -> None:
    os.environ["NEXUS_MODEL_GROUPS"] = groups
    assert main(["--models", models]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert output.err and "private-" not in output.err


def test_stray_argument_is_not_echoed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--key", "private-value"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert output.err and "private-" not in output.err


def test_allowlist_may_name_embedding_models(capsys: pytest.CaptureFixture[str]) -> None:
    """Such a virtual key is valid, but an embedding model never serves a chat group."""
    assert main(["--models", json.dumps(["text-embedding-3-small", KIMI])]) == 1
    assert capsys.readouterr().out.strip() == (
        f"group:support DEGRADED primary={KIMI} fallbacks=- denied=2"
    )
