"""FastAPI request and response schemas."""

from datetime import datetime
from time import time
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    field_validator,
    model_serializer,
    model_validator,
)

from api.unicode_text import UnicodeRequest
from router.feedback import METRIC_PATTERN
from router.response_format import StructuredFormat
from router.schemas import (
    MAX_TOOLS,
    IncomingMessages,
    RouterResponse,
    RoutingStrategyName,
    ToolCall,
    ToolChoice,
    ToolConfig,
    ToolDefinition,
)
from safety.spend_ledger import SpendSummary

DEFAULT_MAX_TOKENS = 512
FEEDBACK_COMMENT_MAX_CHARS = 1000
_METADATA_MAX_PAIRS = 16
_METADATA_MAX_KEY_CHARS = 64
_METADATA_MAX_VALUE_CHARS = 512


class ChatCompletionRequest(UnicodeRequest):
    """OpenAI-compatible chat completion request.

    ``tools`` (function tools only), ``tool_choice``, and ``parallel_tool_calls``
    enable tool calling; an empty ``tools`` list counts as no tools. The
    deprecated ``functions`` / ``function_call`` parameters are accepted only
    so they can be rejected with a 400 instead of being silently ignored.
    ``response_format`` asks for JSON output; ``{"type": "text"}`` is read as absent.
    """

    model: str | None = None
    messages: IncomingMessages = Field(default_factory=list)
    prompt_id: str | None = Field(
        default=None,
        description="Registered prompt template id to render via /v1/prompts.",
    )
    prompt_version: StrictInt | None = Field(
        default=None,
        ge=1,
        description="Optional immutable version number of prompt_id to render.",
    )
    prompt_label: str | None = Field(
        default=None,
        description="Optional environment label (e.g. production) of prompt_id to render.",
    )
    prompt_variables: dict[str, str] | None = Field(
        default=None,
        description="Template variable values for {{placeholder}} substitution.",
    )
    max_tokens: int = Field(
        default=DEFAULT_MAX_TOKENS,
        ge=1,
        validation_alias=AliasChoices("max_completion_tokens", "max_tokens"),
        description="Output token ceiling; the legacy max_tokens spelling is also accepted.",
    )
    temperature: float = Field(default=1.0)
    stream: bool = False
    user: str | None = None
    tools: list[ToolDefinition] | None = Field(default=None, max_length=MAX_TOOLS)
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: StrictBool | None = None
    response_format: StructuredFormat = None
    functions: Any = Field(
        default=None,
        exclude=True,
        description="Deprecated; rejected with 400 (send tools).",
        json_schema_extra={"deprecated": True},
    )
    function_call: Any = Field(
        default=None,
        exclude=True,
        description="Deprecated; rejected with 400 (send tool_choice).",
        json_schema_extra={"deprecated": True},
    )

    @model_validator(mode="before")
    @classmethod
    def _one_output_limit(cls, data: object) -> object:
        if isinstance(data, dict) and "max_completion_tokens" in data and "max_tokens" in data:
            raise ValueError("send only one of max_completion_tokens and max_tokens")
        return data

    def tool_config(self) -> ToolConfig | None:
        """Return the request's tool settings, or ``None`` when it offers no tools."""
        if not self.tools:
            return None
        return ToolConfig(
            tools=tuple(self.tools),
            tool_choice=self.tool_choice,
            parallel_tool_calls=self.parallel_tool_calls,
        )


class PromptTokensDetails(BaseModel):
    """Prompt tokens the provider read from and wrote to its own prompt cache.

    Both counts are part of the prompt tokens.
    """

    cached_tokens: int = 0
    cache_write_tokens: int = 0

    @classmethod
    def from_router_response(cls, router_response: RouterResponse) -> Self:
        """Build the breakdown from a router response."""
        return cls(
            cached_tokens=router_response.prompt_cache.cached_tokens,
            cache_write_tokens=router_response.prompt_cache.write_tokens,
        )


