"""Record named model group requests against an isolated, mock-only gateway."""

import json
import os
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from create_demo_gif import save_gif
from fastapi.testclient import TestClient
from render_transcript_gif import FRAME_MS, Step, render_frames
from serve_mock import install_mock_providers

import api.main as main

GROUPS = {"support": ["gpt-6.3-astra", "kimi-k3.1-pro"], "review": ["gpt-6.3-astra"]}
OUTPUT = Path(__file__).resolve().parents[1] / "assets/demo/model-groups.gif"


def record(client: TestClient) -> list[Step]:
    """Show the primary, an affordable fallback, and two pre-dispatch refusals."""
    steps = []
    cases = [
        ("support", 8, 200, "gpt-6.3-astra"),
        ("support", 64, 200, "kimi-k3.1-pro"),
        ("review", 64, 402, None),
        ("missing", 8, 400, None),
    ]
    for name, limit, status, model in cases:
        payload = {
            "model": f"group:{name}",
            "max_tokens": limit,
            "messages": [{"role": "user", "content": "Summarize the ticket."}],
        }
        result = client.post("/v1/chat/completions", json=payload)
        body = result.json()
        if result.status_code != status or body.get("model") != model:
            raise RuntimeError(f"Unexpected group routing: {result.status_code} {body}")
        request = result.request
        command = (
            f"$ {request.method} {request.url.path}  model={payload['model']} max_tokens={limit}"
        )
        if model is None:
            output = (f"HTTP {result.status_code} | {body['detail']}",)
        else:
            output = (f"HTTP {result.status_code} | {body['model']}", body["router"]["rationale"])
        steps.append(Step(command, output))

    spend = client.get("/v1/spend")
    spend.raise_for_status()
    summary = spend.json()
    if summary["request_count"] != 2 or set(summary["by_model"]) != set(GROUPS["support"]):
        raise RuntimeError(f"Unexpected settled spend: {summary}")
    steps.append(
        Step(
            f"$ {spend.request.method} {spend.request.url.path}",
            (f"{summary['request_count']} settled | {', '.join(summary['by_model'])}",),
        )
    )
    return steps


def main_cli() -> None:
    """Run in a fresh process so neither .env nor the operator's stores are used."""
    settings = {"NEXUS_MODEL_GROUPS": json.dumps(GROUPS), "NEXUS_BUDGET_CAP_USD": "0.001"}
    with TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ, settings, clear=True):
        install_mock_providers()
        with TestClient(main.app) as client:
            steps = record(client)
    for step in steps:
        print(step.command, *step.output, sep="\n")
    frames = render_frames(
        steps,
        "Nexus | Named model groups | $0.001 cap | mock providers",
        width=1000,
        rows=14,
        type_steps=3,
        font_size=16,
    )
    save_gif(OUTPUT, frames, FRAME_MS)


if __name__ == "__main__":
    main_cli()
