"""Anthropic tool use on nexus ``/v1/messages``: tools -> tool_use -> tool_result -> answer.

Start nexus with mock providers, mapping Claude Code's default model id to
GPT-6.2 Sol, then run the demo::

    NEXUS_MESSAGES_MODEL_MAP='{"claude-opus-5-5": "gpt-6.2-sol"}' \\
        PYTHONPATH=src python scripts/serve_mock.py --port 8794 &
    PYTHONPATH=src python scripts/messages_tool_use_demo.py --base-url http://127.0.0.1:8794

The client speaks the Anthropic Messages format exactly like Claude Code
(``/v1/messages?beta=true``, ``x-api-key``, ``anthropic-version``): it offers a
``get_weather`` tool, receives a ``tool_use`` block (nexus never runs tools),
runs its own ``get_weather``, sends a ``tool_result`` back, and gets the final
answer. It then streams the first turn again to show the ``tool_use`` events
with ``input_json_delta``, counts tokens with and without the tool, and shows two
400s nexus returns before routing. ``--gif`` renders the printed transcript with
the shared demo-GIF helpers (``create_demo_gif`` / ``feedback_loop_demo``).
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from create_demo_gif import ACCENT, MUTED, SUCCESS, TEXT, WARN, Line
from feedback_loop_demo import render_gif

HEADERS = {"x-api-key": "sk-demo-local", "anthropic-version": "2023-06-01"}
MESSAGES_URL = "/v1/messages?beta=true"
MODEL = "claude-opus-5-5"
QUESTION = {
    "role": "user",
    "content": (
        "Plan a three-day family trip to Paris: check the weather in Paris first, then "
        "compare museum, river-cruise, and day-trip options by cost, crowds, and transit "
        "time, and analyze the trade-offs to recommend an itinerary with a phased backup "
        "plan for rain."
    ),
}
WEATHER_TOOL: dict[str, Any] = {
    "name": "get_weather",
    "description": "Current weather for a city",
    "input_schema": {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name", "examples": ["Paris"]},
            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
        },
        "required": ["city", "unit"],
    },
}


class DemoError(RuntimeError):
    """Raised when the server does not behave like nexus with mock providers."""


def get_weather(city: str, unit: str) -> dict[str, object]:
    """The client's own tool: a canned local weather lookup (nexus never runs tools)."""
    return {"city": city, "temp": 18 if unit == "celsius" else 64, "unit": unit, "sky": "clear"}


class Session:
    """HTTP client for the demo plus the transcript it prints."""

    def __init__(self, base_url: str) -> None:
        """Open the client.

        Args:
            base_url: Server root, for example ``http://127.0.0.1:8794``.
        """
        self._client = httpx.Client(base_url=base_url, timeout=30.0)
        self.steps: list[list[Line]] = []

    def step(self, title: str) -> None:
        """Start a transcript section."""
        self.steps.append([])
        self.say(f"# {title}", MUTED)

    def say(self, text: str, color: tuple[int, int, int] = TEXT) -> None:
        """Print one transcript line and keep it for the GIF."""
        print(text)
        self.steps[-1].append((text, color))

    def post(self, path: str, **body: object) -> httpx.Response:
        """Send one Anthropic-format request that offers the weather tool."""
        payload = {"model": MODEL, "tools": [WEATHER_TOOL], **body}
        return self._client.post(path, json=payload, headers=HEADERS)


