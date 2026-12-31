"""Shared request, response, and decision schemas."""

import json
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

from router.images import (
    ContentPartError,
    ImageInput,
    MessagePart,
    check_totals,
    check_undecoded_totals,
    join_text,
    parse_content_parts,
)
from router.prompt_cache import PromptCacheRates, PromptCacheUsage
from router.response_format import StructuredFormat


class DomainTag(StrEnum):
    """Supported task domains extracted during observation."""

    CODE = "code"
    MEDICAL = "medical"
    LEGAL = "legal"
    GENERAL = "general"


class LatencyRequirement(StrEnum):
    """Latency profile requested or inferred for a prompt."""

    REALTIME = "realtime"
    BATCH = "batch"


class RoutingStrategyName(StrEnum):
    """Names of pluggable routing strategies."""

    RULE_BASED = "rule-based"
    CLASSIFIER = "classifier"
    COST_OPTIMAL = "cost-optimal"
    LATENCY_AWARE = "latency-aware"
    RELIABILITY_AWARE = "reliability-aware"
    WEIGHTED_BLEND = "weighted-blend"
    BUDGET_AWARE = "budget-aware"
    STICKY_SESSION = "sticky-session"
    VALUE = "value"
    CANARY = "canary"
    LATENCY_BUDGET = "latency-budget"
    ADAPTIVE_TIMEOUT = "adaptive-timeout"
    COMPLEXITY_TIER = "complexity-tier"
    ROUND_ROBIN = "round-robin"
    CASCADE = "cascade"
    EPSILON_GREEDY = "epsilon-greedy"
    ADAPTIVE_EXPLORATION = "adaptive-exploration"
    TOKEN_BUDGET = "token-budget"  # noqa: S105  # strategy name, not a secret
    GEO_REGION = "geo-region"
    SLO_AWARE = "slo-aware"
    SEMANTIC_CACHE = "semantic-cache"
    LEAST_BUSY = "least-busy"
    PROMPT_PREFIX_CACHE = "prompt-prefix-cache"
    CONCURRENCY_CAP = "concurrency-cap"
    SOFT_RATE_LIMIT = "soft-rate-limit"
    FAILOVER_PRIORITY = "failover-priority"
    PROVIDER_HEALTH_SCORE_BLEND = "provider-health-score-blend"
    HEALTH_COST_LATENCY = "health-cost-latency"
    COST_LATENCY_PARETO = "cost-latency-pareto"
    TOKEN_BUCKET_BURST = "token-bucket-burst"  # noqa: S105  # strategy name, not a secret
    MODEL_TIER_RATE_LIMIT = "model-tier-rate-limit"
    PROVIDER_FAMILY_COST_CEILING = "provider-family-cost-ceiling"
    REGION_TIER_AFFINITY = "region-tier-affinity"
    SOFT_FAMILY_BUDGET = "soft-family-budget"
    STICKY_REGION_FAILOVER = "sticky-region-failover"
    CANARY_TIER_BLEND = "canary-tier-blend"
    LATENCY_SLO_SHED = "latency-slo-shed"
    SHADOW_TRAFFIC_MIRROR = "shadow-traffic-mirror"
    CANARY_COST_BLEND = "canary-cost-blend"
    TOKEN_COST_ANOMALY_SHED = "token-cost-anomaly-shed"  # noqa: S105  # strategy name, not a secret
    STICKY_TENANT_HASH = "sticky-tenant-hash"
    MULTI_REGION_LATENCY_HEDGE = "multi-region-latency-hedge"
    PROMPT_LENGTH_TIER_SHED = "prompt-length-tier-shed"
    RETRY_BUDGET_AWARE_FAILOVER = "retry-budget-aware-failover"
    CACHE_HIT_STICKY_WARM_POOL = "cache-hit-sticky-warm-pool"
    EMBEDDING_CACHE_KEY_NAMESPACE = "embedding-cache-key-namespace"
    CIRCUIT_BREAKER_HALF_OPEN_PROBE = "circuit-breaker-half-open-probe"
    SEMANTIC_CACHE_TTL_AFFINITY = "semantic-cache-ttl-affinity"
    PROVIDER_SPEND_TELEMETRY = "provider-spend-telemetry"
    CARBON_AWARE_PREFERENCE = "carbon-aware-preference"
    TENANT_CONCURRENCY_LEASE = "tenant-concurrency-lease"
    PROVIDER_ERROR_BUDGET_SHED = "provider-error-budget-shed"
    REGION_LATENCY_P99_SHED = "region-latency-p99-shed"
    STICKY_CANARY_COST = "sticky-canary-cost"
    QUEUE_DEPTH_FAIRNESS = "queue-depth-fairness"
    PROVIDER_QUOTA_FAIR_SHARE = "provider-quota-fair-share"
    ADAPTIVE_TIMEOUT_HEDGE = "adaptive-timeout-hedge"
    TOKEN_BUCKET_TENANT = "token-bucket-tenant"  # noqa: S105  # strategy name
    REGION_CARBON_BLEND = "region-carbon-blend"
    PROVIDER_WEIGHT_DECAY = "provider-weight-decay"
    RETRY_AFTER_RESPECT = "retry-after-respect"
    LATENCY_SLOPE_SHED = "latency-slope-shed"
    PROVIDER_HOURLY_COST_CEILING = "provider-hourly-cost-ceiling"
    QUALITY_WEIGHTED_STICKY = "quality-weighted-sticky"
    TOKEN_RPM_CEILING = "token-rpm-ceiling"  # noqa: S105  # strategy name
    PROVIDER_CIRCUIT_PROBE = "provider-circuit-probe"
    CARBON_LATENCY_BLEND = "carbon-latency-blend"
    ADAPTIVE_CONCURRENCY_CAP = "adaptive-concurrency-cap"
    PROVIDER_TOKEN_FAIR_SHARE = "provider-token-fair-share"  # noqa: S105  # strategy name
    REGION_FAILOVER_HYSTERESIS = "region-failover-hysteresis"
    TENANT_BUDGET_CASCADE = "tenant-budget-cascade"
    PROVIDER_ERROR_BUDGET_RESET = "provider-error-budget-reset"
    STICKY_REGION_WARMUP = "sticky-region-warmup"
    TENANT_QUOTA_BURST = "tenant-quota-burst"
    PROVIDER_TAIL_LATENCY_HEDGE = "provider-tail-latency-hedge"
    STICKY_SESSION_MIGRATE = "sticky-session-migrate"
    PROVIDER_COLD_START_BIAS = "provider-cold-start-bias"
    TENANT_FAIR_QUEUE = "tenant-fair-queue"
    STICKY_REGION_DRAIN = "sticky-region-drain"
    PROVIDER_CANARY_SHADOW_SPLIT = "provider-canary-shadow-split"
    STICKY_MODEL_PIN_EXPIRE = "sticky-model-pin-expire"
    TENANT_PRIORITY_LANES = "tenant-priority-lanes"
    REQUEST_CLASS_QOS = "request-class-qos"
    DEADLINE_AWARE_PICK = "deadline-aware-pick"
    PROVIDER_SUCCESS_FLOOR = "provider-success-floor"
    MODEL_CAPABILITY_GATE = "model-capability-gate"
    PROVIDER_WARMUP_WEIGHT = "provider-warmup-weight"
    TENANT_SOFT_ISOLATION = "tenant-soft-isolation"
    STRUCTURED_OUTPUT_PREFER = "structured-output-prefer"
    PROVIDER_EXCLUSION = "provider-exclusion"
    PROMPT_INJECTION_RISK_SHED = "prompt-injection-risk-shed"
    THINKING_MODEL_PREFER = "thinking-model-prefer"
    TOOL_CALLING_PREFER = "tool-calling-prefer"
    MULTIMODAL_INPUT_PREFER = "multimodal-input-prefer"
    STREAMING_PREFER = "streaming-prefer"
    LONG_CONTEXT_PREFER = "long-context-prefer"
    AUDIO_INPUT_PREFER = "audio-input-prefer"
    WEB_SEARCH_PREFER = "web-search-prefer"
    COMPUTER_USE_PREFER = "computer-use-prefer"
    IMAGE_GEN_PREFER = "image-gen-prefer"
    CODE_EXECUTION_PREFER = "code-execution-prefer"
    VIDEO_INPUT_PREFER = "video-input-prefer"
    PDF_INPUT_PREFER = "pdf-input-prefer"
    BATCH_API_PREFER = "batch-api-prefer"
    REASONING_EFFORT_PREFER = "reasoning-effort-prefer"
    TRANSCRIPTION_PREFER = "transcription-prefer"
    MODERATION_PREFER = "moderation-prefer"
    PREDICTED_OUTPUTS_PREFER = "predicted-outputs-prefer"
    PROMPT_CACHING_PREFER = "prompt-caching-prefer"
    FINE_TUNE_PREFER = "fine-tune-prefer"
    EMBEDDINGS_PREFER = "embeddings-prefer"
    RESPONSES_API_PREFER = "responses-api-prefer"
    FILE_SEARCH_PREFER = "file-search-prefer"
    VECTOR_STORE_PREFER = "vector-store-prefer"
    REALTIME_API_PREFER = "realtime-api-prefer"
    MCP_PREFER = "mcp-prefer"
    LOGPROBS_PREFER = "logprobs-prefer"
    BACKGROUND_MODE_PREFER = "background-mode-prefer"
    PARALLEL_TOOL_PREFER = "parallel-tool-prefer"
    DEEP_RESEARCH_PREFER = "deep-research-prefer"
    AGENTS_API_PREFER = "agents-api-prefer"
    WEBHOOK_PREFER = "webhook-prefer"
    MEMORY_TOOL_PREFER = "memory-tool-prefer"
    FEEDBACK_AWARE = "feedback-aware"
    AB_TEST = "ab"


