"""OpenAI Embeddings API compatibility layer for ``POST /v1/embeddings``.

Checks the request, translates it for ``NexusRouter.embed``, and renders the
vectors. The module never changes the model: see :mod:`router.embeddings`.
"""

import base64
import hashlib
import json
import sys
from array import array
from collections.abc import Mapping

from api.errors import GatewayError
from api.schemas import EmbeddingCreateRequest
from router.config import RouterSettings
from router.embeddings import EmbeddingModel, EmbeddingResult

EMBEDDINGS_PATH = "/v1/embeddings"

MAX_REPLAYABLE_VALUES = 100_000
"""Most vector numbers (texts x dimensions) in a request with an ``Idempotency-Key``.

Its answer is kept in SQLite, for 24 hours by default. This many numbers take 0.5 MB as
base64 and about 2 MB as JSON; the largest answer to a request without the header takes
34 MB and 135 MB.
"""

_LEASE_MARGIN_SECONDS = 60.0


def input_texts(payload: EmbeddingCreateRequest, model: EmbeddingModel) -> tuple[str, ...]:
    """Return the texts of ``input``: a string, or a list of strings.

    Token-id arrays are refused. Google's API has no such input, and a gateway
    that only sees token ids cannot scrub personal data from them.

    Args:
        payload: Parsed request body.
        model: The requested model, whose batch limit applies.

    Returns:
        The texts in request order.

    Raises:
        GatewayError: 400 naming the first problem.
    """
    value = payload.input
    if value is None:
        raise GatewayError(
            400,
            "Missing required parameter: 'input'.",
            code="missing_required_parameter",
            param="input",
        )
    texts = [value] if isinstance(value, str) else value
    if not isinstance(texts, list):
        raise _invalid_input("expected a string or an array of strings.")
    if not texts:
        raise GatewayError(
            400,
            "Invalid 'input': expected at least one text, but got an empty array.",
            code="empty_array",
            param="input",
        )
    if len(texts) > model.max_inputs:
        raise GatewayError(
            400,
            f"Invalid 'input': {len(texts)} texts, but one {model.model} request takes at most "
            f"{model.max_inputs}. Split the batch.",
            code="array_above_max_length",
            param="input",
        )
    for index, text in enumerate(texts):
        if isinstance(text, int | list):
            raise GatewayError(
                400,
                "Invalid 'input': arrays of token ids are not supported by nexus "
                "/v1/embeddings; send the text itself.",
                code="unsupported_input_type",
                param="input",
            )
        if not isinstance(text, str):
            raise _invalid_input(f"input[{index}] is not a string.")
        if not text:
            raise _invalid_input(f"input[{index}] is an empty string.")
    return tuple(texts)


def _invalid_input(reason: str) -> GatewayError:
    return GatewayError(400, f"Invalid 'input': {reason}", code="invalid_value", param="input")


def find_model(name: str, catalog: Mapping[str, EmbeddingModel]) -> EmbeddingModel:
    """Return the embedding model a request names, or raise a 404.

    There is no default and no substitute: the caller must know which model its
    vectors come from.
    """
    model = catalog.get(name)
    if model is None:
        raise GatewayError(
            404,
            f"The embedding model '{name}' does not exist. This gateway serves: "
            f"{', '.join(catalog)}.",
            code="model_not_found",
            param="model",
        )
    return model


def check_dimensions(model: EmbeddingModel, dimensions: int | None) -> None:
    """Raise a 400 when the model cannot return vectors of the requested length."""
    if dimensions is None or model.supports_dimensions(dimensions):
        return
    if model.min_dimensions is None:
        reason = f"{model.model} always returns {model.default_dimensions}; omit the parameter"
    else:
        reason = f"{model.model} supports {model.min_dimensions} to {model.default_dimensions}"
    raise GatewayError(
        400,
        f"Invalid value for 'dimensions': {dimensions}. {reason}.",
        code="invalid_value",
        param="dimensions",
    )


def check_replayable(text_count: int, dimensions: int) -> None:
    """Raise a 400 when the answer would be too large to keep for an ``Idempotency-Key``.

    The check runs before the provider is called. Dropping a large answer afterwards
    would leave the client with a key that does not protect it from paying twice.
    """
    values = text_count * dimensions
    if values > MAX_REPLAYABLE_VALUES:
        raise GatewayError(
            400,
            f"With an Idempotency-Key, one request may return at most {MAX_REPLAYABLE_VALUES} "
            f"numbers, because the answer is stored for replays; {text_count} texts of "
            f"{dimensions} dimensions return {values}. Split the batch or omit the header.",
            code="invalid_value",
            param="Idempotency-Key",
        )


def lease_seconds(settings: RouterSettings) -> float:
    """Return how long a running request holds its ``Idempotency-Key``.

    A lease shorter than the request would let a repeat of the key start a second,
    billed call, so it covers every attempt's timeout and the waits between attempts.
    """
    attempts = settings.embedding_max_attempts
    waits = settings.embedding_retry_backoff_seconds * (2 ** (attempts - 1) - 1)
    calls = settings.provider_settings.request_timeout_seconds * attempts
    return max(settings.idempotency_lease_seconds, calls + waits + _LEASE_MARGIN_SECONDS)


def idempotency_path(payload: EmbeddingCreateRequest) -> str:
    """Return the ``Idempotency-Key`` scope: the endpoint plus a digest of the body.

    A key sent again with other texts, model, or format is a new request. Replaying
    the stored vectors would silently pair them with the wrong texts.
    """
    body = json.dumps(payload.model_dump(mode="json"), sort_keys=True)
    return f"{EMBEDDINGS_PATH}\n{hashlib.sha256(body.encode('utf-8')).hexdigest()}"


def render(result: EmbeddingResult, encoding_format: str | None) -> bytes:
    """Return the JSON of an OpenAI ``list`` of ``embedding`` objects plus a ``nexus`` block.

    The vectors are written one at a time. Python's JSON encoder does not let other
    threads run during a call, so one call for a large answer would stop the event
    loop even from a worker thread.

    Args:
        result: Checked vectors in input order.
        encoding_format: ``base64`` for packed little-endian 32-bit floats (what
            the OpenAI SDKs request and decode by default), otherwise JSON numbers.

    Returns:
        The response body.
    """
    encode = _base64_json if encoding_format == "base64" else _numbers_json
    chunks = [b'{"object":"list","data":[']
    for index, vector in enumerate(result.vectors):
        start = f'{"," if index else ""}{{"object":"embedding","index":{index},"embedding":'
        chunks += [start.encode(), encode(vector), b"}"]
    rest = json.dumps(
        {
            "model": result.model,
            "usage": {"prompt_tokens": result.input_tokens, "total_tokens": result.input_tokens},
            "nexus": {
                "request_id": result.request_id,
                "provider": result.provider,
                "cost_usd": result.cost_usd,
                "latency_ms": result.latency_ms,
                "attempts": result.attempts,
                "usage_estimated": result.usage_estimated,
            },
        },
        separators=(",", ":"),
    )
    chunks += [b"],", rest[1:].encode()]
    return b"".join(chunks)


def _numbers_json(vector: "array[float]") -> bytes:
    return json.dumps(vector.tolist(), separators=(",", ":")).encode()


def _base64_json(vector: "array[float]") -> bytes:
    if sys.byteorder == "big":
        vector = array("f", vector)
        vector.byteswap()
    return b'"' + base64.b64encode(vector.tobytes()) + b'"'
