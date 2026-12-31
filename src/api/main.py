"""FastAPI application for Nexus LLM Router."""

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from time import time
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from adapters.registry import AdapterRegistry, build_adapter_registry
from api import anthropic_messages, anthropic_tools
from api import embeddings as embeddings_api
from api import feedback as feedback_api
from api import keys as keys_api
from api import prompts as prompts_api
from api.alerts import ALERTS_TEST_PATH, KEY_ALERTS_PATH, AlertAdmin, AlertEventType
from api.anthropic_messages import COUNT_TOKENS_PATH, MESSAGES_PATH
from api.embeddings import EMBEDDINGS_PATH
from api.errors import (
    BILLED_ERRORS,
    IMAGE_INPUT_UNSUPPORTED,
    RESPONSE_FORMAT_UNSUPPORTED,
    ROUTING_ERRORS,
    GatewayError,
    anthropic_error_body,
    conversation_error,
    routing_error,
)
from api.feedback import FEEDBACK_PATH, FEEDBACK_SUMMARY_PATH
from api.guardrails import RequestGuard, input_segments
from api.image_input import content_part_error, image_limit_error, without_media
from api.keys import (
    KEY_INFO_PATH,
    KEY_PATH,
    KEY_REVOKE_PATH,
    KEY_ROTATE_PATH,
    KEYS_PATH,
    KeyAdmin,
    KeyCreateRequest,
    KeyGate,
    KeyUpdateRequest,
)
from api.models import embedding_model_object, model_object
from api.prompts import (
    MAX_PROMPTS_PAGE_SIZE,
    PROMPT_LABEL_PATH,
    PROMPT_PATH,
    PROMPT_RENDER_PATH,
    PROMPT_VERSION_PATH,
    PROMPT_VERSIONS_PATH,
    PROMPTS_PATH,
    PromptAdmin,
    PromptCreateRequest,
    PromptLabelSetRequest,
    PromptRenderRequest,
    PromptVersionCreateRequest,
)
from api.response_format import json_mode_error, response_format_validation_error
from api.responses import (
    RESPONSES_PATH,
    complete_response,
    draft_response,
    new_response_id,
    reject_unsupported,
    stream_response_events,
    to_router_messages,
    validation_error,
)
from api.schemas import (
    DEFAULT_MAX_TOKENS,
    AnthropicTokenCount,
    ChatCompletionRequest,
    ChatCompletionResponse,
    EmbeddingCreateRequest,
    EmbeddingModelObject,
    FeedbackCreateRequest,
    MessageCountTokensRequest,
    MessageCreateRequest,
    ModelHealth,
    ModelList,
    ModelObject,
    ResponseCreateRequest,
    ResponseObject,
    SpendRecordRequest,
    SpendSummaryResponse,
)
from api.tool_calling import (
    TOOL_CALLING_UNSUPPORTED,
    ToolCallingRequestError,
    tool_call_stream_frames,
    tool_request_error,
    tool_validation_error,
)
from api.unicode_text import unicode_error
from cache.response_cache import ResponseCache
from observability.logging import configure_logging, get_logger
from observability.metrics import (
    BoundedLabelValues,
    metrics_response,
    response_cache_hits_total,
    response_cache_misses_total,
    router_feedback_total,
)
from observability.tracing import configure_tracing
from router.analyzer import estimate_prompt_tokens
from router.audit import AuditLog
from router.config import RouterSettings, load_settings
from router.embeddings import (
    EmbeddingModel,
    EmbeddingRequest,
    EmbeddingResult,
    embedding_circuit,
)
from router.engine import NexusRouter, RoutingFailedError
from router.feedback import METRIC_PATTERN, FeedbackKindConflictError, FeedbackScope, FeedbackStore
from router.prompt_registry import PromptRegistry, RenderedPrompt
from router.response_format import ResponseFormat
from router.schemas import (
    ChatMessage,
    KeyLimits,
    RouterRequest,
    RouterResponse,
    RoutingStrategyName,
    ToolConfig,
)
from safety.alert_webhooks import WebhookConfig, parse_webhook_secret
from safety.budget import BudgetExceededError
from safety.budget_alerts import BudgetAlertService, BudgetAlertStore, WebhookDispatcher
from safety.gateway_guards import GatewayGuardService
from safety.guardrails import GuardrailConfigError, Guardrails, TextSegment, load_guardrails
from safety.idempotency import (
    IdempotencyKeyInUseError,
    IdempotencyRecord,
    IdempotencyReservation,
    IdempotencyStore,
)
from safety.key_fingerprint import (
    ConflictingCredentialsError,
    fingerprint_api_key,
    fingerprint_request_credentials,
)
from safety.rate_limiter import RateLimitExceededError
from safety.spend_ledger import SpendLedger
from safety.tenant_rate_limiter import TenantRateLimiter, TenantRateLimitExceededError
from safety.virtual_keys import KeyRateLimiter, VirtualKeyStore


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Validate settings at startup so a misconfigured gateway fails before serving.

    With budget alerts on, the alert evaluator and the webhook dispatcher start
    here (delivering what an earlier process left in the outbox) and stop at
    shutdown; undelivered alerts stay queued for the next start.
    """
    settings = get_settings()
    if settings.model_groups:
        get_router()  # Validate every group member against the active catalog before serving.
    if settings.auth_mode == "virtual_keys":
        get_virtual_key_store()
        if settings.key_hash_pepper is None:
            _logger.warning(
                "virtual_keys_unpeppered",
                hint="set NEXUS_KEY_HASH_PEPPER so a copy of the key store cannot verify keys",
            )
    alerts = get_budget_alerts()
    if alerts is not None:
        if settings.auth_mode != "virtual_keys":
            _logger.warning(
                "budget_alerts_without_virtual_keys",
                hint="budget alerts watch virtual keys: set NEXUS_AUTH_MODE=virtual_keys",
            )
        alerts.start()
    elif settings.budget_alert_webhook_urls:
        _logger.warning(
            "budget_alert_webhooks_unused",
            hint="set NEXUS_BUDGET_ALERTS_ENABLED=true to send budget alerts",
        )
    try:
        yield
    finally:
        if alerts is not None:
            alerts.close()


class _GuardrailsStartupCheck:
    """Load the guardrails file at startup and report a bad one in a single line.

    An error raised in the lifespan function itself would be logged as a traceback.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            try:
                get_guardrails()
            except GuardrailConfigError as error:
                await receive()
                await send({"type": "lifespan.startup.failed", "message": str(error)})
                raise
        await self._app(scope, receive, send)


configure_logging()
app = FastAPI(title="Nexus LLM Router", version="0.1.0", lifespan=_lifespan)
app.add_middleware(_GuardrailsStartupCheck)
configure_tracing(app, "nexus-llm-router")
_logger = get_logger(__name__)
# Feedback metric names are client-chosen; cap the Prometheus label values.
_FEEDBACK_METRIC_LABELS = BoundedLabelValues(limit=32)


@lru_cache(maxsize=1)
def get_settings() -> RouterSettings:
    """Return cached runtime settings.

    Returns:
        Router settings.
    """
    return load_settings()


@lru_cache(maxsize=1)
def get_adapter_registry() -> AdapterRegistry:
    """Return cached provider adapter registry.

    Returns:
        Adapter registry.
    """
    return build_adapter_registry(get_settings().provider_settings)


@lru_cache(maxsize=1)
def get_router() -> NexusRouter:
    """Return cached router engine.

    Returns:
        Nexus router.
    """
    return NexusRouter(
        get_settings(), get_adapter_registry(), key_spend_listener=get_budget_alerts()
    )


@lru_cache(maxsize=1)
def get_guardrails() -> Guardrails | None:
    """Return the operator's guardrail rules, or ``None`` while no rules file is set.

    Returns:
        The rules of ``NEXUS_GUARDRAILS_FILE``, read once per process.
    """
    path = get_settings().guardrails_file
    return None if path is None else load_guardrails(path)


@lru_cache(maxsize=1)
def get_spend_ledger() -> SpendLedger:
    """Return the durable spend ledger.

    Returns:
        Spend ledger instance.
    """
    return SpendLedger(get_settings().spend_ledger_path)


@lru_cache(maxsize=1)
def get_prompt_registry() -> PromptRegistry:
    """Return the durable versioned prompt template registry.

    Returns:
        Prompt registry instance at ``NEXUS_PROMPTS_PATH``.
    """
    return PromptRegistry(get_settings().prompts_path)


def get_prompt_admin() -> PromptAdmin:
    """Return the prompt admin service behind ``/v1/prompts``."""
    return PromptAdmin(
        registry=get_prompt_registry(),
        catalog=get_router().model_catalog,
    )


def get_feedback_store() -> FeedbackStore:
    """Return the request-feedback store the router indexes completed requests in.

    Returns:
        The router's feedback store.
    """
    return get_router().feedback_store


@lru_cache(maxsize=1)
def get_response_cache() -> ResponseCache:
    """Return the process-local exact-match response cache.

    Returns:
        Response cache instance.
    """
    settings = get_settings()
    return ResponseCache(
        ttl_seconds=settings.response_cache_ttl_seconds,
        enabled=settings.response_cache_enabled,
    )


@lru_cache(maxsize=1)
def get_idempotency_store() -> IdempotencyStore:
    """Return the durable idempotency key store.

    Returns:
        Idempotency store instance.
    """
    settings = get_settings()
    return IdempotencyStore(
        settings.idempotency_path,
        ttl_seconds=settings.idempotency_ttl_seconds,
    )


@lru_cache(maxsize=1)
def get_tenant_rate_limiter() -> TenantRateLimiter:
    """Return the hard per-tenant rate limiter.

    Returns:
        Tenant rate limiter instance.
    """
    settings = get_settings()
    return TenantRateLimiter(
        capacity=settings.tenant_rate_limit_capacity,
        refill_per_second=settings.tenant_rate_limit_refill_per_second,
    )


@lru_cache(maxsize=1)
def get_virtual_key_store() -> VirtualKeyStore:
    """Return the durable virtual-key store.

    Returns:
        Virtual key store at ``NEXUS_VIRTUAL_KEYS_PATH``.
    """
    settings = get_settings()
    pepper = settings.key_hash_pepper
    return VirtualKeyStore(
        settings.virtual_keys_path,
        pepper=None if pepper is None else pepper.get_secret_value(),
    )