TOOL_CAPABILITY = "tools"
"""Capability name (``/v1/models`` ``nexus.capabilities``) of models that can call functions."""

TOOL_NAME_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
"""Function names every provider accepts (OpenAI's documented rule)."""

MAX_TOOLS = 128
"""Most tools one request may offer (OpenAI's documented limit)."""

TOOL_ERROR_PREFIX = "Error: "
"""Prefix of a tool result the client marked as failed (Anthropic ``tool_result.is_error``).

The router's tool-result format (OpenAI's ``role: "tool"``) has no error flag;
the PII scrubber scrubs what follows the prefix as the original result.
"""

MIN_TOOL_OUTPUT_TOKENS = 16
"""Smallest ``max_tokens`` of a request that uses tools.

The OpenAI Responses API, which serves OpenAI tool calls, rejects a smaller
``max_output_tokens``; requiring it for every provider keeps the client's limit
and the budget estimate exact whichever model is routed.
"""


class ToolCallFunction(BaseModel):
    """Function name and JSON-encoded arguments of one tool call."""

    model_config = ConfigDict(frozen=True)

    name: str
    arguments: str


class ToolCall(BaseModel):
    """OpenAI ``tool_calls[]`` entry: a function call the model asks the client to run."""

    model_config = ConfigDict(frozen=True)

    id: str
    type: Literal["function"] = "function"
    function: ToolCallFunction


