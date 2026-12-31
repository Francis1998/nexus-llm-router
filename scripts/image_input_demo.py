"""Record image input on ``/v1/chat/completions`` against an isolated, mock-only gateway.

No API key, network, or running server is needed (``OTEL_SDK_DISABLED`` only
silences the trace spans the app prints)::

    export PYTHONPATH=src OTEL_SDK_DISABLED=true
    python scripts/image_input_demo.py
    python scripts/image_input_demo.py --gif assets/demo/image-input.gif

The mock standing in for Kimi always fails, to show that a fallback keeps the image.
Mock providers report the image types and sizes they received; they do not look at pixels.
"""

import argparse
import base64
import io
import json
import logging
import os
from collections.abc import Sequence
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from create_demo_gif import save_gif
from fastapi.testclient import TestClient
from httpx import Response
from PIL import Image
from render_transcript_gif import FRAME_MS, Step, render_frames
from serve_mock import PROVIDERS

import api.main as main
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry

GROUPS = {
    "vision": ["claude-opus-5-5", "gpt-6.2-sol"],
    "outage": ["kimi-k3.1-pro", "gpt-6.2-sol"],
    "gemini-first": ["gemini-4-carbon", "gpt-6.2-sol"],
    "gemini": ["gemini-4-carbon"],
}


def _image_url(kind: str, width: int, height: int) -> str:
    """Return a real, generated image as a data URL."""
    buffer = io.BytesIO()
    Image.linear_gradient("L").resize((width, height)).save(buffer, kind.upper())
    return f"data:image/{kind};base64,{base64.b64encode(buffer.getvalue()).decode()}"


def _send(client: TestClient, group: str, label: str, url: str) -> tuple[str, Response]:
    """Send one question about an image; return its transcript command and the response."""
    content = [
        {"type": "text", "text": "What does this chart show?"},
        {"type": "image_url", "image_url": {"url": url}},
    ]
    payload: dict[str, Any] = {
        "model": f"group:{group}",
        "messages": [{"role": "user", "content": content}],
    }
    command = f"$ POST /v1/chat/completions group:{group} text + {label}"
    return command, client.post("/v1/chat/completions", json=payload)


def _answered(command: str, response: Response, *, rationale: bool = False) -> Step:
    """Return the transcript step of a successful answer."""
    if response.status_code != 200:
        raise RuntimeError(f"unexpected HTTP {response.status_code}: {response.text}")
    body = response.json()
    lines = [
        f"200 {body['choices'][0]['message']['content']}",
        f"prompt_tokens: {body['usage']['prompt_tokens']}",
    ]
    if rationale:
        lines.append(f"rationale: {body['router']['rationale']}")
    return Step(command, tuple(lines))


def _refused(command: str, response: Response, code: str) -> Step:
    """Return the transcript step of an expected 400."""
    error = response.json()["error"]
    if response.status_code != 400 or error["code"] != code:
        raise RuntimeError(f"unexpected answer: {response.status_code} {error}")
    return Step(command, (f"400 {code}: {error['message']}",))


def record(client: TestClient, audit_log: Path) -> list[Step]:
    """Run every request and check each answer before keeping it."""
    png, gif = _image_url("png", 1000, 1000), _image_url("gif", 320, 200)
    steps = [_answered(*_send(client, "vision", "PNG 1000x1000", png))]

    record_line = json.loads(audit_log.read_text().splitlines()[-1])
    if png[-40:] in audit_log.read_text() or len(record_line["images"]) != 1:
        raise RuntimeError("unexpected audit record")
    images = json.dumps(record_line["images"])
    steps.append(Step("$ tail -n 1 audit-log.jsonl | jq -c .images", (images,)))

    steps.append(_answered(*_send(client, "outage", "PNG 1000x1000", png), rationale=True))
    steps.append(_answered(*_send(client, "gemini-first", "GIF 320x200", gif), rationale=True))
    steps.append(_refused(*_send(client, "gemini", "GIF", gif), "image_input_unsupported"))
    remote = "https://example.com/chart.png"
    steps.append(_refused(*_send(client, "vision", remote, remote), "unsupported_value"))
    mislabelled = png.replace("image/png", "image/jpeg", 1)
    steps.append(
        _refused(*_send(client, "vision", "PNG labelled JPEG", mislabelled), "invalid_value")
    )
    return steps


def main_cli(argv: Sequence[str] | None = None) -> int:
    """Run in a temporary directory so neither .env nor the operator's stores are used."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--gif", type=Path, help="also render the transcript to this GIF")
    args = parser.parse_args(argv)
    gif = args.gif.resolve() if args.gif else None
    registry = AdapterRegistry(
        {name: MockProviderAdapter(name, fail=name == "moonshot") for name in PROVIDERS}
    )
    logging.disable(logging.CRITICAL)  # Only the transcript is printed, not the gateway's log.
    with TemporaryDirectory() as tmp:
        audit_log = Path(tmp) / "audit-log.jsonl"
        settings = {
            "NEXUS_MODEL_GROUPS": json.dumps(GROUPS),
            "NEXUS_AUDIT_LOG_PATH": str(audit_log),
        }
        with (
            chdir(tmp),
            patch.dict(os.environ, settings, clear=True),
            patch.object(main, "get_adapter_registry", lambda: registry),
            redirect_stdout(io.StringIO()),
            TestClient(main.app) as client,
        ):
            steps = record(client, audit_log)
    for step in steps:
        print(step.command, *step.output, "", sep="\n")
    if gif is not None:
        frames = render_frames(
            steps,
            "Nexus | image input on /v1/chat/completions | mock providers",
            width=1100,
            rows=24,
            type_steps=3,
            font_size=14,
        )
        save_gif(gif, frames, FRAME_MS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
