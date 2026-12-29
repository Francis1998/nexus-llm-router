"""Embedding models, requests, and the checks on a provider's vectors.

Embedding models live in their own catalog, never in the chat catalog of
:mod:`router.config`, so no routing strategy, fallback chain, or model group can
choose one. Vectors of two embedding models are not comparable, so nothing here
or in ``NexusRouter.embed`` ever replaces the model a caller named.
"""

import hashlib
import json
import re
from array import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field

from adapters.base import ProviderEmbeddings
from router.analyzer import estimate_prompt_tokens
from router.schemas import ChatMessage, RouterRequest

EMBEDDINGS_LABEL = "embeddings"
"""``strategy`` label of embedding requests in the router metrics."""

MAX_EMBEDDING_INPUTS = 2048
"""Most texts in one request: OpenAI's documented limit."""

_MAX_GOOGLE_INPUTS = 100
"""Most entries in one ``batchEmbedContents`` call.

Google's reference does not state it; the API answers a larger call with "at most 100
requests can be in one batch" (https://github.com/vercel/ai/issues/16101).
"""


class EmbeddingModel(BaseModel):
    """One embedding model with its vendor-documented limits and price."""

    model_config = ConfigDict(frozen=True)

    model: str
    provider: str
    input_cost_per_1m: float = Field(gt=0.0)
    max_input_tokens: int = Field(ge=1)
    max_request_tokens: int | None = Field(default=None, ge=1)
    max_inputs: int = Field(default=MAX_EMBEDDING_INPUTS, ge=1)
    default_dimensions: int = Field(ge=1)
    min_dimensions: int | None = Field(default=None, ge=1)
    may_omit_usage: bool = False

    def supports_dimensions(self, dimensions: int) -> bool:
        """Return whether the model can return vectors of this length on request.

        ``min_dimensions`` is ``None`` for a model whose vectors have one fixed
        length and whose API refuses the ``dimensions`` parameter.
        """
        return (
            self.min_dimensions is not None
            and self.min_dimensions <= dimensions <= self.default_dimensions
        )

    def cost(self, input_tokens: int) -> float:
        """Return the price in USD of embedding ``input_tokens`` tokens."""
        return input_tokens * self.input_cost_per_1m / 1_000_000


# Model ids, limits, and standard (not Batch) text prices per 1M input tokens, read
# on 2026-12-24 from the vendors' own pages:
#   OpenAI  https://developers.openai.com/api/docs/pricing
#           https://developers.openai.com/api/docs/guides/embeddings
#           https://developers.openai.com/api/reference/resources/embeddings/methods/create
#   Google  https://aistudio.google.com/docs/pricing
#           https://aistudio.google.com/docs/models/gemini-embedding-2
#           https://aistudio.google.com/docs/models/gemini-embedding-001 (shuts down 2028-05-14)
# Google documents no limit on the tokens of one batchEmbedContents call.
EMBEDDING_MODELS = MappingProxyType(
    {
        entry.model: entry
        for entry in (
            EmbeddingModel(
                model="text-embedding-3-small",
                provider="openai",
                input_cost_per_1m=0.02,
                max_input_tokens=8192,
                max_request_tokens=300_000,
                default_dimensions=1536,
                min_dimensions=1,
            ),
            EmbeddingModel(
                model="text-embedding-3-large",
                provider="openai",
                input_cost_per_1m=0.13,
                max_input_tokens=8192,
                max_request_tokens=300_000,
                default_dimensions=3072,
                min_dimensions=1,
            ),
            EmbeddingModel(
                model="text-embedding-ada-002",
                provider="openai",
                input_cost_per_1m=0.10,
                max_input_tokens=8192,
                max_request_tokens=300_000,
                default_dimensions=1536,
            ),
            EmbeddingModel(
                model="gemini-embedding-2",
                provider="google",
                input_cost_per_1m=0.20,
                max_input_tokens=8192,
                max_inputs=_MAX_GOOGLE_INPUTS,
                may_omit_usage=True,
                default_dimensions=3072,
                min_dimensions=128,
            ),
            EmbeddingModel(
                model="gemini-embedding-001",
                provider="google",
                input_cost_per_1m=0.15,
                max_input_tokens=2048,
                max_inputs=_MAX_GOOGLE_INPUTS,
                may_omit_usage=True,
                default_dimensions=3072,
                min_dimensions=128,
            ),
        )
    }
)


def embedding_circuit(provider: str) -> str:
    """Return the circuit-breaker name of a provider's embeddings endpoint.

    It is separate from the provider's chat circuit: an outage of one endpoint
    must not stop traffic to the other.
    """
    return f"{provider}/embeddings"


