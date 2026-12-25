"""Request bodies and response parsing for the providers' embeddings endpoints.

Parsing never repairs an answer: a missing index becomes ``-1`` and a malformed
vector an empty one, which ``router.embeddings.ordered_vectors`` then refuses.
"""

import math
from collections.abc import Sequence

import httpx

from adapters.base import IndexedVector, ProviderEmbeddings, ProviderError
from adapters.http_utils import JsonObject, nested_int

OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"

# "With gemini-embedding-001, you need to perform manual normalization for dimensions
# other than 3072" (https://aistudio.google.com/docs/embeddings, read 2026-12-24).
# OpenAI and gemini-embedding-2 return unit-length vectors at every size.
_NORMALIZED_ONLY_AT = {"gemini-embedding-001": 3072}

_TRANSIENT_STATUS_CODES = frozenset({408, 409, 429})


def is_transient(error: Exception) -> bool:
    """Return whether repeating the same call may succeed.

    Timeouts, connection failures, 408, 409, 429, and 5xx qualify. Missing or
    refused credentials, an unknown model, and a refused request do not.
    """
    if isinstance(error, TimeoutError | httpx.TransportError):
        return True
    status_code = error.status_code if isinstance(error, ProviderError) else None
    return status_code is not None and (
        status_code in _TRANSIENT_STATUS_CODES or status_code >= 500
    )


def openai_payload(model: str, texts: Sequence[str], dimensions: int | None) -> JsonObject:
    """Return the ``POST /v1/embeddings`` body; vectors always travel as floats."""
    payload: JsonObject = {"model": model, "input": list(texts), "encoding_format": "float"}
    if dimensions is not None:
        payload["dimensions"] = dimensions
    return payload


def parse_openai(body: JsonObject) -> ProviderEmbeddings:
    """Return the vectors and usage of an OpenAI embeddings response."""
    data = body.get("data")
    vectors = []
    for item in data if isinstance(data, list) else []:
        entry = item if isinstance(item, dict) else {}
        index = entry.get("index")
        vectors.append(
            IndexedVector(
                index=index if isinstance(index, int) and not isinstance(index, bool) else -1,
                values=_floats(entry.get("embedding")),
            )
        )
    return ProviderEmbeddings(
        vectors=tuple(vectors), input_tokens=nested_int(body, ["usage", "prompt_tokens"]) or None
    )


def google_url(model: str) -> str:
    """Return the ``batchEmbedContents`` URL, which returns one vector per request entry."""
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"


def google_payload(model: str, texts: Sequence[str], dimensions: int | None) -> JsonObject:
    """Return the ``batchEmbedContents`` body, one request entry per text.

    ``autoTruncate`` is off: a text over the model's input limit must fail
    instead of being embedded without its end.
    """
    config: JsonObject = {"autoTruncate": False}
    if dimensions is not None:
        config["outputDimensionality"] = dimensions
    return {
        "requests": [
            {
                "model": f"models/{model}",
                "content": {"parts": [{"text": text}]},
                "embedContentConfig": config,
            }
            for text in texts
        ]
    }


def parse_google(model: str, body: JsonObject) -> ProviderEmbeddings:
    """Return the vectors and usage of a ``batchEmbedContents`` response.

    Google returns the vectors "in the same order as provided in the batch
    request", without indexes, so the position is the index.
    """
    embeddings = body.get("embeddings")
    vectors = []
    for index, item in enumerate(embeddings if isinstance(embeddings, list) else []):
        values = _floats(item.get("values") if isinstance(item, dict) else None)
        if _NORMALIZED_ONLY_AT.get(model, len(values)) != len(values):
            values = _unit_length(values)
        vectors.append(IndexedVector(index=index, values=values))
    return ProviderEmbeddings(
        vectors=tuple(vectors),
        input_tokens=nested_int(body, ["usageMetadata", "promptTokenCount"]) or None,
    )


def _floats(values: object) -> tuple[float, ...]:
    """Return a JSON number array as floats, or an empty tuple when it is anything else."""
    if not isinstance(values, list):
        return ()
    if not all(isinstance(value, int | float) and not isinstance(value, bool) for value in values):
        return ()
    return tuple(map(float, values))


def _unit_length(values: tuple[float, ...]) -> tuple[float, ...]:
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0.0:
        return values
    return tuple(value / norm for value in values)