def budget_alert_webhook_config(settings: RouterSettings) -> WebhookConfig:
    """Return the webhook delivery configuration of the settings.

    Args:
        settings: Router settings (validated, so URLs and the secret are well formed).

    Returns:
        Webhook destinations, signing key, timeout, and retry policy.
    """
    secret = settings.budget_alert_webhook_secret
    return WebhookConfig(
        urls=tuple(settings.budget_alert_webhook_urls),
        secret=None if secret is None else parse_webhook_secret(secret.get_secret_value()),
        timeout_seconds=settings.budget_alert_timeout_seconds,
        max_attempts=settings.budget_alert_max_attempts,
        retry_base_seconds=settings.budget_alert_retry_base_seconds,
        retry_max_seconds=settings.budget_alert_retry_max_seconds,
        allow_insecure_http=settings.budget_alert_allow_insecure_http,
        allow_private_targets=settings.budget_alert_allow_private_targets,
    )


@lru_cache(maxsize=1)
def get_budget_alert_store() -> BudgetAlertStore:
    """Return the budget alert store, kept in the virtual-key database.

    Returns:
        Alert store at ``NEXUS_VIRTUAL_KEYS_PATH``.
    """
    return BudgetAlertStore(get_settings().virtual_keys_path)


@lru_cache(maxsize=1)
def get_budget_alerts() -> BudgetAlertService | None:
    """Return the budget alert service, or ``None`` while budget alerts are off.

    Returns:
        The service (with its background webhook dispatcher) when
        ``NEXUS_BUDGET_ALERTS_ENABLED`` is true.
    """
    settings = get_settings()
    if not settings.budget_alerts_enabled:
        return None
    config = budget_alert_webhook_config(settings)
    store = get_budget_alert_store()
    return BudgetAlertService(
        store=store,
        keys=get_virtual_key_store(),
        ledger=get_spend_ledger(),
        config=config,
        default_thresholds=settings.budget_alert_default_thresholds,
        dispatcher=WebhookDispatcher(store, config),
        audit=AuditLog(settings.audit_log_path).append_event,
    )


def get_alert_admin() -> AlertAdmin:
    """Return the budget alert admin service behind the alert endpoints.

    Returns:
        Alert admin service.
    """
    return AlertAdmin(
        keys=get_virtual_key_store(),
        store=get_budget_alert_store(),
        service=get_budget_alerts(),
    )


@lru_cache(maxsize=1)
def get_key_rate_limiter() -> KeyRateLimiter:
    """Return the per-virtual-key RPM limiter.

    Returns:
        Key rate limiter instance.
    """
    return KeyRateLimiter()


def get_key_gate(catalog: Collection[str] | None = None) -> KeyGate:
    """Return the gate that authenticates credentials against the virtual-key store.

    The gate reads the router's own spend ledger, which also holds the virtual-key
    spend whose write failed until it is settled.

    Args:
        catalog: Model ids to check a key's allowlist against; defaults to the
            chat catalog. ``/v1/embeddings`` passes its own models.

    Returns:
        Key gate over the current settings, store, ledger, and catalog.
    """
    router = get_router()
    return KeyGate(
        settings=get_settings(),
        store=get_virtual_key_store(),
        ledger=router.spend_ledger,
        catalog=router.model_catalog if catalog is None else catalog,
        rate_limiter=get_key_rate_limiter(),
        alerts=get_budget_alerts(),
    )


def _served_models(router: NexusRouter) -> list[str]:
    """Return the id of every chat and embedding model a virtual key can be limited to."""
    return [*router.model_catalog, *router.embedding_catalog]


def get_key_admin() -> KeyAdmin:
    """Return the key admin service behind ``/v1/keys``.

    Returns:
        Key admin service.
    """
    return KeyAdmin(
        store=get_virtual_key_store(),
        ledger=get_spend_ledger(),
        catalog=_served_models(get_router()),
        default_alert_thresholds=get_settings().budget_alert_default_thresholds,
    )


def _virtual_keys_enforced() -> bool:
    """Return whether model endpoints admit only the master key and issued keys."""
    return get_settings().auth_mode == "virtual_keys"


@lru_cache(maxsize=1)
def get_gateway_guards() -> GatewayGuardService:
    """Return the composed gateway guard service.

    Returns:
        Gateway guard service wiring idempotency + tenant rate limits.
    """
    return GatewayGuardService(
        idempotency_store=get_idempotency_store(),
        tenant_rate_limiter=get_tenant_rate_limiter(),
        idempotency_lease_seconds=get_settings().idempotency_lease_seconds,
    )


@app.get("/health")
async def health() -> dict[str, object]:
    """Return application and provider health.

    Returns:
        Health payload.
    """
    provider_health: dict[str, bool] = {}
    for provider, adapter in get_adapter_registry().items():
        provider_health[provider] = await adapter.health_check()
    return {"status": "ok", "providers": provider_health}


@app.get("/metrics")
def metrics() -> object:
    """Return Prometheus metrics.

    Returns:
        Prometheus exposition response.
    """
    return metrics_response()


@dataclass(frozen=True, slots=True)
class _Caller:
    """Identity resolved for one gateway request."""

    api_key_id: str
    end_user: str | None
    tenant_id: str | None
    key_limits: KeyLimits | None = None
    group_scope: tuple[str, ...] = ()
    strategy: RoutingStrategyName | None = None

    @property
    def principal(self) -> str:
        """Budget and spend subject (end user or key fingerprint)."""
        return self.end_user or self.api_key_id

    @property
    def cache_namespace(self) -> str:
        """Response-cache namespace: API key fingerprint, ``X-Tenant-Id``, and principal.

        A cache hit replays the original ``request_id`` and routing decision, so
        it must stay with the caller allowed to rate that request (and, for
        ``feedback-aware``, the caller whose feedback chose the model). A virtual
        key's model allowlist is part of it, so narrowing the allowlist never
        replays an answer from a model the key may no longer use. JSON keeps the
        fields apart whatever the client-chosen tenant and end-user ids contain.
        """
        limits = self.key_limits
        allowed = None if limits is None or limits.allowed_models is None else limits.allowed_models
        return json.dumps(
            [
                self.api_key_id,
                self.tenant_id or "",
                self.principal,
                None if allowed is None else sorted(allowed),
                *self.group_scope,
            ]
        )

    @property
    def idempotency_tenant(self) -> str:
        """Scope for ``Idempotency-Key`` replays: key fingerprint, ``X-Tenant-Id``, end user.

        A replay returns the stored response verbatim, so it must only reach the
        caller that made the original request. ``X-Tenant-Id`` and end-user ids are
        client-chosen and can repeat across API keys, so they narrow the key's scope
        but never replace it. JSON keeps every caller's scope distinct, whatever the
        tenant and end-user ids contain. A group replay also requires the same
        name and ordered list of models still eligible for this caller.
        """
        return json.dumps(
            [self.api_key_id, self.tenant_id or "", self.end_user or "", *self.group_scope]
        )


def _parse_strategy(header: str | None) -> RoutingStrategyName | None:
    """Parse the optional ``X-Router-Strategy`` header."""
    if not header:
        return None
    try:
        return RoutingStrategyName(header)
    except ValueError as exception:
        raise GatewayError(
            status.HTTP_400_BAD_REQUEST,
            f"unsupported routing strategy: {header}",
            code="invalid_value",
            param="X-Router-Strategy",
        ) from exception


def _admit_caller(
    request: Request,
    tenant_id: str | None,
    end_user: str | None,
    *,
    x_api_key: bool = False,
    model: str | None = None,
    strategy: RoutingStrategyName | None = None,
    metered: bool = False,
    embeddings: bool = False,
) -> _Caller:
    """Identify the API key and enforce the optional hard tenant rate limit.

    In ``open`` mode the key is only fingerprinted. In ``virtual_keys`` mode it
    must be the master key or an active virtual key (sent as ``Authorization``
    or ``x-api-key``), whose id identifies the caller and whose limits travel
    with the request (see ``KeyGate.admit``).

    Args:
        request: FastAPI request object.
        tenant_id: ``X-Tenant-Id`` header value.
        end_user: End-user id from the body, if any.
        x_api_key: Whether ``open`` mode also fingerprints ``x-api-key``
            (``/v1/messages*``, ``/v1/feedback*``).
        model: Model the request names (checked against the key's allowlist).
        strategy: Explicit strategy, if any, to check against a named group.
        metered: Whether the request may spend (budget and RPM limits apply).
        embeddings: Whether ``model`` is an embedding model; every other caller
            is a chat endpoint, which refuses to be sent one.

    Returns:
        The admitted caller.
    """
    embedding_catalog = get_router().embedding_catalog
    if not embeddings:
        _refuse_embedding_model(request, model)
    key_limits: KeyLimits | None = None
    if _virtual_keys_enforced():
        access = get_key_gate(embedding_catalog if embeddings else None).admit(
            request.headers.get("authorization"),
            request.headers.get("x-api-key"),
            model=model,
            strategy=strategy,
            tenant_id=tenant_id,
            metered=metered,
        )
        api_key_id, key_limits = access.api_key_id, access.limits
        group_scope = access.group_scope
        tenant_id = access.tenant(tenant_id)
    else:
        # Never use the raw Authorization header as an identifier: it would leak the
        # secret into error details, the spend ledger, and idempotency/cache tenants.
        api_key_id = (
            _anthropic_api_key_id(request)
            if x_api_key
            else fingerprint_api_key(request.headers.get("authorization"))
        )
        group_scope = keys_api.admit_model_group(get_settings(), model, strategy=strategy)
    caller = _Caller(
        api_key_id=api_key_id,
        end_user=end_user,
        tenant_id=tenant_id,
        key_limits=key_limits,
        group_scope=group_scope,
        strategy=RoutingStrategyName.FAILOVER_PRIORITY if group_scope else strategy,
    )
    # Hard tenant limit only when X-Tenant-Id is present (backward compatible).
    if tenant_id:
        try:
            get_gateway_guards().assert_tenant_allowed(tenant_id)
        except TenantRateLimitExceededError as exception:
            raise GatewayError(
                status.HTTP_429_TOO_MANY_REQUESTS,
                str(exception),
                error_type="rate_limit_error",
                code="rate_limit_exceeded",
            ) from exception
    return caller


