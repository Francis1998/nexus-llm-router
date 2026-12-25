"""Search a few documents through ``POST /v1/embeddings`` with the official OpenAI SDK.

Start nexus in ``virtual_keys`` mode with mock providers, then run the demo::

    export NEXUS_AUTH_MODE=virtual_keys NEXUS_MASTER_KEY=sk-master-demo-0123456789abcdef
    PYTHONPATH=src python scripts/serve_mock.py --port 8794 &
    uv run --with openai python scripts/embeddings_api_demo.py --base-url http://localhost:8794/v1

The script issues a key limited to one embedding model and a tiny budget, ranks
documents against a question, then shows three refusals: another model, an
unsupported vector length, and the spent budget. Mock vectors reflect shared
words only; a real model also matches meaning.
"""

import argparse
import os

import httpx
from openai import APIStatusError, OpenAI

MODEL = "text-embedding-3-small"
DOCUMENTS = [
    "A refund is issued within five days of the return.",
    "The store opens at nine on weekdays.",
    "Shipping is free for orders over fifty dollars.",
]
QUESTION = "How many days until a refund is issued?"


def refusal(client: OpenAI, **request: object) -> str:
    """Return the status and message of a request the gateway must refuse."""
    try:
        client.embeddings.create(**request)  # type: ignore[call-overload]
    except APIStatusError as error:
        return f"HTTP {error.status_code} {error.code}: {error.body['message']}"  # type: ignore[index]
    raise SystemExit(f"expected a refusal for {request}")


def main() -> None:
    """Issue a key, search with it, and run into its limits."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8794/v1")
    args = parser.parse_args()

    limits = {"alias": "search", "models": [MODEL], "max_budget_usd": 0.000002}
    master = {"Authorization": f"Bearer {os.environ['NEXUS_MASTER_KEY']}"}
    created = httpx.post(f"{args.base_url}/keys", json=limits, headers=master).raise_for_status()
    client = OpenAI(base_url=args.base_url, api_key=created.json()["key"], max_retries=0)
    print(f"key 'search': models={limits['models']} budget=${limits['max_budget_usd']:.6f}")

    answer = client.embeddings.create(model=MODEL, input=[*DOCUMENTS, QUESTION], dimensions=512)
    *documents, question = [item.embedding for item in answer.data]
    print(
        f"{len(answer.data)} vectors x {len(question)} dimensions, "
        f"{answer.usage.prompt_tokens} tokens, ${answer.model_extra['nexus']['cost_usd']:.8f}"
    )
    scores = [sum(a * b for a, b in zip(vector, question, strict=True)) for vector in documents]
    print(f"\n{QUESTION}")
    for score, document in sorted(zip(scores, DOCUMENTS, strict=True), reverse=True):
        print(f"  {score:5.2f}  {document}")

    print("\nother model  ", refusal(client, model="gemini-embedding-2", input=QUESTION))
    print("wrong length ", refusal(client, model=MODEL, input=QUESTION, dimensions=4096))
    print("over budget  ", refusal(client, model=MODEL, input="word " * 300))


if __name__ == "__main__":
    main()