class FunctionDefinition(BaseModel):
    """OpenAI ``tools[].function``: name, description, and JSON Schema parameters.

    ``parameters`` must be an object schema (``"type": "object"``): OpenAI,
    Anthropic (``input_schema``), and Gemini all require one, so a schema only
    some providers accept would make routing outcomes depend on the provider.
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(pattern=TOOL_NAME_PATTERN)
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None

    @field_validator("parameters")
    @classmethod
    def _require_object_schema(cls, parameters: dict[str, Any] | None) -> dict[str, Any] | None:
        """Reject parameter schemas whose ``type`` is not ``"object"``."""
        if parameters is not None and parameters.get("type") != "object":
            raise ValueError('must be a JSON Schema object with "type": "object"')
        return parameters

    def parameters_schema(self) -> dict[str, Any]:
        """Return the JSON Schema of the arguments (an empty object schema when omitted)."""
        if self.parameters is None:
            return {"type": "object", "properties": {}}
        return self.parameters


class ToolDefinition(BaseModel):
    """OpenAI function tool offered to the model."""

    model_config = ConfigDict(frozen=True)

    type: Literal["function"] = "function"
    function: FunctionDefinition


class ToolChoiceFunction(BaseModel):
    """Function named by a forced ``tool_choice``."""

    model_config = ConfigDict(frozen=True)

    name: str


class NamedToolChoice(BaseModel):
    """``{"type": "function", "function": {"name": ...}}``: the model must call this function."""

    model_config = ConfigDict(frozen=True)

    type: Literal["function"] = "function"
    function: ToolChoiceFunction


ToolChoice = Literal["none", "auto", "required"] | NamedToolChoice


class ToolConfig(BaseModel):
    """Validated function-calling settings of one request.

    ``tools`` holds 1 to ``MAX_TOOLS`` uniquely named functions, and a named
    ``tool_choice`` must name one of them. ``tool_choice`` and
    ``parallel_tool_calls`` stay ``None`` when the client omitted them, so
    adapters send provider defaults.
    """

    model_config = ConfigDict(frozen=True)

    tools: tuple[ToolDefinition, ...] = Field(min_length=1, max_length=MAX_TOOLS)
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: bool | None = None

    @model_validator(mode="after")
    def _check_names(self) -> "ToolConfig":
        """Reject duplicate function names and a ``tool_choice`` naming no declared tool."""
        names = self.tool_names
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate function names in tools: {', '.join(duplicates)}")
        forced = self.forced_function
        if forced is not None and forced not in names:
            raise ValueError(f"tool_choice names function '{forced}', which tools does not declare")
        return self

    @property
    def forced_function(self) -> str | None:
        """Return the function a named ``tool_choice`` forces, if any."""
        if isinstance(self.tool_choice, NamedToolChoice):
            return self.tool_choice.function.name
        return None

    @property
    def tool_names(self) -> list[str]:
        """Return the declared function names in request order."""
        return [tool.function.name for tool in self.tools]

    def canonical(self) -> dict[str, Any]:
        """Return a JSON-serializable form for cache keys and token estimates."""
        return {
            "tools": [tool.model_dump(exclude_none=True) for tool in self.tools],
            "tool_choice": (
                self.tool_choice.model_dump()
                if isinstance(self.tool_choice, NamedToolChoice)
                else self.tool_choice
            ),
            "parallel_tool_calls": self.parallel_tool_calls,
        }


CONTENT_PART_ERROR = "content_part"
"""Pydantic error type of an invalid content part (``ctx``: ``path``, ``reason``, ``code``)."""

_RUN_SEPARATOR = "\x1d"
"""Joins text runs for a scrubber: white space to its patterns, but not found in normal text."""

_MESSAGE_OVERHEAD_BYTES = 64
"""Allowance per message for the field names a provider's format adds."""