def _request_guard(caller: _Caller, endpoint: str) -> RequestGuard:
    """Return the guardrails for one admitted request, with the id it is routed under."""
    return RequestGuard(
        rules=get_guardrails(),
        audit=lambda event: AuditLog(get_settings().audit_log_path).append_event(event),
        endpoint=endpoint,
        request_id=uuid4().hex,
        api_key_id=caller.api_key_id,
        tenant_id=caller.tenant_id,
    )


def _refuse_embedding_model(request: Request, model: str | None) -> None:
    """Raise a 400 when a chat endpoint is asked for an embedding model."""
    if model not in get_router().embedding_catalog:
        return
    _key_access(request)  # An unauthenticated caller only ever sees the 401.
    raise GatewayError(
        status.HTTP_400_BAD_REQUEST,
        f"{model} is an embedding model and cannot answer chat requests; "
        f"use POST {EMBEDDINGS_PATH}.",
        code="model_not_supported",
        param="model",
    )


def _key_access(request: Request, *, model: str | None = None) -> keys_api.KeyAccess | None:
    """Authenticate a request that never spends, in ``virtual_keys`` mode only.

    A tenant-bound key still refuses an ``X-Tenant-Id`` naming another tenant;
    no budget, RPM, or tenant rate limit applies. Returns ``None`` in ``open`` mode.
    """
    if not _virtual_keys_enforced():
        return None
    return get_key_gate(_served_models(get_router())).admit(
        request.headers.get("authorization"),
        request.headers.get("x-api-key"),
        model=model,
        tenant_id=request.headers.get("x-tenant-id"),
    )


def _anthropic_api_key_id(request: Request) -> str:
    """Fingerprint ``x-api-key`` and/or ``Authorization`` for ``/v1/messages*``.

    Both headers carrying the same key is fine; different keys are a 401 so a
    request is never billed to an ambiguous identity.
    """
    try:
        return fingerprint_request_credentials(
            request.headers.get("authorization"), request.headers.get("x-api-key")
        )
    except ConflictingCredentialsError as exception:
        raise GatewayError(
            status.HTTP_401_UNAUTHORIZED, str(exception), error_type="authentication_error"
        ) from exception


_CHAT_COMPLETIONS_PATH = "/v1/chat/completions"


def _idempotency_scope(
    idempotency_key: str, path: str, response_format: ResponseFormat | None = None
) -> str:
    """Return the stored key for an ``Idempotency-Key`` sent to one endpoint.

    The path keeps endpoints apart, so a Responses key never replays a chat body.
    The leading line break separates these keys from every key earlier builds
    stored (the raw header on chat, ``"<key>\\n<path>"`` elsewhere): HTTP header
    values cannot contain line breaks, so neither those keys nor any client-sent
    key can start with one. Records that earlier builds stored under client-chosen
    tenants (``X-Tenant-Id`` or end-user ids, which could spell another caller's
    scope) therefore never replay, even when old and new instances share a store.
    A requested JSON format is part of the scope, so a key first used for a text
    answer (or another schema) never replays it as the JSON one.
    """
    scope = f"\n{path}\n{idempotency_key}"
    if response_format is None:
        return scope
    digest = hashlib.sha256(response_format.canonical_json().encode("utf-8")).hexdigest()
    return f"{scope}\nresponse_format:{digest}"


def _claim_idempotency(
    guards: GatewayGuardService,
    scoped_key: str,
    caller: _Caller,
    *,
    lease_seconds: float | None = None,
) -> IdempotencyRecord | IdempotencyReservation:
    """Return the stored response to replay, or reserve the key for this request."""
    try:
        return guards.reserve_idempotency(
            scoped_key, caller.idempotency_tenant, lease_seconds=lease_seconds
        )
    except IdempotencyKeyInUseError as exception:
        raise GatewayError(409, str(exception), code="idempotency_key_in_use") from exception


async def _complete_cached(
    router_request: RouterRequest,
    *,
    temperature: float,
    tenant: str,
    cacheable: Callable[[RouterResponse], bool] | None = None,
) -> RouterResponse:
    """Serve from the exact-match response cache or route and cache the result.

    ``cacheable`` names the answers an endpoint can render. They alone are
    stored, and a cached answer it rejects (another endpoint may have stored
    it under the same key) is a miss, so a retry routes again instead of
    replaying the refusal.
    """
    cache = get_response_cache()
    cache_key = ResponseCache.make_key(
        model=router_request.requested_model,
        messages=router_request.messages,
        temperature=temperature,
        tenant=tenant,
        max_tokens=router_request.max_tokens,
        strategy=(router_request.strategy or get_settings().default_strategy).value,
        tools=router_request.tool_config.canonical() if router_request.tool_config else None,
        response_format=(
            router_request.response_format.canonical_json()
            if router_request.response_format
            else None
        ),
    )
    cached = cache.get(cache_key)
    if cached is not None and not isinstance(cached, RouterResponse):
        response_cache_hits_total.inc()
        raise GatewayError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid cached router response type",
            error_type="server_error",
        )
    if cached is not None and (cacheable is None or cacheable(cached)):
        response_cache_hits_total.inc()
        return cached
    response_cache_misses_total.inc()
    try:
        router_response = await get_router().complete(router_request)
    except ROUTING_ERRORS as exception:
        raise routing_error(exception) from exception
    if cacheable is None or cacheable(router_response):
        cache.set(cache_key, router_response)
    return router_response


async def _provider_model_health(router: NexusRouter) -> dict[str, ModelHealth]:
    """Return live health for every provider in the router catalog."""
    adapters = dict(get_adapter_registry().items())
    health: dict[str, ModelHealth] = {}
    for provider in {candidate.provider for candidate in router.model_catalog.values()}:
        adapter = adapters.get(provider)
        health[provider] = ModelHealth(
            api_key_configured=adapter is not None and await adapter.health_check(),
            routable=router.provider_routable(provider),
        )
    return health


async def _embedding_models(router: NexusRouter) -> list[EmbeddingModelObject]:
    """Return every embedding model with its provider's live health."""
    adapters = dict(get_adapter_registry().items())
    models = []
    for model in router.embedding_catalog.values():
        adapter = adapters.get(model.provider)
        health = ModelHealth(
            api_key_configured=adapter is not None and await adapter.health_check(),
            routable=router.provider_routable(embedding_circuit(model.provider)),
        )
        models.append(embedding_model_object(model, health))
    return models


@app.get("/v1/models", response_model=ModelList)
async def list_models(
    request: Request,
    output_modalities: Annotated[Literal["text", "embeddings", "all"], Query()] = "text",
) -> ModelList | JSONResponse:
    """List routable catalog models in the OpenAI format, with nexus metadata.

    Clients fill chat model pickers from this list, so embedding models appear
    only when asked for. In ``virtual_keys`` mode the caller needs a valid key,
    and a key with a model allowlist sees only the models it may use.

    Args:
        request: FastAPI request object.
        output_modalities: ``text`` (chat models), ``embeddings``, or ``all``.

    Returns:
        OpenAI ``list`` of ``model`` objects in catalog order, or an OpenAI-style error.
    """
    try:
        access = _key_access(request)
    except GatewayError as error:
        return _openai_error(error)
    allowed = None if access is None else access.allowed_models
    router = get_router()
    models: list[ModelObject | EmbeddingModelObject] = []
    if output_modalities != "embeddings":
        health = await _provider_model_health(router)
        models += [
            model_object(candidate, health[candidate.provider])
            for candidate in router.model_catalog.values()
        ]
    if output_modalities != "text":
        models += await _embedding_models(router)
    return ModelList(data=[model for model in models if allowed is None or model.id in allowed])


@app.get("/v1/models/{model_id}", response_model=None)
async def retrieve_model(
    model_id: str, request: Request
) -> ModelObject | EmbeddingModelObject | JSONResponse:
    """Return one chat or embedding model, or an OpenAI-style 404 for unknown ids.

    In ``virtual_keys`` mode a model outside the calling key's allowlist is a
    404 as well.

    Args:
        model_id: Model identifier such as ``gpt-6.3-astra``.
        request: FastAPI request object.

    Returns:
        The ``model`` object, or a ``model_not_found`` error envelope.
    """
    try:
        access = _key_access(request)
    except GatewayError as denied:
        return _openai_error(denied)
    allowed = None if access is None else access.allowed_models
    router = get_router()
    candidate = router.model_catalog.get(model_id)
    known = candidate is not None or model_id in router.embedding_catalog
    if not known or (allowed is not None and model_id not in allowed):
        message = f"The model '{model_id}' does not exist"
        if known:
            message += " or you do not have access to it"
        return _openai_error(GatewayError(404, message, param="model", code="model_not_found"))
    if candidate is None:
        return next(model for model in await _embedding_models(router) if model.id == model_id)
    health = await _provider_model_health(router)
    return model_object(candidate, health[candidate.provider])


def _resolve_chat_prompt(
    payload: ChatCompletionRequest, request: Request
) -> RenderedPrompt | None:
    """Resolve ``prompt_id`` on ``/v1/chat/completions`` when provided.

    Authenticates first in ``virtual_keys`` mode so unauthenticated callers
    cannot probe prompt existence.
    """
    if payload.prompt_id is None:
        if (
            payload.prompt_version is not None
            or payload.prompt_label is not None
            or payload.prompt_variables is not None
        ):
            raise GatewayError(
                status.HTTP_400_BAD_REQUEST,
                "prompt_version, prompt_label, and prompt_variables require prompt_id.",
                code="invalid_value",
                param="prompt_id",
            )
        return None
    _key_access(request)
    try:
        return get_prompt_registry().render(
            payload.prompt_id,
            payload.prompt_variables,
            version=payload.prompt_version,
            label=payload.prompt_label,
            extra_messages=payload.messages,
        )
    except Exception as error:
        raise prompts_api.map_registry_error(error) from error


def _prompt_headers(rendered: RenderedPrompt | None) -> dict[str, str]:
    """Return response provenance headers when a completion used a registered prompt."""
    if rendered is None:
        return {}
    return {
        "X-Nexus-Prompt-Id": rendered.prompt_id,
        "X-Nexus-Prompt-Version": str(rendered.version),
        "X-Nexus-Prompt-Digest": rendered.digest,
    }


