"""Record structured outputs (``response_format``) against an isolated, mock-only gateway.

No API key, network, or running server is needed (``OTEL_SDK_DISABLED`` only
silences the trace spans the app prints)::

    export PYTHONPATH=src OTEL_SDK_DISABLED=true
    python scripts/structured_outputs_demo.py
    python scripts/structured_outputs_demo.py --gif assets/demo/structured-outputs.gif

The schema comes from a pydantic model, which also validates the answers. The
mock standing in for Kimi always fails, to show that a fallback keeps the format.
"""

import argparse
import io
import json
import logging
import os
from collections.abc import Sequence
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from unittest.mock import patch

from create_demo_gif import save_gif
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import BaseModel, ConfigDict
from render_transcript_gif import FRAME_MS, Step, render_frames
from serve_mock import PROVIDERS

import api.main as main
from adapters.mock import MockProviderAdapter
from adapters.registry import AdapterRegistry

GROUPS = {
    "extract": ["claude-opus-5-5", "gpt-6-luna"],
    "outage": ["kimi-k3.1-pro", "gpt-6-luna"],
    "claude": ["claude-opus-5-5"],
}


class Ticket(BaseModel):
    """What the client wants to read from a support message."""

    model_config = ConfigDict(extra="forbid")

    product: str
    severity: Literal["low", "high"]
    refund_requested: bool


TICKET_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {"name": "ticket", "strict": True, "schema": Ticket.model_json_schema()},
}
JSON_OBJECT = {"type": "json_object"}


def _send(
    client: TestClient, group: str, response_format: dict[str, Any], **fields: object
) -> tuple[str, Response]:
    """Send one request; return its transcript command line and the response."""
    payload = {
        "model": f"group:{group}",
        "messages": [{"role": "user", "content": "Ticket as JSON: my X200 broke, refund me!"}],
        "response_format": response_format,
        **fields,
    }
    shown = "".join(f" {name}={json.dumps(value)}" for name, value in fields.items())
    command = f"$ POST /v1/chat/completions group:{group} {response_format['type']}{shown}"
    return command, client.post("/v1/chat/completions", json=payload)


def _answer(response: Response) -> tuple[str, str, str]:
    """Return the model, content, and rationale of a successful answer."""
    if response.status_code != 200:
        raise RuntimeError(f"unexpected HTTP {response.status_code}: {response.text}")
    body = response.json()
    return body["model"], body["choices"][0]["message"]["content"], body["router"]["rationale"]


def record(client: TestClient) -> list[Step]:
    """Run every request and check each answer before keeping it."""
    steps: list[Step] = []

    command, response = _send(client, "extract", TICKET_FORMAT)
    model, content, _ = _answer(response)
    ticket = Ticket.model_validate_json(content)
    steps.append(Step(command, (f"200 {model}: {content}", f"pydantic: {ticket!r}")))

    command, response = _send(client, "outage", TICKET_FORMAT)
    model, content, rationale = _answer(response)
    Ticket.model_validate_json(content)
    steps.append(Step(command, (f"200 {model}: {content}", f"rationale: {rationale}")))

    command, response = _send(client, "extract", JSON_OBJECT)
    model, content, rationale = _answer(response)
    json.loads(content)
    steps.append(Step(command, (f"200 {model}: {content}", f"rationale: {rationale}")))

    for group, response_format in (("claude", JSON_OBJECT), ("extract", {"type": "yaml"})):
        command, response = _send(client, group, response_format)
        error = response.json()["error"]
        if response.status_code != 400 or error["param"] != "response_format":
            raise RuntimeError(f"unexpected refusal: {response.status_code} {error}")
        steps.append(Step(command, (f"400 {error['code']}: {error['message']}",)))

    command, response = _send(client, "extract", TICKET_FORMAT, stream=True)
    lines = [line for line in response.text.splitlines() if line]
    choices = [
        json.loads(line.removeprefix("data: "))["choices"][0]
        for line in lines
        if line != "data: [DONE]"
    ]
    Ticket.model_validate_json(choices[0]["delta"]["content"])
    shown = [f"data: {json.dumps(choice, separators=(',', ':'))}" for choice in choices]
    steps.append(Step(command, (*shown, lines[-1])))

    command, response = _send(client, "extract", TICKET_FORMAT, max_tokens=6)
    model, content, _ = _answer(response)
    finish_reason = response.json()["choices"][0]["finish_reason"]
    if finish_reason != "length":
        raise RuntimeError(f"unexpected finish_reason {finish_reason}")
    steps.append(
        Step(command, (f"200 {model} finish_reason={finish_reason}: {content}  <- cut, not JSON",))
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
    settings = {"NEXUS_MODEL_GROUPS": json.dumps(GROUPS)}
    with (
        TemporaryDirectory() as tmp,
        chdir(tmp),
        patch.dict(os.environ, settings, clear=True),
        patch.object(main, "get_adapter_registry", lambda: registry),
        redirect_stdout(io.StringIO()),
        TestClient(main.app) as client,
    ):
        steps = record(client)
    for step in steps:
        print(step.command, *step.output, "", sep="\n")
    if gif is not None:
        frames = render_frames(
            steps,
            "Nexus | response_format on /v1/chat/completions | mock providers",
            width=1100,
            rows=22,
            type_steps=3,
            font_size=14,
        )
        save_gif(gif, frames, FRAME_MS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