def _validation_error(error: ContentPartError) -> PydanticCustomError:
    """Return the pydantic error that carries ``error`` to the API layer."""
    context = {"path": error.path, "reason": error.reason, "code": error.code}
    return PydanticCustomError(CONTENT_PART_ERROR, "{reason}", context)


_CONTENT_SCHEMA = {
    "anyOf": [
        {"type": "string"},
        {
            "type": "array",
            "minItems": 1,
            "items": {
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "text"},
                            "text": {"type": "string"},
                        },
                        "required": ["type", "text"],
                    },
                    {
                        "type": "object",
                        "description": "User messages only.",
                        "properties": {
                            "type": {"const": "image_url"},
                            "image_url": {
                                "type": "object",
                                "properties": {
                                    "url": {
                                        "type": "string",
                                        "description": "data:image/png;base64,...",
                                    },
                                    "detail": {"enum": ["auto", "low", "high", "original"]},
                                },
                                "required": ["url"],
                            },
                        },
                        "required": ["type", "image_url"],
                    },
                ]
            },
        },
    ]
}


class ChatMessage(BaseModel):
    """OpenAI-compatible chat message.

    An assistant message may carry ``tool_calls``; its ``content`` may then be
    ``null`` (or omitted), which is stored as an empty string. A ``tool``
    message answers one of those calls through ``tool_call_id``.

    ``content`` may be sent as an array of parts. It always holds the message's text
    afterwards, so an array of text parts is the same message as the joined string.
    Images are kept apart (``parts``, ``images``): they never appear in ``repr`` or in a
    dump, so no log or record can write them by accident.
    """

    role: Literal["system", "user", "assistant", "tool"] = "user"
    content: Annotated[str, WithJsonSchema(_CONTENT_SCHEMA, mode="validation")]
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = Field(default=None, min_length=1)
    _parts: tuple[MessagePart, ...] = PrivateAttr(default=())

    @model_validator(mode="wrap")
    @classmethod
    def _read_content_parts(
        cls, data: object, handler: ModelWrapValidatorHandler["ChatMessage"]
    ) -> "ChatMessage":
        """Accept ``content`` as an array of ``text`` and (for users) ``image_url`` parts."""
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            return handler(data)
        try:
            parts = parse_content_parts(data["content"], data.get("role", "user"))
        except ContentPartError as error:
            raise _validation_error(error) from None
        message = handler({**data, "content": join_text(parts)})
        if any(isinstance(part, ImageInput) for part in parts):
            message._parts = parts
        return message

    @property
    def images(self) -> tuple[ImageInput, ...]:
        """Return the message's images in request order."""
        return tuple(part for part in self._parts if isinstance(part, ImageInput))

    @property
    def parts(self) -> tuple[MessagePart, ...]:
        """Return the text runs and images in order; empty for a message without images.

        ``content`` is authoritative: if it was replaced (a redaction through
        ``model_copy``), the new text comes first and the original runs are dropped.
        """
        if self._parts and join_text(self._parts) != self.content:
            return (self.content, *self.images)
        return self._parts

    def map_text(self, transform: Callable[[str], str]) -> "ChatMessage":
        """Return a copy with ``transform`` applied to the text, images unchanged.

        The runs are transformed as one text, so a match that an image splits is
        found. If ``transform`` replaced text across an image, the runs can no longer
        be told apart: the new text then comes first and the images follow in order.
        """
        parts = self.parts
        runs = [part for part in parts if isinstance(part, str)]
        if len(runs) < 2:
            changed = [transform(self.content)]
        else:
            changed = transform(_RUN_SEPARATOR.join(runs)).split(_RUN_SEPARATOR)
            if len(changed) != len(runs):
                changed = [transform("\n".join(runs))]
        message = self.model_copy(update={"content": "\n".join(changed)})
        if runs and len(changed) == len(runs):
            texts = iter(changed)
            message._parts = tuple(next(texts) if isinstance(part, str) else part for part in parts)
        return message

    @model_validator(mode="before")
    @classmethod
    def _normalize_tool_fields(cls, data: object) -> object:
        """Accept ``content: null`` next to ``tool_calls``; treat ``tool_calls: []`` as absent."""
        if not isinstance(data, dict):
            return data
        if data.get("tool_calls") == []:
            data = {**data, "tool_calls": None}
        calls_tools = data.get("role") == "assistant" and bool(data.get("tool_calls"))
        if calls_tools and data.get("content") is None:
            data = {**data, "content": ""}
        return data