@app.post("/v1/chat/completions", response_model=None)
async def chat_completions(
    payload: ChatCompletionRequest,
    request: Request,
    x_router_strategy: Annotated[str | None, Header(alias="X-Router-Strategy")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> ChatCompletionResponse | StreamingResponse | JSONResponse:
    """Route an OpenAI-compatible chat completion request.

    Args:
        payload: OpenAI-compatible request payload.
        request: FastAPI request object.
        x_router_strategy: Optional routing strategy header.
        idempotency_key: Optional durable idempotency key for safe retries.
        x_tenant_id: Optional tenant id for hard per-tenant rate limiting.

    Returns:
        OpenAI-compatible chat completion response.

    Raises:
        HTTPException: If routing fails or safety controls reject the request.
    """
    try:
        rendered_prompt = _resolve_chat_prompt(payload, request)
    except GatewayError as exception:
        return _openai_error(exception)
    effective_messages = (
        list(rendered_prompt.messages) if rendered_prompt is not None else payload.messages
    )
    effective_model = (
        payload.model
        if payload.model is not None
        else (rendered_prompt.model if rendered_prompt is not None else None)
    )
    effective_max_tokens = (
        payload.max_tokens
        if "max_tokens" in payload.model_fields_set
        else (
            rendered_prompt.max_tokens
            if rendered_prompt is not None and rendered_prompt.max_tokens is not None
            else payload.max_tokens
        )
    )
    effective_temperature = (
        payload.temperature
        if "temperature" in payload.model_fields_set
        else (
            rendered_prompt.temperature
            if rendered_prompt is not None and rendered_prompt.temperature is not None
            else payload.temperature
        )
    )
    if (invalid := conversation_error(effective_messages, "messages")) is not None:
        return JSONResponse(status_code=invalid.status_code, content=invalid.to_openai_body())
    if (invalid := tool_request_error(payload)) is not None:
        return JSONResponse(status_code=invalid.status_code, content=invalid.to_openai_body())
    if (invalid := json_mode_error(payload.response_format, effective_messages)) is not None:
        return _openai_error(invalid)
    invalid = image_limit_error(
        effective_messages, payload.tool_config(), payload.response_format
    )
    if invalid is not None:
        return _openai_error(invalid)
    try:
        strategy = _parse_strategy(x_router_strategy)
        if strategy is None and rendered_prompt is not None:
            strategy = rendered_prompt.strategy
        caller = _admit_caller(
            request,
            x_tenant_id,
            payload.user,
            model=effective_model,
            strategy=strategy,
            metered=True,
        )
    except GatewayError as exception:
        raise HTTPException(exception.status_code, detail=exception.message) from exception
    guard = _request_guard(caller, _CHAT_COMPLETIONS_PATH)
    guard.check_input(
        lambda: input_segments(effective_messages, payload.tool_config(), payload.response_format)
    )
    guards = get_gateway_guards()
    reservation: IdempotencyReservation | None = None
    prompt_headers = _prompt_headers(rendered_prompt)
    if idempotency_key:
        scoped_key = _idempotency_scope(
            idempotency_key, _CHAT_COMPLETIONS_PATH, payload.response_format
        )
        existing: IdempotencyRecord | None
        if payload.stream:
            # Streams are never stored, so they only replay a completed response.
            existing = guards.check_idempotency(scoped_key, caller.idempotency_tenant)
        else:
            try:
                claim = guards.reserve_idempotency(scoped_key, caller.idempotency_tenant)
            except IdempotencyKeyInUseError as exception:
                raise HTTPException(409, detail=str(exception)) from exception
            if isinstance(claim, IdempotencyReservation):
                reservation, existing = claim, None
            else:
                existing = claim
        if existing is not None:
            stored = json.loads(existing.response_json)
            guard.check_output(lambda: stored)
            return JSONResponse(
                content=stored,
                status_code=existing.status_code,
                headers=prompt_headers,
            )
    try:
        router_request = RouterRequest(
            request_id=guard.request_id,
            messages=effective_messages,
            api_key_id=caller.api_key_id,
            key_limits=caller.key_limits,
            tenant_id=caller.tenant_id,
            user_id=caller.principal,
            session_id=payload.user or "default",
            requested_model=effective_model,
            strategy=caller.strategy,
            max_tokens=effective_max_tokens,
            stream=payload.stream,
            tool_config=payload.tool_config(),
            response_format=payload.response_format,
            prompt_id=rendered_prompt.prompt_id if rendered_prompt is not None else None,
            prompt_version=rendered_prompt.version if rendered_prompt is not None else None,
            prompt_digest=rendered_prompt.digest if rendered_prompt is not None else None,
        )
        if payload.stream:
            if (
                router_request.uses_tools
                or router_request.response_format is not None
                or router_request.images
                or guard.blocks_output
            ):
                stream_response = await _stream_buffered_completion(router_request, guard)
            else:
                stream_response = _stream_chat_completion(router_request, guard)
            if prompt_headers:
                stream_response.headers.update(prompt_headers)
            return stream_response

        try:
            router_response = await _complete_cached(
                router_request,
                temperature=effective_temperature,
                tenant=caller.cache_namespace,
            )
        except GatewayError as exception:
            raise _chat_error(exception) from exception
        completion = ChatCompletionResponse.from_router_response(router_response)
        if reservation is not None:
            guards.complete_idempotency(reservation, completion.model_dump_json())
    except BaseException:
        if reservation is not None:
            guards.release_idempotency(reservation)
        raise
    # Checked once it is stored, so a retry of a blocked answer is not paid for again.
    guard.check_output(lambda: completion)
    if prompt_headers:
        return JSONResponse(content=completion.model_dump(mode="json"), headers=prompt_headers)
    return completion


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    request: Request, exception: RequestValidationError
) -> JSONResponse:
    """Return API-style errors for the Responses, Messages, feedback, and key APIs.

    ``/v1/responses``, ``/v1/embeddings``, and ``/v1/keys*`` get an OpenAI-envelope 400,
    ``/v1/messages*`` the Anthropic one, and ``/v1/feedback*`` an
    OpenAI-envelope 422. On ``/v1/chat/completions`` an invalid tool-calling
    field (``tools``, ``tool_choice``, ``parallel_tool_calls``, or a message's
    ``tool_calls`` / ``tool_call_id``), content part, or ``response_format`` gets an
    OpenAI-envelope 400, and so does text that is not valid Unicode on any route
    but ``/v1/messages*``; every other error there, and on every other route, keeps
    FastAPI's 422s.

    Args:
        request: FastAPI request object.
        exception: Request validation failure.

    Returns:
        JSON error response.
    """
    path = request.url.path
    if anthropic_messages.is_messages_path(path):
        error = anthropic_messages.validation_error(exception.errors())
        return JSONResponse(status_code=error.status_code, content=error.to_anthropic_body())
    if feedback_api.is_feedback_path(path):
        error = feedback_api.validation_error(exception.errors())
        return JSONResponse(status_code=error.status_code, content=error.to_openai_body())
    if keys_api.is_keys_path(path):
        if path != KEY_INFO_PATH:
            # A body that is not JSON fails before route dependencies run, so
            # authenticate here too: unauthenticated callers only ever see a 401 / 403.
            try:
                _require_master_key(request)
            except GatewayError as denied:
                return _openai_error(denied)
        return _openai_error(keys_api.validation_error(exception.errors()))
    if prompts_api.is_prompts_path(path):
        try:
            if request.method in {"POST", "PUT", "DELETE"} and not path.endswith("/render"):
                _require_master_key_when_enforced(request)
            else:
                _key_access(request)
        except GatewayError as denied:
            return _openai_error(denied)
        return _openai_error(prompts_api.validation_error(exception.errors()))
    if path == EMBEDDINGS_PATH:
        try:
            _key_access(request)
        except GatewayError as denied:
            return _openai_error(denied)
    if (invalid := unicode_error(exception.errors())) is not None:
        return _openai_error(invalid)
    if path == _CHAT_COMPLETIONS_PATH:
        field_error = (
            content_part_error(exception.errors())
            or tool_validation_error(exception.errors())
            or response_format_validation_error(exception.errors())
        )
        if field_error is not None:
            return _openai_error(field_error)
        exception = RequestValidationError(without_media(exception.errors()), body=exception.body)
    if path not in {RESPONSES_PATH, EMBEDDINGS_PATH}:
        return await request_validation_exception_handler(request, exception)
    error = validation_error(exception.errors())
    return JSONResponse(status_code=error.status_code, content=error.to_openai_body())


@app.exception_handler(GatewayError)
async def gateway_error_handler(request: Request, exception: GatewayError) -> JSONResponse:
    """Render a ``GatewayError`` raised by a route dependency (the key checks).

    Args:
        request: FastAPI request object.
        exception: The error.

    Returns:
        An Anthropic envelope below ``/v1/messages``, an OpenAI envelope elsewhere.
    """
    if anthropic_messages.is_messages_path(request.url.path):
        return JSONResponse(
            status_code=exception.status_code, content=exception.to_anthropic_body()
        )
    return _openai_error(exception)


@app.exception_handler(ToolCallingRequestError)
async def tool_calling_error_handler(
    request: Request, exception: ToolCallingRequestError
) -> JSONResponse:
    """Answer tool-calling request errors with the OpenAI ``{"error": {...}}`` envelope.

    Args:
        request: FastAPI request object.
        exception: Tool-calling failure carrying the gateway error.

    Returns:
        JSON error response.
    """
    error = exception.error
    return JSONResponse(status_code=error.status_code, content=error.to_openai_body())


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exception: StarletteHTTPException) -> Response:
    """Use the Anthropic error envelope below ``/v1/messages``; keep FastAPI's elsewhere.

    Args:
        request: FastAPI request object.
        exception: HTTP error such as an unknown path (404) or method (405).

    Returns:
        Error response.
    """
    if not anthropic_messages.is_messages_path(request.url.path):
        return await http_exception_handler(request, exception)
    return JSONResponse(
        status_code=exception.status_code,
        content=anthropic_error_body(exception.status_code, str(exception.detail)),
        headers=exception.headers,
    )


