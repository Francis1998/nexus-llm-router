"""Show how nexus bills prompt tokens that a provider served from its prompt cache.

Starts the real gateway with the real provider adapters on a free local port. It
needs no API key: a stand-in inside that server plays the providers and answers
with the usage fields each vendor documents, so the first request about a handbook
misses the provider's cache and the repeats hit it::

    PYTHONPATH=src python scripts/prompt_cache_billing_demo.py
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
from typing import Any

import httpx

MODELS = ("gpt-6.2-sol", "gemini-4-neon", "kimi-k3.1-pro")
HANDBOOK_TOKENS = 100_000
QUESTION_TOKENS = 500
ANSWER_TOKENS = 300
_ASYNC_CLIENT = httpx.AsyncClient


class StandInProviders:
    """Answer provider calls, reporting a cache write first and cache reads afterwards."""

    def __init__(self) -> None:
        """Start with empty provider caches."""
        self._warm: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Return one answer in the shape of the provider that ``request`` addresses."""
        host = request.url.host
        read = HANDBOOK_TOKENS if host in self._warm else 0
        write = HANDBOOK_TOKENS - read
        self._warm.add(host)
        prompt = HANDBOOK_TOKENS + QUESTION_TOKENS
        if "google" in host:
            metadata = {
                "promptTokenCount": prompt,
                "cachedContentTokenCount": read,
                "candidatesTokenCount": ANSWER_TOKENS,
            }
            candidate = {"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}
            return httpx.Response(200, json={"candidates": [candidate], "usageMetadata": metadata})
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": ANSWER_TOKENS,
            "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write},
        }
        choice = {"message": {"content": "ok"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})


def serve(port: int) -> None:
    """Serve the gateway with real adapters whose HTTP calls reach the stand-in."""
    import uvicorn

    import api.main as gateway

    transport = httpx.MockTransport(StandInProviders())
    httpx.AsyncClient = lambda **_: _ASYNC_CLIENT(transport=transport)  # type: ignore[assignment,misc]
    uvicorn.run(gateway.app, port=port, log_level="warning")


def environment(state: str) -> dict[str, str]:
    """Return settings that keep the gateway's files in ``state``, one group per model."""
    paths = {
        f"NEXUS_{name}_PATH": os.path.join(state, name.lower())
        for name in ("AUDIT_LOG", "SPEND_LEDGER", "IDEMPOTENCY", "FEEDBACK")
    }
    keys = {f"{name}_API_KEY": "demo" for name in ("OPENAI", "GOOGLE", "MOONSHOT")}
    return {
        **os.environ,
        **paths,
        **keys,
        "NEXUS_MODEL_GROUPS": json.dumps({model: [model] for model in MODELS}),
        "NEXUS_RESPONSE_CACHE_ENABLED": "false",
        "NEXUS_AUTH_MODE": "open",
    }


def ask(client: httpx.Client, path: str, model: str) -> dict[str, Any]:
    """Send the question to one model and return the answer's JSON."""
    question = {"role": "user", "content": "Summarize the handbook."}
    body = {"model": f"group:{model}", "messages": [question], "max_tokens": ANSWER_TOKENS}
    answer: dict[str, Any] = client.post(path, json=body).raise_for_status().json()
    return answer


def report(client: httpx.Client) -> None:
    """Ask each model twice and print what nexus billed."""
    print(
        f"{'POST /v1/chat/completions':<27}{'prompt':>8}{'written':>9}{'cached':>9}{'billed':>10}"
    )
    for model in (model for model in MODELS for _ in range(2)):
        answer = ask(client, "/v1/chat/completions", model)
        usage, details = answer["usage"], answer["usage"]["prompt_tokens_details"]
        print(
            f"{answer['model']:<27}{usage['prompt_tokens']:>8,}{details['cache_write_tokens']:>9,}"
            f"{details['cached_tokens']:>9,}{answer['router']['cost_usd']:>10.5f}"
        )
    print("\nPOST /v1/messages, gpt-6.2-sol: usage")
    print(json.dumps(ask(client, "/v1/messages", "gpt-6.2-sol")["usage"]))
    spend = client.get("/v1/spend").json()
    print(f"\nGET /v1/spend: total_cost_usd={spend['total_cost_usd']:.5f}, prompt_cache:")
    print(json.dumps({key: round(value, 5) for key, value in spend["prompt_cache"].items()}))


def main() -> None:
    """Start the gateway on a free port, run the report, and stop it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=int, metavar="PORT", help=argparse.SUPPRESS)
    port = parser.parse_args().serve
    if port is not None:
        serve(port)
        return
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with tempfile.TemporaryDirectory() as state:
        command = [sys.executable, __file__, "--serve", str(port)]
        server = subprocess.Popen(  # noqa: S603
            command, env=environment(state), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            transport = httpx.HTTPTransport(retries=8)  # Waits while the server starts.
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", transport=transport) as client:
                report(client)
        finally:
            server.terminate()
            server.wait()


if __name__ == "__main__":
    main()