class EmbeddingRequest(RouterRequest):
    """An embeddings request: the caller's identity and limits plus texts, no messages."""

    messages: list[ChatMessage] = Field(default_factory=list)
    embedding_model: EmbeddingModel
    texts: tuple[str, ...]
    dimensions: int | None = None

    @property
    def expected_dimensions(self) -> int:
        """Return the vector length the caller must receive."""
        return self.dimensions or self.embedding_model.default_dimensions


@dataclass(frozen=True, slots=True)
class EmbeddingResult:
    """Vectors in input order as 32-bit floats, plus what the request used and cost."""

    request_id: str
    model: str
    provider: str
    vectors: "tuple[array[float], ...]"
    input_tokens: int
    usage_estimated: bool
    cost_usd: float
    latency_ms: float
    attempts: int


@dataclass(frozen=True, slots=True)
class EmbeddingUsage:
    """Tokens a provider answer is billed for; ``estimated`` when it reported none."""

    input_tokens: int
    estimated: bool


def estimate_embedding_tokens(model: EmbeddingModel, texts: Sequence[str]) -> int:
    """Return the token estimate used for the budget check before dispatch.

    Google's reference lists a token count in the answer, but some clients report
    none. The check then uses the count that would be recorded, so that an admitted
    request cannot cost more than the check allowed.
    """
    if model.may_omit_usage:
        return _highest_tokens(model, texts)
    return sum(estimate_prompt_tokens(text) for text in texts)


def _highest_tokens(model: EmbeddingModel, texts: Sequence[str]) -> int:
    """Return one token per UTF-8 byte, up to the model's own limits.

    This is several times what a tokenizer finds in ordinary text.
    """
    sizes = (len(text.encode("utf-8", "replace")) for text in texts)
    tokens = sum(min(size, model.max_input_tokens) for size in sizes)
    return min(tokens, model.max_request_tokens or tokens)


def billed_usage(
    answer: ProviderEmbeddings, model: EmbeddingModel, texts: Sequence[str]
) -> EmbeddingUsage:
    """Return the tokens to bill: the provider's count, else a deliberately high estimate.

    Recorded spend is never corrected later, so the fallback must not let a key
    spend more than its budget.
    """
    if answer.input_tokens:
        return EmbeddingUsage(answer.input_tokens, estimated=False)
    return EmbeddingUsage(_highest_tokens(model, texts), estimated=True)


def texts_digest(texts: Sequence[str]) -> str:
    """Return the SHA-256 of the ordered texts, which the audit log keeps instead of them."""
    return hashlib.sha256(json.dumps(list(texts)).encode("utf-8")).hexdigest()


# What a provider may add to the id of the same model: a version (OpenAI has answered
# ``text-embedding-ada-002-v2``) or a snapshot date, as in its other model ids.
_SAME_MODEL_SUFFIX = re.compile(r"-(?:v\d{1,3}|\d{3}|\d{8}|\d{4}-\d{2}-\d{2})")


def is_same_model(reported: str | None, model: str) -> bool:
    """Return whether a provider's answer comes from ``model``.

    A provider that names no model is trusted. A path before the id
    (``openai/``, ``models/``) and a version or date after it are accepted.
    """
    if reported is None:
        return True
    name = reported.rpartition("/")[2]
    if name == model:
        return True
    return name.startswith(model) and _SAME_MODEL_SUFFIX.fullmatch(name[len(model) :]) is not None


def billed_model(
    reported: str | None, model: EmbeddingModel, catalog: Mapping[str, EmbeddingModel]
) -> EmbeddingModel:
    """Return the model whose price applies: the one the provider says it ran, if known."""
    if is_same_model(reported, model.model):
        return model
    for other in catalog.values():
        if other.provider == model.provider and is_same_model(reported, other.model):
            return other
    return model


def ordered_vectors(
    answer: ProviderEmbeddings, *, count: int, dimensions: int
) -> "tuple[array[float], ...]":
    """Return one vector per input, in input order, as 32-bit floats.

    Args:
        answer: Vectors as the provider returned them, each with its input index.
        count: Number of texts sent.
        dimensions: Vector length every vector must have.

    Returns:
        The vectors sorted by index.

    Raises:
        ValueError: If an input has no vector or several, or a vector has another
            length or a value that is not a finite 32-bit float. A caller storing
            such vectors would corrupt its index without noticing.
    """
    if len(answer.vectors) != count:
        raise ValueError(f"{len(answer.vectors)} vectors for {count} inputs")
    by_index = {vector.index: vector.values for vector in answer.vectors}
    if by_index.keys() != set(range(count)):
        raise ValueError("vector indexes that do not match the inputs one to one")
    ordered = []
    for index in range(count):
        values = array("f", by_index[index])
        if len(values) != dimensions:
            raise ValueError(
                f"a vector of {len(values)} dimensions for input {index}, expected {dimensions}"
            )
        if not all(map(isfinite, values)):
            raise ValueError(f"a vector with values that are not finite for input {index}")
        ordered.append(values)
    return tuple(ordered)
