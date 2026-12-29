"""Request bodies and response parsing for the providers' embeddings endpoints.

Parsing never repairs an answer and never raises: a missing index becomes ``-1``
and a malformed vector an empty one, which ``router.embeddings.ordered_vectors``
then refuses. A success status means the provider charged for the call, so even an
unreadable body has to reach the code that records spend.
"""

import asyncio
import base64
import math
import sys
from array import array
from collections.abc import Sequence

import httpx

from adapters.base import IndexedVector, ProviderEmbeddings, ProviderError
from adapters.http_utils import JsonObject, UnreadableResponseError, json_object, nested_int

OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"

# "With gemini-embedding-001, you need to perform manual normalization for dimensions
# other than 3072" (https://aistudio.google.com/docs/embeddings, read 2026-12-24).
# OpenAI and gemini-embedding-2 return unit-length vectors at every size.
_NORMALIZED_ONLY_AT = {"gemini-embedding-001": 3072}

_TRANSIENT_STATUS_CODES = frozenset({408, 409, 429})

# Far above any request the providers accept; a larger count is not a token count.
_MAX_REPORTED_TOKENS = 2**31 - 1

UNREADABLE_ANSWER = ProviderEmbeddings(vectors=(), input_tokens=None)
"""Stands for a success response whose body was lost or could not be parsed."""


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


async def post_embeddings(
    provider: str, url: str, payload: JsonObject, headers: dict[str, str], timeout_seconds: float
) -> JsonObject | None:
    """POST an embeddings request and return the JSON answer, or ``None`` for an unreadable one.

    Status and body are read separately. Once a success status has arrived, the
    provider charges for the call, so a connection that breaks later, or a request
    timeout that ends the reading, must not look like a failure that can be retried.

    Args:
        provider: Provider name for error messages.
        url: Endpoint URL.
        payload: Request body.
        headers: Credential headers.
        timeout_seconds: Limit for connecting and for each read.

    Returns:
        The JSON object, or ``None`` when the provider answered but the answer was lost.

    Raises:
        ProviderError: If the provider answered with another status.
        httpx.TransportError: If no status arrived.
    """
    async with (
        httpx.AsyncClient(timeout=timeout_seconds) as client,
        client.stream("POST", url, json=payload, headers=headers) as response,
    ):
        if not response.is_success:
            raise ProviderError(
                f"{provider} request failed with status {response.status_code}",
                status_code=response.status_code,
            )
        try:
            await response.aread()
            return json_object(response)
        except (httpx.RequestError, UnreadableResponseError, asyncio.CancelledError):
            # The router's timeout arrives as a cancellation. What is left to do, recording
            # the spend, is short, so not passing the cancellation on delays nobody.
            return None


def openai_payload(model: str, texts: Sequence[str], dimensions: int | None) -> JsonObject:
    """Return the ``POST /v1/embeddings`` body.

    Vectors travel as base64, whatever the client asked for. Reading the largest answer
    (2,048 vectors of 3072) took 0.06 s that way and 0.7 s as JSON numbers, and the JSON
    parser stops every other request of the process while it runs.
    """
    payload: JsonObject = {"model": model, "input": list(texts), "encoding_format": "base64"}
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
        vectors=tuple(vectors),
        input_tokens=_reported_tokens(body, ["usage", "prompt_tokens"]),
        reported_model=_reported_model(body),
    )


def google_url(model: str) -> str:
    """Return the ``batchEmbedContents`` URL, which returns one vector per request entry."""
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"


def google_payload(model: str, texts: Sequence[str], dimensions: int | None) -> JsonObject:
    """Return the ``batchEmbedContents`` body, one request entry per text.

    ``autoTruncate`` is off: a text over the model's input limit must fail
    instead of being embedded without its end.

    ``embedContentConfig`` belongs to the Gemini Developer API, although the
    google-genai SDK fills it only for Google Cloud. The API's own schema
    (https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta, read
    2026-12-29) lists both fields below, and marks the older ``outputDimensionality``
    directly on the request entry, which that SDK still sends, as deprecated.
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
        input_tokens=_reported_tokens(body, ["usageMetadata", "promptTokenCount"]),
        reported_model=_reported_model(body),
    )


def _reported_model(body: JsonObject) -> str | None:
    """Return the model the provider names, ``None`` without one, ``""`` for a malformed name."""
    model = body.get("model")
    if model is None:
        return None
    return model if isinstance(model, str) else ""


def _reported_tokens(body: JsonObject, path: list[str]) -> int | None:
    """Return the provider's token count, or ``None`` when it cannot be a real one."""
    try:
        tokens = nested_int(body, path)
    except ValueError:
        return None
    return tokens if 0 < tokens <= _MAX_REPORTED_TOKENS else None


def _floats(values: object) -> Sequence[float]:
    """Return a JSON number array or packed base64 as floats, or nothing for anything else."""
    if isinstance(values, str):
        return _unpacked(values)
    if not isinstance(values, list):
        return ()
    if not all(isinstance(value, int | float) and not isinstance(value, bool) for value in values):
        return ()
    try:
        return tuple(map(float, values))
    except OverflowError:  # an integer beyond the float range
        return ()


def _unpacked(encoded: str) -> Sequence[float]:
    """Decode base64 of little-endian 32-bit floats."""
    values = array("f")
    try:
        values.frombytes(base64.b64decode(encoded, validate=True))
    except ValueError:
        return ()
    if sys.byteorder == "big":
        values.byteswap()
    return values


def _unit_length(values: Sequence[float]) -> Sequence[float]:
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0.0:
        return values
    return tuple(value / norm for value in values)