@app.post(RESPONSES_PATH, response_model=None)
async def create_response(
    payload: ResponseCreateRequest,
    request: Request,
    x_router_strategy: Annotated[str | None, Header(alias="X-Router-Strategy")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> JSONResponse | StreamingResponse:
    """Route an OpenAI Responses API request (documented text-only subset).

    Args:
        payload: Responses API request body.
        request: FastAPI request object.
        x_router_strategy: Optional routing strategy header.
        idempotency_key: Optional idempotency key (non-streaming requests only).
        x_tenant_id: Optional tenant id for hard per-tenant rate limiting.

    Returns:
        A ``response`` object, an SSE event stream, or an OpenAI-style error.
    """
    try:
        return await _create_response(
            payload, request, x_router_strategy, idempotency_key, x_tenant_id
        )
    except GatewayError as exception:
        return JSONResponse(status_code=exception.status_code, content=exception.to_openai_body())


async def _create_response(
    payload: ResponseCreateRequest,
    request: Request,
    x_router_strategy: str | None,
    idempotency_key: str | None,
    x_tenant_id: str | None,
) -> JSONResponse | StreamingResponse:
    """Validate, route, and render one ``POST /v1/responses`` request."""
    reject_unsupported(payload)
    messages = to_router_messages(payload)
    strategy = _parse_strategy(x_router_strategy)
    end_user = payload.safety_identifier or payload.user
    caller = _admit_caller(
        request, x_tenant_id, end_user, model=payload.model, strategy=strategy, metered=True
    )
    guard = _request_guard(caller, RESPONSES_PATH)
    guard.check_input(lambda: input_segments(messages))
    guards = get_gateway_guards()
    reservation: IdempotencyReservation | None = None
    if idempotency_key and not payload.stream:
        claim = _claim_idempotency(
            guards, _idempotency_scope(idempotency_key, RESPONSES_PATH), caller
        )
        if isinstance(claim, IdempotencyRecord):
            stored = json.loads(claim.response_json)
            guard.check_output(lambda: stored)
            return JSONResponse(content=stored, status_code=claim.status_code)
        reservation = claim
    try:
        answer = await _route_response(
            payload, messages, caller, end_user, guard, guards, reservation
        )
    except BaseException:
        if reservation is not None:
            guards.release_idempotency(reservation)
        raise
    return _checked_answer(answer, guard)


def _checked_answer(
    answer: dict[str, Any] | StreamingResponse, guard: RequestGuard
) -> JSONResponse | StreamingResponse:
    """Check and send an answer once it is stored; a stream was checked when it started.

    A blocked answer stays stored, so a retry with the same key is not paid for again.
    """
    if isinstance(answer, StreamingResponse):
        return answer
    guard.check_output(lambda: answer)
    return JSONResponse(content=answer)


async def _route_response(
    payload: ResponseCreateRequest,
    messages: list[ChatMessage],
    caller: _Caller,
    end_user: str | None,
    guard: RequestGuard,
    guards: GatewayGuardService,
    reservation: IdempotencyReservation | None,
) -> dict[str, Any] | StreamingResponse:
    """Route an admitted ``/v1/responses`` request and store its idempotent result."""
    router_request = RouterRequest(
        request_id=guard.request_id,
        messages=messages,
        api_key_id=caller.api_key_id,
        key_limits=caller.key_limits,
        tenant_id=caller.tenant_id,
        user_id=caller.principal,
        session_id=end_user or "default",
        requested_model=payload.model,
        strategy=caller.strategy,
        max_tokens=payload.max_output_tokens or DEFAULT_MAX_TOKENS,
        stream=bool(payload.stream),
    )
    draft = draft_response(
        payload,
        response_id=new_response_id(),
        created_at=int(time()),
        model=payload.model or "nexus-routed",
    )
    if payload.stream:
        return await _stream_response(router_request, draft, guard)

    router_response = await _complete_cached(
        router_request,
        temperature=draft.temperature,
        tenant=caller.cache_namespace,
    )
    body = complete_response(draft, router_response, f"msg_{uuid4().hex}").model_dump(mode="json")
    if reservation is not None:
        guards.complete_idempotency(reservation, json.dumps(body))
    return body


@app.post(EMBEDDINGS_PATH, response_model=None)
async def create_embeddings(
    payload: EmbeddingCreateRequest,
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> Response:
    """Embed texts with the named model (OpenAI Embeddings API).

    No routing strategy applies: vectors of different models are not comparable,
    so the named model answers or the request fails.

    Args:
        payload: Embeddings API request body.
        request: FastAPI request object.
        idempotency_key: Optional idempotency key.
        x_tenant_id: Optional tenant id for hard per-tenant rate limiting.

    Returns:
        A ``list`` of ``embedding`` objects in input order, or an OpenAI-style error.
    """
    try:
        return await _create_embeddings(payload, request, idempotency_key, x_tenant_id)
    except GatewayError as exception:
        return _openai_error(exception)


async def _create_embeddings(
    payload: EmbeddingCreateRequest,
    request: Request,
    idempotency_key: str | None,
    x_tenant_id: str | None,
) -> Response:
    """Validate, admit, and answer one ``POST /v1/embeddings`` request."""
    router = get_router()
    try:
        model = embeddings_api.find_model(payload.model, router.embedding_catalog)
        embeddings_api.check_dimensions(model, payload.dimensions)
        texts = embeddings_api.input_texts(payload, model)
        if idempotency_key:
            embeddings_api.check_replayable(
                len(texts), payload.dimensions or model.default_dimensions
            )
    except GatewayError:
        _key_access(request)  # An unauthenticated caller only ever sees the 401.
        raise
    caller = _admit_caller(
        request,
        x_tenant_id,
        payload.user,
        model=model.model,
        metered=not idempotency_key,
        embeddings=True,
    )
    guard = _request_guard(caller, EMBEDDINGS_PATH)
    try:
        guard.check_input(lambda: [TextSegment("user", text) for text in texts])
    except GatewayError:
        if idempotency_key:  # Not metered yet, because a replay is exempt from the limits.
            _meter_embeddings(request, caller, model.model, x_tenant_id)
        raise
    # The provider charges for a call that has started, so a cancelled request must not
    # stop it: its spend is recorded and its answer stored for a repeat of the key.
    call = asyncio.create_task(
        _call_embeddings(
            payload, request, caller, guard, model, texts, x_tenant_id, idempotency_key
        )
    )
    _embedding_calls.add(call)
    call.add_done_callback(_embedding_calls.discard)
    return await asyncio.shield(call)


_embedding_calls: set[asyncio.Task[Response]] = set()
"""Running embedding calls: the event loop itself keeps only weak references to tasks."""


async def _call_embeddings(
    payload: EmbeddingCreateRequest,
    request: Request,
    caller: _Caller,
    guard: RequestGuard,
    model: EmbeddingModel,
    texts: tuple[str, ...],
    x_tenant_id: str | None,
    idempotency_key: str | None,
) -> Response:
    """Replay a stored answer, or call the provider and store its answer or billed error.

    The idempotency store is used from worker threads: it also deletes expired
    answers, and 300 of the largest took 0.13 s.
    """
    guards = get_gateway_guards()
    reservation: IdempotencyReservation | None = None
    if idempotency_key:
        claim = await asyncio.to_thread(
            _claim_idempotency,
            guards,
            _idempotency_scope(idempotency_key, embeddings_api.idempotency_path(payload)),
            caller,
            lease_seconds=embeddings_api.lease_seconds(get_settings()),
        )
        if isinstance(claim, IdempotencyRecord):
            return _billed_embeddings_response(claim.status_code, claim.response_json.encode())
        reservation = claim
    outcome: EmbeddingResult | GatewayError
    try:
        if reservation is not None:
            caller = _meter_embeddings(request, caller, model.model, x_tenant_id)
        outcome = await get_router().embed(
            EmbeddingRequest(
                request_id=guard.request_id,
                api_key_id=caller.api_key_id,
                key_limits=caller.key_limits,
                tenant_id=caller.tenant_id,
                user_id=caller.principal,
                session_id=payload.user or "default",
                requested_model=model.model,
                embedding_model=model,
                texts=texts,
                dimensions=payload.dimensions,
            )
        )
    except BILLED_ERRORS as exception:
        outcome = routing_error(exception)
    except Exception as exception:
        # Not on cancellation (a shutdown): the provider may have charged by then, so the
        # key stays held until its lease ends.
        if reservation is not None:
            await asyncio.to_thread(guards.release_idempotency, reservation)
        if isinstance(exception, ROUTING_ERRORS):
            raise routing_error(exception) from exception
        raise
    # A large answer takes about a second to write: a worker thread keeps the event loop free.
    return await asyncio.to_thread(
        _answer_embeddings, outcome, payload.encoding_format, guards, reservation
    )


def _meter_embeddings(
    request: Request, caller: _Caller, model: str, tenant_id: str | None
) -> _Caller:
    """Apply the key's budget and requests-per-minute limit, which a replay is exempt from.

    A replay calls no provider. Were it refused, a client that lost the answer which
    used up its budget could never fetch it again.
    """
    if not _virtual_keys_enforced():
        return caller
    access = get_key_gate(get_router().embedding_catalog).admit(
        request.headers.get("authorization"),
        request.headers.get("x-api-key"),
        model=model,
        tenant_id=tenant_id,
        metered=True,
    )
    return replace(caller, key_limits=access.limits)


def _answer_embeddings(
    outcome: EmbeddingResult | GatewayError,
    encoding_format: str | None,
    guards: GatewayGuardService,
    reservation: IdempotencyReservation | None,
) -> Response:
    """Write the answer of a billed call once, and store those bytes for replays."""
    if isinstance(outcome, GatewayError):
        status_code, body = outcome.status_code, json.dumps(outcome.to_openai_body()).encode()
    else:
        status_code, body = status.HTTP_200_OK, embeddings_api.render(outcome, encoding_format)
    if reservation is not None:
        try:
            guards.complete_idempotency(reservation, body.decode(), status_code)
        except (sqlite3.Error, OSError) as write_error:
            # The provider charged for this answer: return it even if it cannot be replayed.
            _logger.warning("idempotency_write_failed", error=str(write_error))
    return _billed_embeddings_response(status_code, body)


def _billed_embeddings_response(status_code: int, body: bytes) -> Response:
    """Return an answer the provider charged for; a failed one asks SDKs not to repeat it.

    The OpenAI SDKs retry 5xx responses by themselves unless ``x-should-retry`` is ``false``.
    """
    headers = None if status_code < 400 else {"x-should-retry": "false"}
    return Response(body, status_code=status_code, headers=headers, media_type="application/json")


@dataclass(frozen=True, slots=True)
class _RoutedStream:
    """A routed stream whose output was pulled up to its first non-empty chunk."""

    first_chunk: tuple[str, str] | None
    chunks: AsyncGenerator[tuple[str, str], None]
    completed: list[RouterResponse]


async def _start_stream(
    router_request: RouterRequest, on_answer: Callable[[RouterResponse], None]
) -> _RoutedStream:
    """Start a routed stream and pull it until its first non-empty chunk.

    Routing failures before any output (rate limits, every provider failed)
    therefore surface as normal HTTP errors instead of a 200 event stream.
    ``completed`` receives the final ``RouterResponse`` (usage, cost, stop
    reason) once the stream finished, just before ``on_answer`` is called with it;
    spend is recorded by the router exactly as for ``/v1/chat/completions`` streams.
    """
    completed: list[RouterResponse] = []

    def finish(response: RouterResponse) -> None:
        completed.append(response)
        on_answer(response)

    chunks = get_router().complete_stream(router_request, on_complete=finish)
    first_chunk: tuple[str, str] | None = None
    try:
        # Empty chunks are not output: keep pulling until text arrives or the
        # stream ends, remembering the model for an empty but successful answer.
        while (chunk := await anext(chunks, None)) is not None:
            first_chunk = chunk
            if chunk[1]:
                break
    except ROUTING_ERRORS as exception:
        raise routing_error(exception) from exception
    return _RoutedStream(first_chunk=first_chunk, chunks=chunks, completed=completed)


async def _whole_answer(router_request: RouterRequest) -> RouterResponse:
    """Return the complete answer to a streamed request, before any of it is sent.

    Tool, JSON-format, and image requests make one non-streaming provider call. Text is
    still streamed from the provider, whose timeout then applies to each chunk
    instead of the whole answer, and collected here.
    """
    try:
        if (
            router_request.uses_tools
            or router_request.response_format is not None
            or router_request.images
        ):
            return await get_router().complete(router_request)
        completed: list[RouterResponse] = []
        async for _ in get_router().complete_stream(router_request, on_complete=completed.append):
            pass
        if not completed:
            raise RoutingFailedError("stream ended without a routed response")
        return completed[-1]
    except ROUTING_ERRORS as exception:
        raise routing_error(exception) from exception


async def _no_chunks() -> AsyncGenerator[tuple[str, str], None]:
    """Yield nothing: the rest of a stream whose whole text was read beforehand."""
    nothing: tuple[tuple[str, str], ...] = ()
    for chunk in nothing:
        yield chunk


async def _stream_response(
    router_request: RouterRequest, draft: ResponseObject, guard: RequestGuard
) -> StreamingResponse:
    """Start a routed stream and render it as Responses API SSE events."""

    def check(response: RouterResponse) -> None:
        guard.check_output(lambda: complete_response(draft, response, "msg"))

    if guard.blocks_output:
        answer = await _whole_answer(router_request)
        check(answer)
        stream = _RoutedStream((answer.model_used, answer.content), _no_chunks(), [answer])
    else:
        stream = await _start_stream(router_request, check)
    return StreamingResponse(
        stream_response_events(draft, stream.first_chunk, stream.chunks, stream.completed),
        media_type="text/event-stream",
    )


@app.post(MESSAGES_PATH, response_model=None)
async def create_message(
    payload: MessageCreateRequest,
    request: Request,
    x_router_strategy: Annotated[str | None, Header(alias="X-Router-Strategy")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> JSONResponse | StreamingResponse:
    """Route an Anthropic Messages API request (documented text and client-tool subset).

    Accepts ``x-api-key`` or ``Authorization`` credentials; ``anthropic-version``
    and ``anthropic-beta`` headers are accepted and ignored. Client tools
    (``tools``, ``tool_choice``, ``tool_use`` / ``tool_result`` blocks) are routed
    like tool calling on ``/v1/chat/completions``: only to tool-capable models,
    and a streamed tool request is answered from one non-streaming provider call.

    Args:
        payload: Messages API request body.
        request: FastAPI request object.
        x_router_strategy: Optional routing strategy header.
        idempotency_key: Optional idempotency key (non-streaming requests only).
        x_tenant_id: Optional tenant id for hard per-tenant rate limiting.

    Returns:
        A ``message`` object, an SSE event stream, or an Anthropic-style error.
    """
    try:
        return await _create_message(
            payload, request, x_router_strategy, idempotency_key, x_tenant_id
        )
    except GatewayError as exception:
        return JSONResponse(
            status_code=exception.status_code, content=exception.to_anthropic_body()
        )


async def _create_message(
    payload: MessageCreateRequest,
    request: Request,
    x_router_strategy: str | None,
    idempotency_key: str | None,
    x_tenant_id: str | None,
) -> JSONResponse | StreamingResponse:
    """Validate, route, and render one ``POST /v1/messages`` request."""
    anthropic_messages.reject_unsupported(payload)
    tools = anthropic_tools.tool_config(payload)
    messages = anthropic_messages.to_router_messages(payload, tools)
    anthropic_messages.check_tool_max_tokens(payload.max_tokens, tools is not None)
    strategy = _parse_strategy(x_router_strategy)
    model = _messages_model(payload.model)
    end_user = payload.metadata.user_id if payload.metadata else None
    caller = _admit_caller(
        request, x_tenant_id, end_user, x_api_key=True, model=model, strategy=strategy, metered=True
    )
    guard = _request_guard(caller, MESSAGES_PATH)
    guard.check_input(lambda: input_segments(messages, tools))
    guards = get_gateway_guards()
    reservation: IdempotencyReservation | None = None
    if idempotency_key and not payload.stream:
        claim = _claim_idempotency(
            guards, _idempotency_scope(idempotency_key, MESSAGES_PATH), caller
        )
        if isinstance(claim, IdempotencyRecord):
            stored = json.loads(claim.response_json)
            guard.check_output(lambda: stored)
            return JSONResponse(content=stored, status_code=claim.status_code)
        reservation = claim
    try:
        answer = await _route_message(
            _RoutedMessage(payload, model, messages, tools), caller, guard, guards, reservation
        )
    except BaseException:
        if reservation is not None:
            guards.release_idempotency(reservation)
        raise
    return _checked_answer(answer, guard)


@dataclass(frozen=True, slots=True)
class _RoutedMessage:
    """A validated ``/v1/messages`` request translated for the router."""

    payload: MessageCreateRequest
    model: str
    messages: list[ChatMessage]
    tools: ToolConfig | None


def _messages_model(requested: str) -> str:
    """Apply ``NEXUS_MESSAGES_MODEL_MAP`` to the ``model`` of a ``/v1/messages*`` request.

    A mapped request is handled exactly as if the client had named the target
    model: the virtual-key allowlist checks it and the routing strategy treats
    it as the requested model. Ids without an entry are returned unchanged.

    Raises:
        GatewayError: 500 when the map points at a model outside the catalog.
    """
    target = get_settings().messages_model_map.get(requested)
    if target is None:
        return requested
    if target not in get_router().model_catalog:
        raise GatewayError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"NEXUS_MESSAGES_MODEL_MAP maps '{requested}' to '{target}', which is not in the "
            "model catalog; map it to a model GET /v1/models lists.",
            error_type="server_error",
            code="model_map_invalid",
        )
    return target


async def _route_message(
    routed: _RoutedMessage,
    caller: _Caller,
    guard: RequestGuard,
    guards: GatewayGuardService,
    reservation: IdempotencyReservation | None,
) -> dict[str, Any] | StreamingResponse:
    """Route an admitted ``/v1/messages`` request and store its idempotent result."""
    payload = routed.payload
    router_request = RouterRequest(
        request_id=guard.request_id,
        messages=routed.messages,
        api_key_id=caller.api_key_id,
        key_limits=caller.key_limits,
        tenant_id=caller.tenant_id,
        user_id=caller.principal,
        session_id=caller.end_user or "default",
        requested_model=routed.model,
        strategy=caller.strategy,
        max_tokens=payload.max_tokens,
        stream=payload.stream,
        tool_config=routed.tools,
    )
    message_id = anthropic_messages.new_message_id()
    stop_sequences = payload.stop_sequences or []
    if payload.stream and (router_request.uses_tools or guard.blocks_output):
        return await _stream_whole_message(router_request, message_id, stop_sequences, guard)
    if payload.stream:
        stream = await _start_stream(
            router_request,
            lambda response: guard.check_output(
                lambda: anthropic_messages.complete_message(message_id, response, stop_sequences)
            ),
        )
        return StreamingResponse(
            anthropic_messages.stream_message_events(
                message_id=message_id,
                model=routed.model,
                input_tokens=estimate_prompt_tokens(router_request.token_estimate_text),
                first_chunk=stream.first_chunk,
                chunks=stream.chunks,
                completed=stream.completed,
                stop_sequences=stop_sequences,
            ),
            media_type="text/event-stream",
        )

    # Sampling parameters are never forwarded upstream; temperature only keys the cache.
    router_response = await _complete_cached(
        router_request,
        temperature=1.0 if payload.temperature is None else payload.temperature,
        tenant=caller.cache_namespace,
        cacheable=lambda response: anthropic_messages.renders(response, stop_sequences),
    )
    message = anthropic_messages.complete_message(message_id, router_response, stop_sequences)
    body = message.model_dump(mode="json")
    if reservation is not None:
        guards.complete_idempotency(reservation, json.dumps(body))
    return body


async def _stream_whole_message(
    router_request: RouterRequest, message_id: str, stop_sequences: list[str], guard: RequestGuard
) -> StreamingResponse:
    """Answer a streamed ``/v1/messages`` request once its whole answer is known.

    Used for tool requests and when a guardrail may block the answer. As on
    ``/v1/chat/completions``, the completion is fetched in full (spend, audit, and
    fallbacks work as usual) and then sent as Anthropic's event sequence, so
    routing errors and blocked answers are HTTP errors before any event, never a
    half-written stream.
    """
    router_response = await _whole_answer(router_request)
    frames = anthropic_messages.tool_message_events(message_id, router_response, stop_sequences)
    guard.check_output(
        lambda: anthropic_messages.complete_message(message_id, router_response, stop_sequences)
    )
    return StreamingResponse(iter(frames), media_type="text/event-stream")


@app.post(COUNT_TOKENS_PATH, response_model=None)
async def count_message_tokens(
    payload: MessageCountTokensRequest, request: Request
) -> JSONResponse:
    """Return nexus's input-token estimate for an Anthropic Messages payload.

    The count is the router's own prompt estimate (about four characters per
    token, tool definitions and earlier tool calls included), the number routing
    strategies and the budget guardrail use. No provider is called and no rate
    limit, budget, or spend is touched.

    Args:
        payload: ``count_tokens`` request body (``model``, ``messages``, ``system``, ``tools``).
        request: FastAPI request object.

    Returns:
        ``{"input_tokens": N}`` or an Anthropic-style error.
    """
    try:
        anthropic_messages.reject_unsupported(payload)
        tools = anthropic_tools.tool_config(payload)
        messages = anthropic_messages.to_router_messages(payload, tools)
        model = _messages_model(payload.model)
        _refuse_embedding_model(request, model)
        if _key_access(request, model=model) is None:
            _anthropic_api_key_id(request)
            keys_api.admit_model_group(get_settings(), model)
    except GatewayError as exception:
        return JSONResponse(
            status_code=exception.status_code, content=exception.to_anthropic_body()
        )
    estimate_text = RouterRequest(
        request_id=uuid4().hex, messages=messages, tool_config=tools
    ).token_estimate_text
    count = AnthropicTokenCount(input_tokens=estimate_prompt_tokens(estimate_text))
    return JSONResponse(content=count.model_dump())


def _chat_error(error: GatewayError) -> Exception:
    """Return the exception that answers a failed ``/v1/chat/completions`` request.

    ``tool_calling_unsupported``, ``response_format_unsupported``, and
    ``image_input_unsupported`` get the OpenAI ``{"error": {...}}`` envelope, like
    every other 400 about those fields;
    other routing errors keep the route's FastAPI ``{"detail": ...}`` body.
    """
    if error.code == TOOL_CALLING_UNSUPPORTED:
        return ToolCallingRequestError(error)
    if error.code in {RESPONSE_FORMAT_UNSUPPORTED, IMAGE_INPUT_UNSUPPORTED}:
        return error
    return HTTPException(error.status_code, detail=error.message)


async def _stream_buffered_completion(
    router_request: RouterRequest, guard: RequestGuard
) -> StreamingResponse:
    """Answer a streamed chat request once its whole answer is known.

    Used for tool, JSON-format, and image requests and when a guardrail may block the
    answer. The completion is fetched in full (spend, audit, and fallbacks work as
    usual), then sent as OpenAI ``chat.completion.chunk`` frames: the whole text (a
    complete JSON document for a JSON format) in one delta, then any
    ``delta.tool_calls``. Routing errors and blocked answers therefore surface as
    HTTP errors before any event is sent, never as a half-written stream.
    """
    try:
        router_response = await _whole_answer(router_request)
    except GatewayError as exception:
        raise _chat_error(exception) from exception
    guard.check_output(lambda: ChatCompletionResponse.from_router_response(router_response))
    return StreamingResponse(
        iter(tool_call_stream_frames(router_response)), media_type="text/event-stream"
    )


def _stream_chat_completion(
    router_request: RouterRequest, guard: RequestGuard
) -> StreamingResponse:
    """Return an OpenAI-compatible SSE stream for a routed completion."""

    async def event_publisher() -> AsyncIterator[str]:
        completion_id = f"chatcmpl-{uuid4().hex}"
        created = int(time())
        model_name = router_request.requested_model or "nexus-routed"
        completed: list[RouterResponse] = []

        def finish(response: RouterResponse) -> None:
            completed.append(response)
            guard.check_output(lambda: ChatCompletionResponse.from_router_response(response))

        try:
            first = True
            stream = get_router().complete_stream(router_request, on_complete=finish)
            async for model_name, chunk in stream:
                delta: dict[str, str] = {"content": chunk}
                if first:
                    delta = {"role": "assistant", "content": chunk}
                    first = False
                payload = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": delta,
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(payload)}\n\n"
            final = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_name,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": completed[-1].finish_reason if completed else "stop",
                    }
                ],
            }
            yield f"data: {json.dumps(final)}\n\n"
            yield "data: [DONE]\n\n"
        except RateLimitExceededError as exception:
            error = {"error": {"message": str(exception), "type": "rate_limit_error"}}
            yield f"data: {json.dumps(error)}\n\n"
            yield "data: [DONE]\n\n"
        except BudgetExceededError as exception:
            error = {"error": {"message": str(exception), "type": "budget_exceeded"}}
            yield f"data: {json.dumps(error)}\n\n"
            yield "data: [DONE]\n\n"
        except RoutingFailedError as exception:
            error_type = routing_error(exception).error_type
            error = {"error": {"message": str(exception), "type": error_type}}
            yield f"data: {json.dumps(error)}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(event_publisher(), media_type="text/event-stream")