def _check_image_totals(messages: object) -> object:
    """Refuse excess images before the messages, and so the images, are parsed."""
    try:
        check_undecoded_totals(messages)
    except ContentPartError as error:
        raise _validation_error(error) from None
    return messages


IncomingMessages = Annotated[list[ChatMessage], BeforeValidator(_check_image_totals)]
"""``messages`` of a request body: the totals of its images are checked first."""


class KeyLimits(BaseModel):
    """Limits of the gateway API key (virtual key) a request was admitted with.

    The API layer attaches them; the engine routes only to ``allowed_models``
    (``None`` permits every catalog model) and skips candidates whose estimated
    cost exceeds ``remaining_budget_usd`` (``None`` means no key budget).
    """

    model_config = ConfigDict(frozen=True)

    allowed_models: frozenset[str] | None = None
    remaining_budget_usd: float | None = None


class RouterRequest(BaseModel):
    """Internal request shape consumed by the routing engine."""

    model_config = ConfigDict(frozen=True)

    request_id: str
    messages: list[ChatMessage]
    api_key_id: str = "anonymous"
    key_limits: KeyLimits | None = None
    tenant_id: str | None = None
    user_id: str = "anonymous"
    session_id: str = "default"
    requested_model: str | None = None
    strategy: RoutingStrategyName | None = None
    token_budget: int = Field(default=4096, ge=1)
    region: str | None = None
    max_tokens: int = Field(default=512, ge=1)
    stream: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    tool_config: ToolConfig | None = None
    response_format: StructuredFormat = None
    prompt_id: str | None = None
    prompt_version: int | None = None
    prompt_digest: str | None = None

    @model_validator(mode="after")
    def _limit_images(self) -> "RouterRequest":
        """Refuse images that some provider would reject for their number or total size."""
        images = self.images
        if not images:
            return self
        text = json.dumps(self.token_estimate_text, ensure_ascii=False).encode()
        request_bytes = (
            sum(len(image.data) for image in images)
            + len(text)
            + _MESSAGE_OVERHEAD_BYTES * len(self.messages)
        )
        try:
            check_totals(len(images), sum(image.size_bytes for image in images), request_bytes)
        except ContentPartError as error:
            raise _validation_error(error) from None
        return self

    @property
    def prompt_text(self) -> str:
        """Return the concatenated prompt text used by classifiers."""
        return "\n".join(message.content for message in self.messages)

    @property
    def images(self) -> tuple[ImageInput, ...]:
        """Return every image of the conversation in request order."""
        return tuple(image for message in self.messages for image in message.images)

    @property
    def uses_tools(self) -> bool:
        """Return whether the request offers tools or replays tool calls and results.

        Such a request can only be served by a model with the ``tools`` capability.
        """
        return self.tool_config is not None or any(
            message.tool_calls or message.role == "tool" for message in self.messages
        )

    @property
    def token_estimate_text(self) -> str:
        """Return the text the prompt-token estimate counts.

        Providers bill tool definitions, the assistant's earlier tool calls, and
        a response schema as prompt tokens, so they are appended to
        ``prompt_text``. Requests without any estimate exactly ``prompt_text``.
        """
        parts = [self.prompt_text]
        if self.tool_config is not None:
            parts.append(json.dumps(self.tool_config.canonical(), sort_keys=True))
        parts.extend(
            f"{call.function.name}{call.function.arguments}"
            for message in self.messages
            for call in message.tool_calls or ()
        )
        if self.response_format is not None and self.response_format.type == "json_schema":
            parts.append(self.response_format.canonical_json())
        return "\n".join(parts)