class Usage(BaseModel):
    """OpenAI-compatible token usage payload."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_tokens_details: PromptTokensDetails = Field(default_factory=PromptTokensDetails)


class ChatCompletionMessage(BaseModel):
    """OpenAI-compatible assistant message payload.

    ``content`` is ``null`` when the model only called tools, or refused a request
    with a ``response_format`` (``refusal`` then holds its explanation).
    ``tool_calls`` and ``refusal`` are omitted from the JSON when absent.
    """

    role: Literal["assistant"] = "assistant"
    content: str | None
    refusal: str | None = None
    tool_calls: list[ToolCall] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Keep text-only messages in their ``{"role", "content"}`` shape."""
        data: dict[str, Any] = handler(self)
        for name in ("tool_calls", "refusal"):
            if data.get(name) is None:
                data.pop(name, None)
        return data


class ChatCompletionChoice(BaseModel):
    """OpenAI-compatible chat completion choice."""

    index: int = 0
    message: ChatCompletionMessage
    finish_reason: str = "stop"


class ChatCompletionResponse(BaseModel):
    """OpenAI-compatible response with router metadata."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: Usage
    router: RouterResponse

    @classmethod
    def from_router_response(cls, router_response: RouterResponse) -> "ChatCompletionResponse":
        """Build an OpenAI-compatible response from a router response.

        Args:
            router_response: Router response.

        Returns:
            OpenAI-compatible completion response.
        """
        return cls(
            id=f"chatcmpl-{uuid4().hex}",
            created=int(time()),
            model=router_response.model_used,
            choices=[
                ChatCompletionChoice(
                    message=ChatCompletionMessage(
                        content=(
                            router_response.content
                            if router_response.content
                            or not (router_response.tool_calls or router_response.refusal)
                            else None
                        ),
                        refusal=router_response.refusal,
                        tool_calls=list(router_response.tool_calls) or None,
                    ),
                    finish_reason=router_response.finish_reason,
                ),
            ],
            usage=Usage(
                prompt_tokens=router_response.input_tokens,
                completion_tokens=router_response.output_tokens,
                total_tokens=router_response.input_tokens + router_response.output_tokens,
                prompt_tokens_details=PromptTokensDetails.from_router_response(router_response),
            ),
            router=router_response,
        )


class SpendRecordRequest(UnicodeRequest):
    """Request body for recording a spend event via the API."""

    request_id: str
    tenant: str = "anonymous"
    provider: str
    model: str
    cost_usd: float = Field(ge=0.0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class PromptCacheSpend(BaseModel):
    """What the providers' prompt caches did to the spend in a summary.

    ``savings_usd`` is already subtracted from ``total_cost_usd``. It is negative
    when cache writes cost more than cache reads saved.
    """

    cached_tokens: int
    cache_write_tokens: int
    savings_usd: float


class SpendSummaryResponse(BaseModel):
    """Aggregated spend summary payload."""

    total_cost_usd: float
    request_count: int
    by_tenant: dict[str, float]
    by_provider: dict[str, float]
    by_model: dict[str, float]
    prompt_cache: PromptCacheSpend

    @classmethod
    def from_summary(cls, summary: SpendSummary) -> Self:
        """Build the payload from a ledger summary."""
        return cls(
            total_cost_usd=summary.total_cost_usd,
            request_count=summary.request_count,
            by_tenant=summary.by_tenant,
            by_provider=summary.by_provider,
            by_model=summary.by_model,
            prompt_cache=PromptCacheSpend(
                cached_tokens=summary.cached_tokens,
                cache_write_tokens=summary.cache_write_tokens,
                savings_usd=summary.prompt_cache_savings_usd,
            ),
        )


FeedbackValue = StrictBool | Annotated[float, Field(ge=0.0, le=1.0, strict=True)]


class FeedbackCreateRequest(UnicodeRequest):
    """``POST /v1/feedback`` body; unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=128)
    metric: str = Field(default="quality", pattern=METRIC_PATTERN)
    value: FeedbackValue
    comment: str | None = Field(default=None, max_length=FEEDBACK_COMMENT_MAX_CHARS)
    source: Literal["human", "automated"] = "human"


