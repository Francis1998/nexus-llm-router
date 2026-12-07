"""Route two synthetic support tickets through a private, mock-only HTTP gateway."""

import argparse
import asyncio
import json
import os
import socket
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

BUDGET_USD = 0.00105
CHAT = "/v1/chat/completions"
FAQ = "What are your support hours?"
ESCALATION = (
    "Debug this Python queue worker:\n```python\nfor item in queue:\n    await deliver(item)\n```\n"
    "Analyze the race conditions step by step, compare retry strategies, and name the first "
    "diagnostic check."
)


async def route_tickets(client: httpx.AsyncClient) -> dict[str, httpx.Response]:
    """Use the public API, including a retry and a larger, unaffordable draft."""

    async def chat(prompt: str, limit: int, headers: dict[str, str]) -> httpx.Response:
        return await client.post(
            CHAT,
            headers=headers,
            json={
                "user": "support-demo",
                "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": limit,
            },
        )

    cost_policy = {"X-Router-Strategy": "cost-optimal"}
    retryable = cost_policy | {"Idempotency-Key": "faq-17"}
    return {
        "faq": await chat(FAQ, 8, retryable),
        "retry": await chat(FAQ, 8, retryable),
        "escalation": await chat(ESCALATION, 16, {}),
        "long_draft": await chat(FAQ, 2048, cost_policy),
        "spend": await client.get("/v1/spend"),
    }


async def run_gateway() -> dict[str, httpx.Response]:
    # Import inside the new run directory so .env and runtime stores are not shared.
    from serve_mock import install_mock_providers

    from api.main import app

    install_mock_providers()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=10) as client:
                return await route_tickets(client)
        finally:
            server.should_exit = True
            await task


def report(calls: dict[str, httpx.Response], directory: Path) -> None:
    """Save what crossed the wire and reconcile it with the gateway's own records."""
    receipt = {
        "provider_mode": "MockProviderAdapter",
        "budget_cap_usd": BUDGET_USD,
        "calls": {
            step: {
                "method": res.request.method,
                "path": res.request.url.path,
                "strategy_header": res.request.headers.get("X-Router-Strategy"),
                "idempotency_key": res.request.headers.get("Idempotency-Key"),
                "input": json.loads(res.request.content) if res.request.content else None,
                "status": res.status_code,
                "body": res.json(),
            }
            for step, res in calls.items()
        },
    }
    receipt_path = directory / "receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    for step, res in calls.items():
        expected = 402 if step == "long_draft" else 200
        if res.status_code != expected:
            raise RuntimeError(f"{step}: expected {expected}, got {res.status_code}: {res.text}")

    faq, retry, escalation, refusal, spend = (
        calls[name].json() for name in ("faq", "retry", "escalation", "long_draft", "spend")
    )
    audit_path = directory / "migrations" / "audit-log.jsonl"
    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    if retry != faq:
        raise RuntimeError("the retry did not replay the original completion")
    if len(audit) != 2 or spend["request_count"] != 2:
        raise RuntimeError("expected exactly two settled completions and two audit rows")
    for body, row in zip((faq, escalation), audit, strict=True):
        router = body["router"]
        if (
            row["request_id"] != router["request_id"]
            or row["chosen_model"] != body["model"]
            or row["rationale"] != router["rationale"]
            or row["state"] != "RESPONDED"
        ):
            raise RuntimeError("audit record does not match the client's routing decision")
    if (
        faq["model"] != "gpt-6-luna"
        or faq["usage"]["completion_tokens"] != 8
        or escalation["model"] != "gpt-6.2-astra"
        or refusal.get("detail") != "budget cap exceeded for support-demo"
        or abs(spend["total_cost_usd"] - sum(row["token_cost"] for row in audit)) > 1e-9
    ):
        raise RuntimeError(f"unexpected routing, budget or spend result; see {directory}")

    print(f"FAQ: {faq['model']} | {faq['router']['rationale']}")
    print(f"Retry: same completion | {faq['usage']['completion_tokens']} output tokens")
    print(f"Escalation: {escalation['model']} | {escalation['router']['rationale']}")
    print(f"Long draft: HTTP {calls['long_draft'].status_code} | {refusal['detail']}")
    print(f"Spend: {spend['request_count']} completions | ${spend['total_cost_usd']:.6f} (mock)")
    print(f"Evidence: {receipt_path.as_posix()} + {audit_path.as_posix()}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new evidence directory (never overwritten)")
    args = parser.parse_args()
    directory = args.output or Path("demo-runs") / f"support-{uuid4().hex[:12]}"
    try:
        directory.mkdir(parents=True)
    except FileExistsError:
        parser.exit(2, f"{directory} already exists; omit --output or choose a new directory\n")

    # Pydantic matches settings case-insensitively; delete each original spelling.
    for name in list(os.environ):
        setting = name.lower()
        if setting.startswith("nexus_") or setting in {
            "openai_api_key",
            "anthropic_api_key",
            "google_api_key",
            "moonshot_api_key",
            "moonshot_base_url",
            "request_timeout_seconds",
        }:
            del os.environ[name]
    os.environ["NEXUS_BUDGET_CAP_USD"] = str(BUDGET_USD)
    with (
        chdir(directory),
        Path("gateway.log").open("w", encoding="utf-8") as log,
        redirect_stdout(log),
        redirect_stderr(log),
    ):
        calls = asyncio.run(run_gateway())
    report(calls, directory)


if __name__ == "__main__":
    main()