class TaskSignals(BaseModel):
    """Signals extracted from a request during the observe phase."""

    complexity_score: float = Field(ge=0.0, le=1.0)
    domain_tag: DomainTag
    latency_requirement: LatencyRequirement
    token_budget: int = Field(ge=1)
    prompt_tokens_estimate: int = Field(ge=0)


def _assert_discount(cached_rate: float | None, input_rate: float) -> None:
    """Refuse a cached-input rate above the input rate, most likely a typing error."""
    if cached_rate is not None and cached_rate > input_rate:
        raise ValueError("cached_input_cost_per_1k must not exceed input_cost_per_1k")


class LongPromptPricing(BaseModel):
    """Whole-request rates a provider bills once a prompt exceeds a token threshold.

    GPT-6 models bill 2x input and 1.5x output above 272K input tokens, and Claude
    Haiku 5.5 bills $0.50/$2.50 per 1M above 100K prompt tokens. In both cases the
    higher rates apply to the entire request, not only to the tokens past the
    threshold. ``cached_input_cost_per_1k`` is the tier's rate for prompt tokens
    the provider read from its prompt cache; without it they bill as normal input.
    """

    model_config = ConfigDict(frozen=True)

    threshold_tokens: int = Field(ge=1)
    input_cost_per_1k: float = Field(ge=0.0)
    output_cost_per_1k: float = Field(ge=0.0)
    cached_input_cost_per_1k: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def _cached_input_is_a_discount(self) -> Self:
        _assert_discount(self.cached_input_cost_per_1k, self.input_cost_per_1k)
        return self

    def rates_for(self, input_tokens: int, base_rates: tuple[float, float]) -> tuple[float, float]:
        """Return the per-1K ``(input, output)`` rates billed for ``input_tokens``.

        Args:
            input_tokens: Prompt tokens of the request.
            base_rates: Standard per-1K ``(input, output)`` rates.

        Returns:
            The long-prompt rates above the threshold, otherwise ``base_rates``.
        """
        if input_tokens > self.threshold_tokens:
            return self.input_cost_per_1k, self.output_cost_per_1k
        return base_rates