class FeedbackObject(BaseModel):
    """Stored feedback with the routing snapshot of the request it rates."""

    id: str
    object: Literal["feedback"] = "feedback"
    request_id: str
    metric: str
    value: bool | float
    source: Literal["human", "automated"]
    comment: str | None
    model: str
    provider: str
    strategy: str
    domain: str
    created_at: int
    updated_at: int


class FeedbackSummaryGroup(BaseModel):
    """Feedback aggregate for one ``group_by`` value."""

    key: str
    n: int
    positives: int | None
    mean: float
    ci_low: float
    ci_high: float


class FeedbackSummaryResponse(BaseModel):
    """``GET /v1/feedback/summary`` payload for the caller's own feedback."""

    object: Literal["feedback.summary"] = "feedback.summary"
    metric: str
    group_by: Literal["model", "strategy", "domain", "provider"]
    kind: Literal["boolean", "numeric"] | None
    interval: Literal["wilson", "normal"] | None
    confidence: float = 0.95
    since: datetime | None
    n: int
    groups: list[FeedbackSummaryGroup]


class ResponseCreateRequest(UnicodeRequest):
    """OpenAI Responses API ``POST /v1/responses`` request (supported subset).

    Unknown fields are ignored, mirroring ``ChatCompletionRequest``. Known
    Responses features that nexus cannot honor (stored state, tools, prompt
    templates, structured outputs) are declared here only so the endpoint can
    reject them explicitly instead of silently dropping them.
    """

    model: str | None = None
    input: str | list[dict[str, Any]] | None = None
    instructions: str | None = None
    max_output_tokens: int | None = Field(default=None, ge=16)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    stream: bool | None = False
    user: str | None = None
    safety_identifier: str | None = Field(default=None, max_length=128)
    metadata: dict[str, str] | None = None
    parallel_tool_calls: bool | None = None
    store: bool | None = None
    background: bool | None = None
    previous_response_id: str | None = None
    conversation: str | dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    prompt: dict[str, Any] | None = None
    text: dict[str, Any] | None = None

    @field_validator("metadata")
    @classmethod
    def _limit_metadata(cls, metadata: dict[str, str] | None) -> dict[str, str] | None:
        """Enforce the OpenAI metadata limits (16 pairs, 64-char keys, 512-char values)."""
        if metadata is None:
            return None
        if len(metadata) > _METADATA_MAX_PAIRS:
            raise ValueError(f"metadata supports at most {_METADATA_MAX_PAIRS} key-value pairs")
        for key, value in metadata.items():
            if len(key) > _METADATA_MAX_KEY_CHARS:
                raise ValueError(f"metadata keys must be at most {_METADATA_MAX_KEY_CHARS} chars")
            if len(value) > _METADATA_MAX_VALUE_CHARS:
                raise ValueError(
                    f"metadata values must be at most {_METADATA_MAX_VALUE_CHARS} chars"
                )
        return metadata


class EmbeddingCreateRequest(UnicodeRequest):
    """OpenAI ``POST /v1/embeddings`` request.

    Unknown fields are rejected: options such as another provider's task type
    change what the vectors mean, so dropping one silently would corrupt an
    index. ``input`` is checked by :func:`api.embeddings.input_texts`.
    """

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    input: Any = None
    dimensions: StrictInt | None = Field(default=None, ge=1)
    encoding_format: Literal["float", "base64"] | None = None
    user: str | None = None


class ResponseOutputText(BaseModel):
    """``output_text`` content part of an assistant output message."""

    type: Literal["output_text"] = "output_text"
    text: str
    annotations: list[dict[str, Any]] = Field(default_factory=list)
    logprobs: list[dict[str, Any]] = Field(default_factory=list)


class ResponseOutputMessage(BaseModel):
    """Assistant ``message`` output item."""

    id: str
    type: Literal["message"] = "message"
    status: Literal["in_progress", "completed", "incomplete"]
    role: Literal["assistant"] = "assistant"
    content: list[ResponseOutputText] = Field(default_factory=list)


class ResponseInputTokensDetails(PromptTokensDetails):
    """Input token breakdown."""


class ResponseOutputTokensDetails(BaseModel):
    """Output token breakdown."""

    reasoning_tokens: int = 0