@app.get("/v1/spend", response_model=SpendSummaryResponse)
def get_spend(
    request: Request,
    tenant: str | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> SpendSummaryResponse | JSONResponse:
    """Return aggregated spend from the durable ledger.

    In ``virtual_keys`` mode the caller needs a valid key: the master key sees
    every request, a virtual key only the requests made with it.

    Args:
        request: FastAPI request object.
        tenant: Optional tenant filter.
        provider: Optional provider filter.
        model: Optional model filter.

    Returns:
        Spend summary payload, or an OpenAI-style error.
    """
    try:
        access = _key_access(request)
    except GatewayError as error:
        return _openai_error(error)
    api_key_id = None if access is None or access.is_master else access.api_key_id
    summary = get_spend_ledger().summary(
        tenant=tenant, provider=provider, model=model, api_key_id=api_key_id
    )
    return SpendSummaryResponse.from_summary(summary)


def _require_master_key(request: Request) -> None:
    """Admit only the master key; raise the 401 / 403 ``GatewayError`` otherwise."""
    get_key_gate().authorize_admin(
        request.headers.get("authorization"), request.headers.get("x-api-key")
    )


def _require_master_key_when_enforced(request: Request) -> None:
    """Admit only the master key in ``virtual_keys`` mode; admit everyone in ``open`` mode."""
    if _virtual_keys_enforced():
        _require_master_key(request)


@app.post(
    "/v1/spend",
    response_model=SpendSummaryResponse,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def post_spend(payload: SpendRecordRequest) -> SpendSummaryResponse:
    """Record a spend event (portfolio / demo ingestion) and return summary.

    In ``virtual_keys`` mode only the master key may write ledger rows.

    Args:
        payload: Spend event to persist.

    Returns:
        Updated spend summary for the event tenant.
    """
    ledger = get_spend_ledger()
    ledger.record(
        request_id=payload.request_id,
        tenant=payload.tenant,
        provider=payload.provider,
        model=payload.model,
        cost_usd=payload.cost_usd,
        input_tokens=payload.input_tokens,
        output_tokens=payload.output_tokens,
    )
    summary = ledger.summary(tenant=payload.tenant)
    return SpendSummaryResponse.from_summary(summary)


def _openai_error(error: GatewayError) -> JSONResponse:
    """Render a gateway error as an OpenAI-style JSON response."""
    return JSONResponse(status_code=error.status_code, content=error.to_openai_body())


def _feedback_scope(request: Request, x_tenant_id: str | None) -> FeedbackScope:
    """Admit a feedback caller and return the scope its requests belong to.

    The key may arrive as ``Authorization`` or ``x-api-key``, so feedback works
    for requests made through ``/v1/chat/completions``, ``/v1/responses``, and
    ``/v1/messages`` alike.
    """
    caller = _admit_caller(request, x_tenant_id, None, x_api_key=True)
    return FeedbackScope(api_key_id=caller.api_key_id, tenant_id=caller.tenant_id)


@app.post(FEEDBACK_PATH, response_model=None)
def create_feedback(
    payload: FeedbackCreateRequest,
    request: Request,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> JSONResponse:
    """Attach feedback to a completed request, replacing the caller's earlier value.

    One value is kept per ``(request_id, metric, source)``. Only the API key
    and ``X-Tenant-Id`` that made the request may rate it; anything else gets
    the same 404 as an unknown id. The comment is stored and returned, never
    logged.

    Args:
        payload: Feedback body.
        request: FastAPI request object.
        x_tenant_id: Optional tenant id; must match the original request's.

    Returns:
        The stored ``feedback`` object, or an OpenAI-style error.
    """
    try:
        scope = _feedback_scope(request, x_tenant_id)
        write = get_feedback_store().record(
            scope,
            request_id=payload.request_id,
            metric=payload.metric,
            value=payload.value,
            source=payload.source,
            comment=payload.comment,
        )
    except FeedbackKindConflictError as conflict:
        return _openai_error(feedback_api.kind_conflict(conflict))
    except GatewayError as error:
        return _openai_error(error)
    if write is None:
        _logger.info("feedback_rejected", request_id=payload.request_id, reason="request_not_found")
        return _openai_error(feedback_api.request_not_found(payload.request_id))
    record = write.record
    metric_label = (
        record.metric
        if record.metric == get_settings().feedback_metric
        else _FEEDBACK_METRIC_LABELS.label(record.metric)
    )
    router_feedback_total.labels(metric_label, record.model).inc()
    _logger.info(
        "feedback_recorded",
        request_id=record.request_id,
        feedback_id=record.feedback_id,
        metric=record.metric,
        source=record.source,
        value=record.value,
        model=record.model,
        provider=record.provider,
        strategy=record.strategy,
        domain=record.domain,
        created=write.created,
    )
    return JSONResponse(content=feedback_api.feedback_object(record).model_dump(mode="json"))


@app.get(FEEDBACK_SUMMARY_PATH, response_model=None)
def feedback_summary(
    request: Request,
    metric: Annotated[str, Query(pattern=METRIC_PATTERN)] = "quality",
    group_by: Literal["model", "strategy", "domain", "provider"] = "model",
    since: datetime | None = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> JSONResponse:
    """Summarize the caller's feedback for one metric, per model, strategy, domain, or provider.

    Boolean metrics report positives and a 95% Wilson score interval; numeric
    metrics report the mean with a 95% normal-approximation interval. Only the
    caller's own feedback (API key fingerprint plus ``X-Tenant-Id``) is counted.

    Args:
        request: FastAPI request object.
        metric: Metric name.
        group_by: Snapshot field to group by.
        since: Optional ISO 8601 timestamp (naive values are UTC); only feedback
            written at or after it is counted.
        x_tenant_id: Optional tenant id.

    Returns:
        The ``feedback.summary`` object, or an OpenAI-style error.
    """
    try:
        scope = _feedback_scope(request, x_tenant_id)
    except GatewayError as error:
        return _openai_error(error)
    try:
        since_utc = feedback_api.as_utc(since)
    except OverflowError:
        return _openai_error(feedback_api.since_out_of_range())
    summary = get_feedback_store().summary(
        scope,
        metric=metric,
        group_by=group_by,
        since=since_utc.timestamp() if since_utc is not None else None,
    )
    body = feedback_api.summary_response(summary, since_utc).model_dump(mode="json")
    return JSONResponse(content=body)


@app.post(KEYS_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def create_key(payload: KeyCreateRequest) -> JSONResponse:
    """Issue a virtual key (master key only); the response is the only time its secret is shown.

    Args:
        payload: Key fields: alias, tenant, models, budget, window, RPM limit,
            expiry, metadata, and whether it starts blocked.

    Returns:
        The new ``virtual_key`` object with its secret ``key``, or an OpenAI-style error.
    """
    try:
        created = get_key_admin().create(payload)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("virtual_key_created", key_id=created.id, key_prefix=created.key_prefix)
    return JSONResponse(content=created.model_dump(mode="json"))


@app.get(KEYS_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def list_keys(
    alias: str | None = None,
    tenant: str | None = None,
    blocked: bool | None = None,
    expired: bool | None = None,
    revoked: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=keys_api.MAX_PAGE_SIZE)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JSONResponse:
    """List virtual keys, newest first, without secrets (master key only).

    Revoked keys stay listed (``status: revoked``) unless ``revoked=false``.

    Args:
        alias: Only keys with this alias.
        tenant: Only keys bound to this tenant.
        blocked: Only blocked (``true``) or unblocked (``false``) keys.
        expired: Only keys past (``true``) or before (``false``) their expiry.
        revoked: Only revoked (``true``) or unrevoked (``false``) keys.
        limit: Page size (1-100).
        offset: Number of matching keys to skip.

    Returns:
        An OpenAI-style ``list`` page with ``total`` and ``has_more``.
    """
    page = get_key_admin().list_keys(
        alias=alias,
        tenant=tenant,
        blocked=blocked,
        expired=expired,
        revoked=revoked,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(content=page.model_dump(mode="json"))


@app.get(KEY_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def retrieve_key(key_id: str) -> JSONResponse:
    """Return one virtual key with its current spend (master key only).

    Args:
        key_id: Key id such as ``vk_...``.

    Returns:
        The ``virtual_key`` object, or an OpenAI-style 404.
    """
    try:
        key = get_key_admin().get(key_id)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=key.model_dump(mode="json"))


@app.patch(KEY_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def update_key(key_id: str, payload: KeyUpdateRequest) -> JSONResponse:
    """Change a key's limits (master key only); ``null`` clears a limit, omitted fields stay.

    Args:
        key_id: Key id.
        payload: Fields to change.

    Returns:
        The updated ``virtual_key`` object, or an OpenAI-style error.
    """
    try:
        key = get_key_admin().update(key_id, payload)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("virtual_key_updated", key_id=key.id, fields=sorted(payload.model_fields_set))
    return JSONResponse(content=key.model_dump(mode="json"))


def _revoke_key(key_id: str) -> JSONResponse:
    try:
        key = get_key_admin().revoke(key_id)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("virtual_key_revoked", key_id=key.id)
    return JSONResponse(content=key.model_dump(mode="json"))


@app.delete(KEY_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def delete_key(key_id: str) -> JSONResponse:
    """Revoke a key for good (master key only); it stays listed as ``revoked`` for audit.

    Args:
        key_id: Key id.

    Returns:
        The revoked ``virtual_key`` object, or an OpenAI-style 404.
    """
    return _revoke_key(key_id)


@app.post(KEY_REVOKE_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def revoke_key(key_id: str) -> JSONResponse:
    """Revoke a key (same as ``DELETE /v1/keys/{key_id}``; master key only).

    Args:
        key_id: Key id.

    Returns:
        The revoked ``virtual_key`` object, or an OpenAI-style 404.
    """
    return _revoke_key(key_id)


@app.post(KEY_ROTATE_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def rotate_key(key_id: str) -> JSONResponse:
    """Replace a key's secret (master key only); the old secret stops working at once.

    The key id, limits, and spend are kept.

    Args:
        key_id: Key id.

    Returns:
        The ``virtual_key`` object with its new secret ``key``, or an OpenAI-style error.
    """
    try:
        rotated = get_key_admin().rotate(key_id)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("virtual_key_rotated", key_id=rotated.id, key_prefix=rotated.key_prefix)
    return JSONResponse(content=rotated.model_dump(mode="json"))


@app.get(KEY_INFO_PATH, response_model=None)
def key_info(request: Request) -> JSONResponse:
    """Describe the calling virtual key: limits, models, window spend, and reset time.

    Args:
        request: FastAPI request object (the key arrives as ``Authorization`` or
            ``x-api-key``).

    Returns:
        The caller's ``virtual_key`` object (never its secret), or an OpenAI-style error.
    """
    try:
        key = get_key_gate().describe(
            request.headers.get("authorization"), request.headers.get("x-api-key")
        )
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=key.model_dump(mode="json"))


@app.get(KEY_ALERTS_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def list_key_alerts(
    key_id: str,
    limit: Annotated[int, Query(ge=1, le=keys_api.MAX_PAGE_SIZE)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    event_type: Annotated[AlertEventType | None, Query(alias="type")] = None,
) -> JSONResponse:
    """List a key's budget alerts, newest first, with webhook delivery status (master key only).

    Args:
        key_id: Virtual key id (revoked keys included).
        limit: Page size (1-100).
        offset: Number of alerts to skip.
        event_type: Only alerts of this type (``type`` query parameter).

    Returns:
        An OpenAI-style ``list`` page of ``budget_alert`` objects, or an OpenAI-style 404.
    """
    try:
        page = get_alert_admin().history(key_id, limit=limit, offset=offset, event_type=event_type)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=page.model_dump(mode="json"))


@app.post(ALERTS_TEST_PATH, response_model=None, dependencies=[Depends(_require_master_key)])
def send_test_alert() -> JSONResponse:
    """Send one signed ``budget.test`` event to every webhook destination (master key only).

    The attempt is synchronous and never retried or recorded, so a receiver can
    be checked before real alerts depend on it.

    Returns:
        The event id, its payload, and each destination's outcome, or an
        OpenAI-style 400 when budget alerts are off or have no destination.
    """
    try:
        result = get_alert_admin().send_test()
    except GatewayError as error:
        return _openai_error(error)
    _logger.info(
        "budget_alert_test",
        event_id=result.id,
        delivered=sum(delivery.delivered for delivery in result.deliveries),
        destinations=len(result.deliveries),
    )
    return JSONResponse(content=result.model_dump(mode="json"))


@app.post(
    PROMPTS_PATH,
    response_model=None,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def create_prompt(payload: PromptCreateRequest) -> JSONResponse:
    """Register a new versioned prompt template with its immutable ``v1``."""
    try:
        published = get_prompt_admin().create(payload)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info(
        "prompt_created",
        prompt_id=published.prompt.id,
        version=published.version.version,
        digest=published.version.digest,
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=published.model_dump(mode="json"),
    )


@app.get(PROMPTS_PATH, response_model=None)
def list_prompts(
    request: Request,
    tag: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PROMPTS_PAGE_SIZE)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JSONResponse:
    """List registered prompt templates with active labels and latest version."""
    try:
        _key_access(request)
        page = get_prompt_admin().list_prompts(tag=tag, limit=limit, offset=offset)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=page.model_dump(mode="json"))


@app.get(PROMPT_PATH, response_model=None)
def retrieve_prompt(prompt_id: str, request: Request) -> JSONResponse:
    """Return one prompt's metadata, active labels, and all published versions."""
    try:
        _key_access(request)
        detail = get_prompt_admin().get(prompt_id)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=detail.model_dump(mode="json"))


@app.post(
    PROMPT_VERSIONS_PATH,
    response_model=None,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def publish_prompt_version(
    prompt_id: str, payload: PromptVersionCreateRequest
) -> JSONResponse:
    """Publish a new immutable version (``v(N+1)``) of an existing prompt."""
    try:
        published = get_prompt_admin().publish_version(prompt_id, payload)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info(
        "prompt_version_published",
        prompt_id=published.prompt.id,
        version=published.version.version,
        digest=published.version.digest,
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=published.model_dump(mode="json"),
    )


@app.get(PROMPT_VERSION_PATH, response_model=None)
def retrieve_prompt_version(prompt_id: str, version: int, request: Request) -> JSONResponse:
    """Return one exact immutable version of a registered prompt."""
    try:
        _key_access(request)
        found = get_prompt_admin().get_version(prompt_id, version)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=found.model_dump(mode="json"))


@app.put(
    PROMPT_LABEL_PATH,
    response_model=None,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def set_prompt_label(
    prompt_id: str, label: str, payload: PromptLabelSetRequest
) -> JSONResponse:
    """Promote or roll back an environment label (such as ``production``) to ``version``."""
    try:
        updated = get_prompt_admin().set_label(prompt_id, label, payload.version)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("prompt_label_set", prompt_id=prompt_id, label=label, version=payload.version)
    return JSONResponse(content=updated.model_dump(mode="json"))


@app.delete(
    PROMPT_LABEL_PATH,
    response_model=None,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def delete_prompt_label(prompt_id: str, label: str) -> JSONResponse:
    """Remove an environment label from a prompt."""
    try:
        updated = get_prompt_admin().delete_label(prompt_id, label)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("prompt_label_deleted", prompt_id=prompt_id, label=label)
    return JSONResponse(content=updated.model_dump(mode="json"))


@app.post(PROMPT_RENDER_PATH, response_model=None)
def render_prompt(
    prompt_id: str, payload: PromptRenderRequest, request: Request
) -> JSONResponse:
    """Dry-run render a prompt version with variables without calling an LLM."""
    try:
        _key_access(request)
        rendered = get_prompt_admin().render(prompt_id, payload)
    except GatewayError as error:
        return _openai_error(error)
    return JSONResponse(content=rendered.model_dump(mode="json"))


@app.delete(
    PROMPT_PATH,
    response_model=None,
    dependencies=[Depends(_require_master_key_when_enforced)],
)
def delete_prompt(prompt_id: str) -> JSONResponse:
    """Delete a prompt along with all of its versions and environment labels."""
    try:
        deleted = get_prompt_admin().delete(prompt_id)
    except GatewayError as error:
        return _openai_error(error)
    _logger.info("prompt_deleted", prompt_id=prompt_id)
    return JSONResponse(content=deleted.model_dump(mode="json"))
