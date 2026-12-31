"""Prompt Registry REST API models, validation, and service layer (``/v1/prompts``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from api.errors import GatewayError
from api.unicode_text import UnicodeRequest
from router.prompt_registry import (
    LABEL_PATTERN,
    MAX_PROMPT_TAGS,
    MAX_TEMPLATE_MESSAGES,
    PROMPT_ID_PATTERN,
    TAG_PATTERN,
    InvalidPromptError,
    PromptAlreadyExistsError,
    PromptNotFoundError,
    PromptRegistry,
    PromptSummary,
    PromptTemplateMessage,
    PromptVariableError,
    PromptVersion,
    RenderedPrompt,
    TemplateRole,
)
from router.schemas import (
    ChatMessage,
    IncomingMessages,
    ModelCandidate,
    RoutingStrategyName,
)

PROMPTS_PATH = "/v1/prompts"
PROMPT_PATH = "/v1/prompts/{prompt_id}"
PROMPT_VERSIONS_PATH = "/v1/prompts/{prompt_id}/versions"
PROMPT_VERSION_PATH = "/v1/prompts/{prompt_id}/versions/{version}"
PROMPT_LABEL_PATH = "/v1/prompts/{prompt_id}/labels/{label}"
PROMPT_RENDER_PATH = "/v1/prompts/{prompt_id}/render"
MAX_PROMPTS_PAGE_SIZE = 100


def is_prompts_path(path: str) -> bool:
    """Return whether ``path`` belongs to the prompt registry API."""
    return path == PROMPTS_PATH or path.startswith(PROMPTS_PATH + "/")


class TemplateMessageInput(BaseModel):
    """One template message in a create/publish prompt request."""

    model_config = ConfigDict(extra="forbid")

    role: TemplateRole
    content: str = Field(min_length=1)


class _PromptVersionFields(UnicodeRequest):
    """Fields shared between initial prompt creation and new version publication."""

    model_config = ConfigDict(extra="forbid")

    messages: list[TemplateMessageInput] = Field(min_length=1, max_length=MAX_TEMPLATE_MESSAGES)
    defaults: dict[str, str] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=128)
    strategy: RoutingStrategyName | None = None
    max_tokens: StrictInt | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    labels: list[str] | None = None
    changelog: str | None = Field(default=None, max_length=500)
    created_by: str | None = Field(default=None, max_length=128)


class PromptCreateRequest(_PromptVersionFields):
    """``POST /v1/prompts`` body: registers a prompt and its immutable ``v1``."""

    id: str = Field(pattern=PROMPT_ID_PATTERN)
    description: str | None = Field(default=None, max_length=500)
    tags: list[str] | None = Field(default=None, max_length=MAX_PROMPT_TAGS)


class PromptVersionCreateRequest(_PromptVersionFields):
    """``POST /v1/prompts/{prompt_id}/versions`` body: publishes ``v(N+1)``."""


class PromptLabelSetRequest(UnicodeRequest):
    """``PUT /v1/prompts/{prompt_id}/labels/{label}`` body."""

    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(ge=1)


class PromptRenderRequest(UnicodeRequest):
    """``POST /v1/prompts/{prompt_id}/render`` body (dry-run preview)."""

    model_config = ConfigDict(extra="forbid")

    variables: dict[str, str] | None = None
    version: StrictInt | None = Field(default=None, ge=1)
    label: str | None = Field(default=None, pattern=LABEL_PATTERN)
    extra_messages: IncomingMessages | None = None


class PromptVersionObject(BaseModel):
    """Serialized immutable prompt version."""

    object: Literal["prompt.version"] = "prompt.version"
    prompt_id: str
    version: int
    messages: list[TemplateMessageInput]
    variables: list[str]
    defaults: dict[str, str]
    model: str | None
    strategy: str | None
    max_tokens: int | None
    temperature: float | None
    digest: str
    changelog: str | None
    created_by: str | None
    created_at: int


class PromptObject(BaseModel):
    """Serialized prompt metadata and active environment labels."""

    object: Literal["prompt"] = "prompt"
    id: str
    description: str | None
    tags: list[str]
    latest_version: int
    labels: dict[str, int]
    created_at: int
    updated_at: int


class PromptDetailObject(PromptObject):
    """Prompt metadata together with its published versions (newest first)."""

    versions: list[PromptVersionObject]


class PromptPublishResponse(BaseModel):
    """Response returned when creating a prompt or publishing a new version."""

    prompt: PromptObject
    version: PromptVersionObject


class PromptListResponse(BaseModel):
    """Paginated list of registered prompts."""

    object: Literal["list"] = "list"
    data: list[PromptObject]
    total: int
    limit: int
    offset: int
    has_more: bool


class PromptRenderResponse(BaseModel):
    """Dry-run rendered messages and resolved defaults."""

    object: Literal["prompt.render"] = "prompt.render"
    prompt_id: str
    version: int
    label: str | None
    digest: str
    messages: list[ChatMessage]
    model: str | None
    strategy: str | None
    max_tokens: int | None
    temperature: float | None


class PromptDeletedResponse(BaseModel):
    """Response returned by ``DELETE /v1/prompts/{prompt_id}``."""

    object: Literal["prompt.deleted"] = "prompt.deleted"
    id: str
    deleted: bool = True


def _to_prompt_object(summary: PromptSummary) -> PromptObject:
    return PromptObject(
        id=summary.id,
        description=summary.description,
        tags=list(summary.tags),
        latest_version=summary.latest_version,
        labels=dict(summary.labels),
        created_at=summary.created_at,
        updated_at=summary.updated_at,
    )


def _to_version_object(version: PromptVersion) -> PromptVersionObject:
    return PromptVersionObject(
        prompt_id=version.prompt_id,
        version=version.version,
        messages=[
            TemplateMessageInput(role=msg.role, content=msg.content) for msg in version.messages
        ],
        variables=list(version.variables),
        defaults=dict(version.defaults),
        model=version.model,
        strategy=version.strategy.value if version.strategy is not None else None,
        max_tokens=version.max_tokens,
        temperature=version.temperature,
        digest=version.digest,
        changelog=version.changelog,
        created_by=version.created_by,
        created_at=version.created_at,
    )


def _to_render_response(rendered: RenderedPrompt) -> PromptRenderResponse:
    return PromptRenderResponse(
        prompt_id=rendered.prompt_id,
        version=rendered.version,
        label=rendered.label,
        digest=rendered.digest,
        messages=list(rendered.messages),
        model=rendered.model,
        strategy=rendered.strategy.value if rendered.strategy is not None else None,
        max_tokens=rendered.max_tokens,
        temperature=rendered.temperature,
    )


def map_registry_error(error: Exception) -> GatewayError:
    """Translate a :mod:`router.prompt_registry` error into an OpenAI-style GatewayError."""
    if isinstance(error, PromptAlreadyExistsError):
        return GatewayError(409, str(error), code="prompt_already_exists", param="id")
    if isinstance(error, PromptNotFoundError):
        return GatewayError(404, str(error), code="prompt_not_found", param="prompt_id")
    if isinstance(error, PromptVariableError):
        return GatewayError(400, str(error), code="prompt_variable_error", param="prompt_variables")
    if isinstance(error, InvalidPromptError):
        return GatewayError(400, str(error), code="invalid_value", param=error.param)
    raise error


def validation_error(errors: Sequence[Any]) -> GatewayError:
    """Convert FastAPI request-validation errors on ``/v1/prompts*`` into an OpenAI 400."""
    if not errors:
        return GatewayError(400, "Invalid prompt registry request", code="invalid_value")
    first = errors[0]
    loc = [str(part) for part in first.get("loc", ()) if part != "body"]
    param = ".".join(loc) or None
    msg = str(first.get("msg", "Invalid value"))
    prefix = f"{param}: " if param else ""
    return GatewayError(400, f"{prefix}{msg}", code="invalid_value", param=param)


class PromptAdmin:
    """Service orchestrating prompt CRUD, label management, and dry-run rendering."""

    def __init__(
        self,
        registry: PromptRegistry,
        catalog: Mapping[str, ModelCandidate],
    ) -> None:
        self._registry = registry
        self._catalog = catalog

    def _validate_model(self, model: str | None) -> None:
        if model is not None and model not in self._catalog:
            available = ", ".join(sorted(self._catalog))
            raise GatewayError(
                400,
                f"Unknown model '{model}'; choose a catalog model ({available}) or omit model.",
                code="invalid_value",
                param="model",
            )

    def create(self, payload: PromptCreateRequest) -> PromptPublishResponse:
        """Create a prompt with ``v1``."""
        self._validate_model(payload.model)
        template_messages = [
            PromptTemplateMessage(role=m.role, content=m.content) for m in payload.messages
        ]
        try:
            summary, version = self._registry.create_prompt(
                payload.id,
                template_messages,
                description=payload.description,
                tags=payload.tags,
                defaults=payload.defaults,
                model=payload.model,
                strategy=payload.strategy,
                max_tokens=payload.max_tokens,
                temperature=payload.temperature,
                labels=payload.labels,
                changelog=payload.changelog,
                created_by=payload.created_by,
            )
        except Exception as error:
            raise map_registry_error(error) from error
        return PromptPublishResponse(
            prompt=_to_prompt_object(summary), version=_to_version_object(version)
        )

    def publish_version(
        self, prompt_id: str, payload: PromptVersionCreateRequest
    ) -> PromptPublishResponse:
        """Publish a new immutable version of an existing prompt."""
        self._validate_model(payload.model)
        template_messages = [
            PromptTemplateMessage(role=m.role, content=m.content) for m in payload.messages
        ]
        try:
            summary, version = self._registry.publish_version(
                prompt_id,
                template_messages,
                defaults=payload.defaults,
                model=payload.model,
                strategy=payload.strategy,
                max_tokens=payload.max_tokens,
                temperature=payload.temperature,
                labels=payload.labels,
                changelog=payload.changelog,
                created_by=payload.created_by,
            )
        except Exception as error:
            raise map_registry_error(error) from error
        return PromptPublishResponse(
            prompt=_to_prompt_object(summary), version=_to_version_object(version)
        )

    def list_prompts(
        self, *, tag: str | None = None, limit: int = 50, offset: int = 0
    ) -> PromptListResponse:
        """Return a paginated list of prompts."""
        if tag is not None:
            import re

            if not re.match(TAG_PATTERN, tag):
                raise GatewayError(
                    400,
                    f"invalid tag '{tag}': must match {TAG_PATTERN}",
                    code="invalid_value",
                    param="tag",
                )
        summaries, total = self._registry.list_prompts(tag=tag, limit=limit, offset=offset)
        return PromptListResponse(
            data=[_to_prompt_object(item) for item in summaries],
            total=total,
            limit=limit,
            offset=offset,
            has_more=(offset + len(summaries)) < total,
        )

    def get(self, prompt_id: str) -> PromptDetailObject:
        """Return a prompt's metadata, labels, and all versions."""
        try:
            summary, versions = self._registry.get_prompt(prompt_id)
        except Exception as error:
            raise map_registry_error(error) from error
        base = _to_prompt_object(summary)
        return PromptDetailObject(
            **base.model_dump(),
            versions=[_to_version_object(v) for v in versions],
        )

    def get_version(self, prompt_id: str, version: int) -> PromptVersionObject:
        """Return one exact version of a prompt."""
        try:
            found = self._registry.get_version(prompt_id, version)
        except Exception as error:
            raise map_registry_error(error) from error
        return _to_version_object(found)

    def set_label(self, prompt_id: str, label: str, version: int) -> PromptObject:
        """Pin or roll back a label to an existing immutable version."""
        try:
            summary = self._registry.set_label(prompt_id, label, version)
        except Exception as error:
            raise map_registry_error(error) from error
        return _to_prompt_object(summary)

    def delete_label(self, prompt_id: str, label: str) -> PromptObject:
        """Remove an environment label from a prompt."""
        try:
            summary = self._registry.delete_label(prompt_id, label)
        except Exception as error:
            raise map_registry_error(error) from error
        return _to_prompt_object(summary)

    def delete(self, prompt_id: str) -> PromptDeletedResponse:
        """Delete a prompt and all its versions/labels."""
        try:
            self._registry.delete_prompt(prompt_id)
        except Exception as error:
            raise map_registry_error(error) from error
        return PromptDeletedResponse(id=prompt_id)

    def render(self, prompt_id: str, payload: PromptRenderRequest) -> PromptRenderResponse:
        """Dry-run render a prompt version without dispatching to any provider.

        The preview is text, so images in ``extra_messages`` are refused, not left out.
        """
        if any(message.images for message in payload.extra_messages or ()):
            raise GatewayError(
                400,
                "Invalid value for 'extra_messages': the preview shows text only; send images "
                "with prompt_id to /v1/chat/completions.",
                code="unsupported_value",
                param="extra_messages",
            )
        try:
            rendered = self._registry.render(
                prompt_id,
                payload.variables,
                version=payload.version,
                label=payload.label,
                extra_messages=payload.extra_messages or (),
            )
        except Exception as error:
            raise map_registry_error(error) from error
        return _to_render_response(rendered)