class ResponseUsage(BaseModel):
    """Responses API token usage."""

    input_tokens: int
    input_tokens_details: ResponseInputTokensDetails = Field(
        default_factory=ResponseInputTokensDetails
    )
    output_tokens: int
    output_tokens_details: ResponseOutputTokensDetails = Field(
        default_factory=ResponseOutputTokensDetails
    )
    total_tokens: int


class ResponseErrorInfo(BaseModel):
    """Error attached to a ``failed`` response."""

    code: str
    message: str
    type: str | None = None
    param: str | None = None


class NexusRoutingMetadata(BaseModel):
    """Nexus routing decision attached to a Responses ``response`` or Anthropic ``message``."""

    routing_strategy: RoutingStrategyName
    rationale: str
    cost_usd: float
    latency_ms: float
    request_id: str

    @classmethod
    def from_router_response(cls, router_response: RouterResponse) -> "NexusRoutingMetadata":
        """Return the routing block for a routed completion.

        Args:
            router_response: Router response.

        Returns:
            Strategy, rationale, cost, latency, and request id of the route.
        """
        return cls(
            routing_strategy=router_response.routing_strategy,
            rationale=router_response.rationale,
            cost_usd=router_response.cost_usd,
            latency_ms=router_response.latency_ms,
            request_id=router_response.request_id,
        )


class ResponseObject(BaseModel):
    """OpenAI Responses API ``response`` object plus a namespaced ``nexus`` field."""

    id: str
    object: Literal["response"] = "response"
    created_at: int
    status: Literal["in_progress", "completed", "incomplete", "failed"]
    completed_at: int | None = None
    error: ResponseErrorInfo | None = None
    incomplete_details: dict[str, str] | None = None
    instructions: str | None = None
    max_output_tokens: int | None = None
    model: str
    output: list[ResponseOutputMessage] = Field(default_factory=list)
    parallel_tool_calls: bool = True
    previous_response_id: str | None = None
    background: bool = False
    store: bool = False
    temperature: float = 1.0
    text: dict[str, Any] = Field(default_factory=lambda: {"format": {"type": "text"}})
    tool_choice: str = "auto"
    tools: list[dict[str, Any]] = Field(default_factory=list)
    top_p: float | None = None
    truncation: Literal["disabled"] = "disabled"
    usage: ResponseUsage | None = None
    user: str | None = None
    safety_identifier: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    nexus: NexusRoutingMetadata | None = None


class ModelLongPromptPricing(BaseModel):
    """Whole-request rates billed once a prompt exceeds ``threshold_tokens``."""

    threshold_tokens: int
    input_per_1m_tokens: float
    output_per_1m_tokens: float


class ModelPricing(BaseModel):
    """List prices in USD per 1M tokens."""

    input_per_1m_tokens: float
    output_per_1m_tokens: float
    long_prompt: ModelLongPromptPricing | None = None


class ModelHealth(BaseModel):
    """Live provider health for a catalog model."""

    api_key_configured: bool
    routable: bool


class NexusModelInfo(BaseModel):
    """Nexus routing metadata for one catalog model."""

    provider: str
    context_window: int
    max_input_tokens: int | None
    pricing: ModelPricing
    capabilities: list[str]
    domains: list[str]
    regions: list[str]
    supports_realtime: bool
    quality_score: float
    health: ModelHealth


class EmbeddingModelPricing(BaseModel):
    """List price of an embedding model in USD per 1M input tokens (there is no output price)."""

    input_per_1m_tokens: float


class NexusEmbeddingModelInfo(BaseModel):
    """Nexus metadata for one embedding model."""

    type: Literal["embedding"] = "embedding"
    provider: str
    max_input_tokens: int
    max_request_tokens: int | None
    max_inputs: int
    default_dimensions: int
    min_dimensions: int | None
    pricing: EmbeddingModelPricing
    capabilities: list[str] = Field(default_factory=lambda: ["embeddings"])
    health: ModelHealth


class EmbeddingModelObject(BaseModel):
    """OpenAI ``model`` object of an embedding model."""

    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str
    nexus: NexusEmbeddingModelInfo