def _ok(response: httpx.Response) -> dict[str, Any]:
    """Return the JSON body of a successful response."""
    if response.status_code != 200:
        raise DemoError(f"HTTP {response.status_code}: {response.text}")
    body: dict[str, Any] = response.json()
    return body


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(event, data)`` pairs of an Anthropic SSE body."""
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.splitlines())
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def _event_line(name: str, data: dict[str, Any]) -> str:
    """Summarize one streaming event on a single transcript line."""
    if name == "message_start":
        return f"{name}  model={data['message']['model']}  content=[]"
    if name == "content_block_start":
        return f"{name}  index={data['index']}  {json.dumps(data['content_block'])}"
    if name == "content_block_delta":
        delta = data["delta"]
        fragment = delta.get("partial_json", delta.get("text"))
        return f"{name}  index={data['index']}  {delta['type']}  {json.dumps(fragment)}"
    if name == "content_block_stop":
        return f"{name}  index={data['index']}"
    if name == "message_delta":
        return f"{name}  stop_reason={data['delta']['stop_reason']}  usage={data['usage']}"
    return name


def run(session: Session) -> None:
    """Run the tool loop, the streamed turn, count_tokens, and two rejected requests."""
    session.step(f"1) POST {MESSAGES_URL}  model={MODEL}  tools=[get_weather]  (as Claude Code)")
    first = _ok(session.post(MESSAGES_URL, max_tokens=512, messages=[QUESTION]))
    calls = [block for block in first["content"] if block["type"] == "tool_use"]
    if not calls:
        raise DemoError("expected mock providers; start the server with scripts/serve_mock.py")
    session.say(
        f"-> model={first['model']} (requested {MODEL})  stop_reason={first['stop_reason']}",
        SUCCESS,
    )
    session.say(f"   nexus rationale: {first['nexus']['rationale']}")
    for call in calls:
        session.say(f"   tool_use id={call['id']}")
        session.say(f"   {call['name']}({json.dumps(call['input'])})", ACCENT)

    session.step("2) the client runs the tool itself (nexus forwards tool_use, never executes it)")
    results = []
    for call in calls:
        output = get_weather(**call["input"])
        session.say(f"get_weather(**{json.dumps(call['input'])}) -> {json.dumps(output)}", ACCENT)
        results.append(
            {"type": "tool_result", "tool_use_id": call["id"], "content": json.dumps(output)}
        )

    session.step("3) POST again with the assistant tool_use turn + a user tool_result turn")
    loop = [
        QUESTION,
        {"role": "assistant", "content": first["content"]},
        {"role": "user", "content": results},
    ]
    second = _ok(session.post(MESSAGES_URL, max_tokens=512, messages=loop))
    session.say(f"-> model={second['model']}  stop_reason={second['stop_reason']}", SUCCESS)
    session.say(f"   text: {second['content'][0]['text']}")

    session.step("4) the first turn with stream=true: Anthropic events with input_json_delta")
    streamed = session.post(MESSAGES_URL, max_tokens=512, messages=[QUESTION], stream=True)
    if streamed.status_code != 200:
        raise DemoError(f"stream failed: HTTP {streamed.status_code}")
    for name, data in _events(streamed.text):
        session.say(_event_line(name, data))

    session.step("5) POST /v1/messages/count_tokens counts the tool definitions too")
    count = "/v1/messages/count_tokens"
    with_tool = _ok(session.post(count, messages=[QUESTION]))["input_tokens"]
    without = _ok(session.post(count, messages=[QUESTION], tools=[]))["input_tokens"]
    session.say(f"-> input_tokens={without} without tools, {with_tool} with get_weather", SUCCESS)

    session.step("6) rejected before routing: an orphan tool_result and a server tool")
    orphan = session.post(MESSAGES_URL, max_tokens=512, messages=[QUESTION, loop[2]])
    server = session.post(
        MESSAGES_URL,
        max_tokens=512,
        messages=[QUESTION],
        tools=[{"type": "web_search_20250305", "name": "web_search"}],
    )
    for rejected in (orphan, server):
        error = rejected.json().get("error", {})
        session.say(f"-> HTTP {rejected.status_code} {error.get('type')}", WARN)
        session.say(f"   {error.get('message', '').split('. ')[0]}.")


def main_cli(argv: Sequence[str] | None = None) -> int:
    """Parse flags, run the session, and optionally render the GIF."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--gif", type=Path, help="write the transcript as a GIF to this path")
    args = parser.parse_args(argv)
    session = Session(args.base_url)
    try:
        run(session)
    except (DemoError, httpx.HTTPError) as error:
        print(f"demo failed: {error}", file=sys.stderr)
        return 1
    if args.gif is not None:
        flags = " ".join(sys.argv[1:] if argv is None else argv)
        command = f"PYTHONPATH=src python scripts/messages_tool_use_demo.py {flags}"
        render_gif(args.gif, command, args.base_url, session.steps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