class ModelCandidate(BaseModel):
    """A routable model and its operating characteristics.

    ``cached_input_cost_per_1k`` is the rate for prompt tokens the provider read
    from its prompt cache. It applies to models billed at their catalog prices
    (those missing from their adapter's price table); without it cached tokens
    bill as normal input.
    """

    model: str
    provider: str
    quality_score: float = Field(ge=0.0, le=1.0)
    input_cost_per_1k: float = Field(ge=0.0)
    output_cost_per_1k: float = Field(ge=0.0)
    supports_domains: set[DomainTag]
    supports_realtime: bool = True
    context_window: int = Field(default=128_000, ge=1)
    max_input_tokens: int | None = Field(default=None, ge=1)
    long_prompt_pricing: LongPromptPricing | None = None
    cached_input_cost_per_1k: float | None = Field(default=None, ge=0.0)
    supported_regions: set[str] = Field(default_factory=lambda: {"global"})

    @model_validator(mode="after")
    def _cached_input_is_a_discount(self) -> Self:
        _assert_discount(self.cached_input_cost_per_1k, self.input_cost_per_1k)
        return self

    @property
    def input_token_limit(self) -> int:
        """Return the largest prompt this model accepts.

        Some models cap input below their total window (GPT-6 accepts at most
        922K input tokens of its 1.05M window); others accept prompts up to the
        full ``context_window``.
        """
        if self.max_input_tokens is None:
            return self.context_window
        return min(self.context_window, self.max_input_tokens)

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        """Estimate request cost in USD for this candidate.

        Long prompts are billed at ``long_prompt_pricing`` rates for the whole
        request when the candidate defines a prompt-length pricing tier.

        Args:
            input_tokens: Estimated input tokens.
            output_tokens: Estimated output tokens.

        Returns:
            Estimated cost in USD.
        """
        input_rate, output_rate = self.input_cost_per_1k, self.output_cost_per_1k
        if self.long_prompt_pricing is not None:
            input_rate, output_rate = self.long_prompt_pricing.rates_for(
                input_tokens, (input_rate, output_rate)
            )
        input_cost = (input_tokens / 1000.0) * input_rate
        output_cost = (output_tokens / 1000.0) * output_rate
        return input_cost + output_cost

    def prompt_cache_rates(self, input_tokens: int) -> PromptCacheRates:
        """Return the catalog's input and cached-input rates for a prompt of this size."""
        tier = self.long_prompt_pricing
        priced = tier if tier is not None and input_tokens > tier.threshold_tokens else self
        return PromptCacheRates(
            input=priced.input_cost_per_1k, cached=priced.cached_input_cost_per_1k
        )


class RoutingDecision(BaseModel):
    """Output of the decide phase."""

    chosen_model: str
    provider: str
    routing_strategy: RoutingStrategyName
    rationale: str
    fallback_chain: list[str] = Field(default_factory=list)


FinishReason = Literal["stop", "length", "tool_calls"]
"""Normalized stop reason: ``length`` when output hit the token cap, ``tool_calls``
when the model stopped to call tools, otherwise ``stop``."""


UsageSide = Literal["input", "output"]