class ModelObject(BaseModel):
    """OpenAI ``model`` object with a namespaced ``nexus`` metadata block."""

    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str
    nexus: NexusModelInfo


class ModelList(BaseModel):
    """OpenAI ``list`` response for ``GET /v1/models``."""

    object: Literal["list"] = "list"
    data: list[ModelObject | EmbeddingModelObject]


class AnthropicMetadata(BaseModel):
    """Anthropic ``metadata``; ``user_id`` is the end user nexus budgets for."""

    model_config = ConfigDict(extra="forbid")

    user_id: str | None = Field(default=None, max_length=512)


class AnthropicInputMessage(BaseModel):
    """One Anthropic ``messages`` entry; ``content`` is checked by the translation layer.

    ``role: "system"`` is a mid-conversation system message (Claude Code sends
    them for Claude Opus 5.5 and model ids it does not recognize).
    """

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant", "system"]
    content: Any


class MessageCountTokensRequest(UnicodeRequest):
    """Anthropic ``POST /v1/messages/count_tokens`` request (supported subset).

    Unknown fields are rejected, as the Anthropic API does ("Extra inputs are
    not permitted"). ``tools`` and ``tool_choice`` are checked and translated by
    :mod:`api.anthropic_tools` (client tools only). Known features nexus cannot
    honor (server tools, thinking, structured outputs) are declared only so the
    endpoint can reject them with a precise message instead of silently
    dropping them.
    """

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    messages: list[AnthropicInputMessage]
    system: Any = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: dict[str, Any] | None = None
    thinking: dict[str, Any] | None = None
    output_config: dict[str, Any] | None = None
    cache_control: dict[str, Any] | None = None
    speed: Literal["standard", "fast"] | None = None


class MessageCreateRequest(MessageCountTokensRequest):
    """Anthropic ``POST /v1/messages`` request (documented text and client-tool subset)."""

    max_tokens: StrictInt = Field(ge=1)
    stream: StrictBool = False
    stop_sequences: list[str] | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: StrictInt | None = Field(default=None, ge=0)
    metadata: AnthropicMetadata | None = None
    service_tier: Literal["auto", "standard_only"] | None = None
    inference_geo: str | None = None
    container: Any = None
    diagnostics: dict[str, Any] | None = None


class AnthropicTextBlock(BaseModel):
    """``text`` content block of an Anthropic ``message``."""

    type: Literal["text"] = "text"
    text: str


class AnthropicToolUseBlock(BaseModel):
    """``tool_use`` content block: a client tool the model asks the caller to run."""

    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


class AnthropicUsage(BaseModel):
    """Anthropic token usage (provider-reported counts).

    As in Anthropic's own API, ``input_tokens`` leaves out the prompt tokens the
    provider read from or wrote to its prompt cache; the three add up to the prompt.
    """

    input_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int

    @classmethod
    def from_router_response(cls, router_response: RouterResponse) -> Self:
        """Build the usage block from a router response."""
        cache = router_response.prompt_cache
        return cls(
            input_tokens=router_response.input_tokens - cache.cached_tokens - cache.write_tokens,
            cache_creation_input_tokens=cache.write_tokens,
            cache_read_input_tokens=cache.cached_tokens,
            output_tokens=router_response.output_tokens,
        )


AnthropicStopReason = Literal["end_turn", "max_tokens", "stop_sequence", "tool_use"]


class AnthropicMessage(BaseModel):
    """Anthropic ``message`` object plus a namespaced ``nexus`` routing block."""

    id: str
    type: Literal["message"] = "message"
    role: Literal["assistant"] = "assistant"
    model: str
    content: list[AnthropicTextBlock | AnthropicToolUseBlock] = Field(default_factory=list)
    stop_reason: AnthropicStopReason | None = None
    stop_sequence: str | None = None
    usage: AnthropicUsage
    nexus: NexusRoutingMetadata | None = None


class AnthropicTokenCount(BaseModel):
    """Anthropic ``POST /v1/messages/count_tokens`` response."""

    input_tokens: int