class ProviderResponse(BaseModel):
    """Provider-normalized completion response.

    ``refusal`` is set only for requests with a ``response_format``: the model
    declined, and ``content`` is empty. Other requests get the refusal as text.

    ``input_tokens`` counts the whole prompt for every provider, including the
    tokens in ``prompt_cache`` (Anthropic reports those separately).
    ``prompt_cache_savings_usd`` is how much less ``cost_usd`` is than the same
    request without the provider's prompt cache; negative after a cache write.
    ``unreported_usage`` names the token counts the provider did not fully report;
    the router completes them with its own estimates.
    """

    content: str
    model: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)
    finish_reason: FinishReason = "stop"
    tool_calls: list[ToolCall] = Field(default_factory=list)
    refusal: str | None = None
    prompt_cache: PromptCacheUsage = Field(default_factory=PromptCacheUsage)
    prompt_cache_savings_usd: float = 0.0
    unreported_usage: frozenset[UsageSide] = frozenset()

    def billed(self, full_cost_usd: float, rates: PromptCacheRates | None) -> "ProviderResponse":
        """Return the response priced at ``full_cost_usd`` less the prompt-cache savings.

        Args:
            full_cost_usd: Cost with every input token at the full input rate.
            rates: The model's prompt-cache rates; ``None`` bills the full rate.
        """
        # Without a prompt count there is nothing to check the cache counts against yet;
        # the router uses them as the least the prompt can be, then bills again.
        input_known = "input" not in self.unreported_usage
        usage = self.prompt_cache.within(self.input_tokens) if input_known else self.prompt_cache
        savings = 0.0 if rates is None else rates.savings(usage)
        return self.model_copy(
            update={
                "prompt_cache": usage,
                "cost_usd": max(0.0, full_cost_usd - savings),
                "prompt_cache_savings_usd": savings,
            }
        )


class RouterResponse(BaseModel):
    """Unified completion response returned by Nexus LLM Router.

    ``tool_calls``, ``refusal`` and ``prompt_cache`` are excluded from
    serialization: the API renders them in ``choices[0].message`` and ``usage``,
    and the ``router`` block does not repeat them.
    """

    content: str
    model_used: str
    routing_strategy: RoutingStrategyName
    latency_ms: float = Field(ge=0.0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)
    rationale: str
    request_id: str
    finish_reason: FinishReason = "stop"
    tool_calls: list[ToolCall] = Field(default_factory=list, exclude=True)
    refusal: str | None = Field(default=None, exclude=True)
    prompt_cache: PromptCacheUsage = Field(default_factory=PromptCacheUsage, exclude=True)


class AuditRecord(BaseModel):
    """Durable audit record for a routing decision.

    ``api_key_id`` is the caller's non-reversible key fingerprint and
    ``tenant_id`` its optional ``X-Tenant-Id``; together they scope feedback on
    the request. ``domain`` is the analyzer's domain tag. For tool-calling
    requests, ``tool_count`` is the number of tools offered and
    ``tool_call_names`` the functions the model called; tool arguments and
    tool results are never recorded. ``cached_tokens``, ``cache_write_tokens`` and
    ``prompt_cache_savings_usd`` are present when the provider's prompt cache was used.
    ``usage_estimated`` is present, and true, when the provider reported no usable
    token count, so the tokens and cost are estimates.
    ``images`` lists the type, size, and SHA-256 of each image sent, never its content.
    """

    request_id: str
    chosen_model: str
    provider: str
    routing_strategy: RoutingStrategyName
    rationale: str
    latency_ms: float
    token_cost: float
    input_tokens: int
    output_tokens: int
    state: str
    api_key_id: str | None = None
    tenant_id: str | None = None
    domain: DomainTag | None = None
    tool_count: int | None = None
    tool_call_names: list[str] | None = None
    images: list[dict[str, str | int]] | None = None
    prompt_id: str | None = None
    prompt_version: int | None = None
    prompt_digest: str | None = None
    cached_tokens: int | None = None
    cache_write_tokens: int | None = None
    prompt_cache_savings_usd: float | None = None
    usage_estimated: Literal[True] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_tool_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Keep audit lines unchanged by dropping unset tool, image, prompt and usage fields."""
        data: dict[str, Any] = handler(self)
        for key in (
            "tool_count",
            "tool_call_names",
            "images",
            "prompt_id",
            "prompt_version",
            "prompt_digest",
            "cached_tokens",
            "cache_write_tokens",
            "prompt_cache_savings_usd",
            "usage_estimated",
        ):
            if data.get(key) is None:
                data.pop(key, None)
        return data
