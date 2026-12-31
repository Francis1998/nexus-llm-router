"""Observe-Decide-Act routing engine."""

import asyncio
import inspect
import sqlite3
import time
from array import array
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Protocol

from adapters.base import BaseProviderAdapter, ProviderEmbeddings, ProviderError
from adapters.embeddings import is_transient
from adapters.registry import AdapterRegistry
from observability.logging import get_logger
from observability.metrics import (
    provider_cached_tokens_total,
    provider_error_rate,
    router_cost_usd_total,
    router_latency_seconds,
    router_requests_total,
)
from router.analyzer import RequestAnalyzer, estimate_prompt_tokens
from router.audit import AuditLog
from router.capability_catalog import ModelCapabilityCatalog
from router.config import (
    MODEL_GROUP_PREFIX,
    Clock,
    RouterSettings,
    catalog_at,
    default_model_catalog,
    has_scheduled_price,
    utc_now,
)
from router.embeddings import (
    EMBEDDING_MODELS,
    EMBEDDINGS_LABEL,
    EmbeddingModel,
    EmbeddingRequest,
    EmbeddingResult,
    billed_model,
    billed_usage,
    embedding_circuit,
    highest_embedding_tokens,
    is_same_model,
    ordered_vectors,
    texts_digest,
)
from router.fallback_scoreboard import ProviderFallbackScoreboard
from router.feedback import FeedbackStore
from router.images import VISION_CAPABILITY
from router.model_ids import resolve_catalog_model
from router.prompt_cache import PromptCacheUsage
from router.schemas import (
    TOOL_CAPABILITY,
    AuditRecord,
    DomainTag,
    ModelCandidate,
    ProviderResponse,
    RouterRequest,
    RouterResponse,
    RoutingDecision,
    RoutingStrategyName,
    TaskSignals,
)
from router.state import RequestState, RoutingStateMachine
from router.strategies import (
    CanaryShadowSplitStats,
    CostAnomalyStats,
    FailoverPriorityStrategy,
    FamilySpendWindow,
    InflightStats,
    LatencySlopeStats,
    LatencyStats,
    ProviderColdStartStats,
    ProviderErrorBudgetResetStats,
    ProviderHourlySpendWindow,
    ProviderRetryAfterCooldown,
    ProviderWeightStats,
    RateLimitStats,
    RegionFailoverHysteresisStats,
    RoutingStrategy,
    StickyModelPinExpireStats,
    StickyRegionDrainStats,
    StickyRegionWarmupStats,
    StickySessionMigrateStats,
    SuccessStats,
    TenantBudgetCascadeStats,
    TenantBudgetCascadeStrategy,
    TenantFairQueueStats,
    TenantPriorityLaneStats,
    TenantQuotaBurstStats,
    TierRequestStats,
    TokenBucketStats,
    TokenRpmWindow,
    build_strategies,
    known_model_capabilities,
)
from safety.budget import BudgetExceededError, BudgetGuardrail
from safety.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError
from safety.model_deprecation import ModelDeprecationGuard
from safety.pii import PiiScrubber
from safety.rate_limiter import TokenBucketRateLimiter
from safety.spend_ledger import SpendLedger, SpendRecord

# Provider HTTP statuses that reject the request itself (malformed input, a
# prompt too large for the model). They are the caller's fault, unlike 401/403/404
# (gateway credentials or model id), 408/409 (transient), 429 (quota), and 5xx.
_CLIENT_ERROR_STATUS_CODES = frozenset({400, 413, 422})
# The provider works, but this account may not use the model, or it does not exist.
_MODEL_DENIED_STATUS_CODES = frozenset({403, 404})
# Same tolerance as ``BudgetGuardrail``: float sums can land a hair above a budget.
_KEY_BUDGET_EPSILON_USD = 1e-9


class RoutingFailedError(RuntimeError):
    """Raised when no provider in the fallback chain succeeds."""


class ProviderRejectedRequestError(RoutingFailedError):
    """Raised when a provider rejects the request itself (HTTP 400, 413, or 422).

    The request, not the provider, is at fault, so the rejection is neither
    recorded against provider health nor retried on another provider.
    """

    def __init__(self, message: str, *, status_code: int) -> None:
        """Initialize the error.

        Args:
            message: Human-readable rejection description.
            status_code: Provider HTTP status to return to the caller.
        """
        super().__init__(message)
        self.status_code = status_code


class UnpricedModelError(RoutingFailedError):
    """Raised for a model that neither its adapter nor the catalog prices.

    Its spend could not be recorded or held against a budget, so the attempt is
    skipped before dispatch (fail closed) and the fallback chain continues. The
    router raises it for the request only when no candidate has a price: a
    gateway configuration error, not a budget overrun.
    """


class ToolCallingUnsupportedError(RoutingFailedError):
    """Raised when no model the strategy chose can serve a tool-calling request.

    A request that offers ``tools`` (or replays tool calls and results) only goes
    to candidates whose capability data lists ``tools``. When the routing
    decision has none, no provider is called: the request itself needs a
    capability the routed models lack, so the API answers HTTP 400.
    """


class ImageInputUnsupportedError(RoutingFailedError):
    """Raised when no model the strategy chose can read the request's images.

    A model needs the ``vision`` capability and an adapter that sends every image
    type of the request (Gemini takes no GIF). When none is left, no provider is
    called and the API answers HTTP 400: the images are never dropped silently.
    """


class ResponseFormatUnsupportedError(RoutingFailedError):
    """Raised when no model the strategy chose offers the requested ``response_format``.

    A provider without the mode (Anthropic has no ``json_object``) would answer
    with free text, so those candidates are skipped. When none is left, no
    provider is called and the API answers HTTP 400.
    """


class BudgetRefusedError(RoutingFailedError, BudgetExceededError):
    """Raised when the budget guardrail refused every candidate with a price.

    No candidate fit the subject's remaining budget, so retrying cannot succeed
    until the budget allows it. It is a ``BudgetExceededError`` for the API's
    402 mapping and a ``RoutingFailedError`` for callers catching that.
    """


class KeyBudgetExceededError(BudgetExceededError):
    """Raised when a candidate's estimated cost exceeds the API key's remaining budget."""


class KeySpendListener(Protocol):
    """Observer of virtual-key spend, such as the budget alert service.

    Both calls happen after the fact on the request's path, so they must
    return at once (queue any work) and must not raise: a listener's failure
    never changes the request's outcome.
    """

    def key_spend_settled(self, api_key_id: str, request_id: str, settled_at: float) -> None:
        """Handle a virtual-key request whose real cost was written to the spend ledger.

        ``settled_at`` is the ledger record's own timestamp.
        """

    def key_budget_refused(self, api_key_id: str, request_id: str, refused_at: float) -> None:
        """Handle a request refused (HTTP 402) because no candidate fit the key's budget."""


class NoEligibleModelError(RoutingFailedError):
    """Raised when the request's API key permits no eligible model."""


class InvalidModelGroupError(RoutingFailedError):
    """The requested group is unknown or conflicts with the requested strategy."""


def validate_model_group_catalog(
    settings: RouterSettings, catalog: Mapping[str, ModelCandidate]
) -> None:
    """Validate every member before applying caller-specific restrictions."""
    for name, members in settings.model_groups.items():
        for model in members:
            if model not in catalog:
                raise ValueError(
                    f"NEXUS_MODEL_GROUPS group '{name}' names '{model}' outside the catalog"
                )


def resolve_model_group(
    settings: RouterSettings,
    model: str | None,
    allowed: frozenset[str] | None,
    strategy: RoutingStrategyName | None = None,
) -> tuple[str, ...]:
    """Return eligible group members in preference order, or () for ordinary model hints."""
    if model is None or not model.startswith(MODEL_GROUP_PREFIX):
        return ()
    members = settings.model_groups.get(model.removeprefix(MODEL_GROUP_PREFIX))
    if not members:
        raise InvalidModelGroupError("Unknown model group. Use a configured group:<name>.")
    if strategy not in (None, RoutingStrategyName.FAILOVER_PRIORITY):
        raise InvalidModelGroupError("Model groups require the failover-priority strategy.")
    eligible = tuple(member for member in members if allowed is None or member in allowed)
    if not eligible:
        raise NoEligibleModelError("This API key may not use any model in the requested group.")
    return eligible


class ResponseRecordingError(RoutingFailedError):
    """Raised when recording a request that a provider already answered failed.

    Spend-ledger and audit-log I/O errors are only logged, so this is a gateway
    bug. The provider answered and billed the request, so it is never retried on
    a fallback or counted against the provider; as a ``RoutingFailedError`` it
    still ends a started stream with the surface's error event.
    """


class InvalidEmbeddingsError(RoutingFailedError):
    """Raised when a provider's vectors do not match the request one to one.

    The provider answered and billed, so its usage is recorded. The call is not
    repeated: that would pay again for what is most likely the same answer.
    """


def _accepts_response_format(method: Callable[..., object]) -> bool:
    """Return whether an adapter method can be called with ``response_format=...``."""
    parameters = inspect.signature(method).parameters
    return "response_format" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


class NexusRouter:
    """Production routing engine implementing Observe, Decide, and Act."""

    def __init__(
        self,
        settings: RouterSettings,
        adapter_registry: AdapterRegistry,
        analyzer: RequestAnalyzer | None = None,
        model_catalog: Mapping[str, ModelCandidate] | None = None,
        feedback_store: FeedbackStore | None = None,
        clock: Clock | None = None,
        capability_catalog: ModelCapabilityCatalog | None = None,
        key_spend_listener: KeySpendListener | None = None,
        embedding_catalog: Mapping[str, EmbeddingModel] | None = None,
    ) -> None:
        """Initialize router dependencies.

        Args:
            settings: Router runtime settings.
            adapter_registry: Provider adapter registry.
            analyzer: Optional request analyzer override.
            model_catalog: Optional model catalog override, at static list prices.
            feedback_store: Optional request-feedback store override; defaults
                to one at ``settings.feedback_path``.
            clock: Optional source of the current timezone-aware time, which fixes
                each request's list prices (``router.config.PRICE_SCHEDULE``);
                defaults to ``router.config.utc_now``.
            capability_catalog: Optional model capability catalog that decides
                which models may serve tool-calling requests; defaults to the
                built-in capabilities (``GET /v1/models`` ``nexus.capabilities``)
                of every catalog model.
            key_spend_listener: Optional observer told when a virtual key's
                spend settles or its budget refuses a request (budget alerts).
            embedding_catalog: Optional embedding models of ``embed``; defaults to
                ``router.embeddings.EMBEDDING_MODELS``. Never merged with
                ``model_catalog``, so routing strategies cannot see them.
        """
        self._settings = settings
        self._adapter_registry = adapter_registry
        self._key_spend_listener = key_spend_listener
        self._analyzer = analyzer or RequestAnalyzer()
        self._clock = clock or utc_now
        self._list_catalog = dict(model_catalog or default_model_catalog())
        self._embedding_catalog = dict(
            EMBEDDING_MODELS if embedding_catalog is None else embedding_catalog
        )
        validate_model_group_catalog(settings, self._list_catalog)
        # Shared with the routing strategies and re-priced in place per request.
        self._model_catalog = catalog_at(self._list_catalog, self._clock())
        self._capability_catalog = (
            capability_catalog
            if capability_catalog is not None
            else ModelCapabilityCatalog(
                seed={model: known_model_capabilities(model) for model in self._model_catalog}
            )
        )
        self._budget_guardrail = BudgetGuardrail(settings.budget_cap_usd)
        self._feedback_store = feedback_store or FeedbackStore(
            settings.feedback_path, window_seconds=settings.feedback_window_seconds
        )
        self._latency_stats = LatencyStats()
        self._inflight_stats = InflightStats()
        self._success_stats = SuccessStats()
        self._rate_limit_stats = RateLimitStats()
        self._token_bucket_stats = TokenBucketStats(
            settings.token_bucket_capacity,
            settings.token_bucket_refill_per_sec,
        )
        self._tier_request_stats = TierRequestStats()
        self._family_spend_window = FamilySpendWindow(
            settings.soft_family_budget_window_seconds,
        )
        self._cost_anomaly_stats = CostAnomalyStats()
        self._provider_weight_stats = ProviderWeightStats(
            settings.provider_weight_decay_factor,
            settings.provider_weight_recover,
        )
        self._retry_after_cooldown = ProviderRetryAfterCooldown(
            settings.retry_after_default_seconds
        )
        self._latency_slope_stats = LatencySlopeStats(settings.latency_slope_window)
        self._provider_hourly_spend_window = ProviderHourlySpendWindow()
        self._token_rpm_window = TokenRpmWindow()
        self._region_failover_hysteresis_stats = RegionFailoverHysteresisStats()
        self._tenant_budget_cascade_stats = TenantBudgetCascadeStats()
        self._provider_error_budget_reset_stats = ProviderErrorBudgetResetStats(
            settings.provider_error_budget_reset_seconds
        )
        self._sticky_region_warmup_stats = StickyRegionWarmupStats()
        self._tenant_quota_burst_stats = TenantQuotaBurstStats(
            settings.tenant_quota_burst_window_seconds
        )
        self._sticky_session_migrate_stats = StickySessionMigrateStats()
        self._provider_cold_start_stats = ProviderColdStartStats(
            settings.provider_cold_start_lookback
        )
        self._tenant_fair_queue_stats = TenantFairQueueStats(settings.tenant_fair_queue_lookback)
        self._sticky_region_drain_stats = StickyRegionDrainStats()
        self._provider_canary_shadow_stats = CanaryShadowSplitStats()
        self._sticky_model_pin_expire_stats = StickyModelPinExpireStats()
        self._tenant_priority_lane_stats = TenantPriorityLaneStats(
            settings.tenant_priority_lane_lookback
        )
        self._circuit_breakers = CircuitBreakerRegistry()
        failover_priority = list(
            dict.fromkeys(
                self._catalog_setting("failover_priority", model)
                for model in settings.failover_priority
            )
        )
        self._strategies = build_strategies(
            self._model_catalog,
            self._latency_stats,
            self._inflight_stats,
            settings.quality_floor,
            self._catalog_setting("ab_model_a", settings.ab_model_a),
            self._catalog_setting("ab_model_b", settings.ab_model_b),
            settings.ab_model_a_weight,
            self._circuit_breakers,
            settings.blend_quality_weight,
            settings.blend_cost_weight,
            settings.blend_latency_weight,
            settings.request_cost_ceiling_usd,
            self._catalog_setting("canary_stable_model", settings.canary_stable_model),
            self._catalog_setting("canary_model", settings.canary_model),
            settings.canary_weight,
            settings.latency_sla_ms,
            settings.prompt_prefix_cache_min_chars,
            settings.epsilon,
            settings.availability_slo,
            self._success_stats,
            failover_priority,
            settings.health_blend_success_weight,
            settings.health_blend_latency_weight,
            settings.health_blend_quality_weight,
            settings.health_blend_cost_weight,
            settings.concurrency_cap,
            rate_limit_stats=self._rate_limit_stats,
            token_bucket_stats=self._token_bucket_stats,
            hcl_health_weight=settings.hcl_health_weight,
            hcl_cost_weight=settings.hcl_cost_weight,
            hcl_latency_weight=settings.hcl_latency_weight,
            tier_request_stats=self._tier_request_stats,
            tier_frontier_rpm=settings.tier_frontier_rpm,
            tier_mid_rpm=settings.tier_mid_rpm,
            tier_economy_rpm=settings.tier_economy_rpm,
            provider_family_cost_ceiling_usd=settings.provider_family_cost_ceiling_usd,
            adaptive_exploration_base=settings.adaptive_exploration_base,
            adaptive_exploration_min=settings.adaptive_exploration_min,
            family_spend_window=self._family_spend_window,
            soft_family_budget_usd=settings.soft_family_budget_usd,
            sticky_region_failover_preferences=settings.sticky_region_failover_preferences,
            latency_slo_ms=settings.latency_slo_ms,
            shadow_traffic_percent=settings.shadow_traffic_percent,
            canary_cost_blend_percent=settings.canary_cost_blend_percent,
            cost_anomaly_stats=self._cost_anomaly_stats,
            token_cost_anomaly_ratio=settings.token_cost_anomaly_ratio,
            latency_hedge_ms=settings.latency_hedge_ms,
            prompt_length_tier_tokens=settings.prompt_length_tier_tokens,
            retry_budget_default=settings.retry_budget_default,
            cache_hit_sticky_min_chars=settings.cache_hit_sticky_min_chars,
            embedding_cache_namespace_prefix=settings.embedding_cache_namespace_prefix,
            circuit_half_open_probe_budget=settings.circuit_half_open_probe_budget,
            semantic_cache_ttl_seconds=settings.semantic_cache_ttl_seconds,
            provider_spend_soft_usd=settings.provider_spend_soft_usd,
            carbon_aware_max_intensity=settings.carbon_aware_max_intensity,
            tenant_concurrency_lease=settings.tenant_concurrency_lease,
            provider_error_budget_rate=settings.provider_error_budget_rate,
            region_latency_p99_ms=settings.region_latency_p99_ms,
            sticky_canary_cost_percent=settings.sticky_canary_cost_percent,
            queue_depth_soft_cap=settings.queue_depth_soft_cap,
            provider_quota_lookback=settings.provider_quota_lookback,
            adaptive_timeout_hedge_ratio=settings.adaptive_timeout_hedge_ratio,
            token_bucket_tenant_rate=settings.token_bucket_tenant_rate,
            region_carbon_blend_weight=settings.region_carbon_blend_weight,
            provider_weight_decay_factor=settings.provider_weight_decay_factor,
            provider_weight_recover=settings.provider_weight_recover,
            provider_weight_stats=self._provider_weight_stats,
            retry_after_default_seconds=settings.retry_after_default_seconds,
            retry_after_cooldown=self._retry_after_cooldown,
            latency_slope_window=settings.latency_slope_window,
            latency_slope_threshold_ms=settings.latency_slope_threshold_ms,
            latency_slope_stats=self._latency_slope_stats,
            provider_hourly_cost_ceiling_usd=settings.provider_hourly_cost_ceiling_usd,
            provider_hourly_spend_window=self._provider_hourly_spend_window,
            token_rpm_ceiling=settings.token_rpm_ceiling,
            provider_circuit_probe_budget=settings.provider_circuit_probe_budget,
            carbon_latency_latency_weight=settings.carbon_latency_latency_weight,
            carbon_latency_carbon_weight=settings.carbon_latency_carbon_weight,
            token_rpm_window=self._token_rpm_window,
            adaptive_concurrency_base_cap=settings.adaptive_concurrency_base_cap,
            adaptive_concurrency_min_cap=settings.adaptive_concurrency_min_cap,
            adaptive_concurrency_latency_ms=settings.adaptive_concurrency_latency_ms,
            provider_token_fair_share_ceiling=settings.provider_token_fair_share_ceiling,
            region_failover_hysteresis_successes=settings.region_failover_hysteresis_successes,
            region_failover_hysteresis_stats=self._region_failover_hysteresis_stats,
            tenant_budget_cascade_soft=settings.tenant_budget_cascade_soft,
            tenant_budget_cascade_hard=settings.tenant_budget_cascade_hard,
            tenant_budget_cascade_stats=self._tenant_budget_cascade_stats,
            provider_error_budget_reset_fraction=settings.provider_error_budget_reset_fraction,
            provider_error_budget_reset_seconds=settings.provider_error_budget_reset_seconds,
            provider_error_budget_reset_stats=self._provider_error_budget_reset_stats,
            sticky_region_warmup_requests=settings.sticky_region_warmup_requests,
            sticky_region_warmup_stats=self._sticky_region_warmup_stats,
            tenant_quota_burst_stats=self._tenant_quota_burst_stats,
            tenant_quota_burst_soft=settings.tenant_quota_burst_soft,
            tenant_quota_burst_hard=settings.tenant_quota_burst_hard,
            tenant_quota_burst_window_seconds=settings.tenant_quota_burst_window_seconds,
            provider_tail_latency_hedge_ms=settings.provider_tail_latency_hedge_ms,
            sticky_session_migrate_stats=self._sticky_session_migrate_stats,
            sticky_session_migrate_success_threshold=(
                settings.sticky_session_migrate_success_threshold
            ),
            provider_cold_start_stats=self._provider_cold_start_stats,
            provider_cold_start_lookback=settings.provider_cold_start_lookback,
            provider_cold_start_target=settings.provider_cold_start_target,
            tenant_fair_queue_stats=self._tenant_fair_queue_stats,
            tenant_fair_queue_lookback=settings.tenant_fair_queue_lookback,
            sticky_region_drain_stats=self._sticky_region_drain_stats,
            sticky_region_drain_regions=settings.sticky_region_drain_regions,
            provider_canary_shadow_stats=self._provider_canary_shadow_stats,
            provider_canary_primary_provider=settings.provider_canary_primary_provider,
            provider_canary_shadow_percent=settings.provider_canary_shadow_percent,
            sticky_model_pin_expire_stats=self._sticky_model_pin_expire_stats,
            sticky_model_pin_ttl_seconds=settings.sticky_model_pin_ttl_seconds,
            tenant_priority_lane_stats=self._tenant_priority_lane_stats,
            tenant_priority_high_tenants=settings.tenant_priority_high_tenants,
            tenant_priority_low_tenants=settings.tenant_priority_low_tenants,
            tenant_priority_lane_lookback=settings.tenant_priority_lane_lookback,
            tenant_priority_high_quota=settings.tenant_priority_high_quota,
            tenant_priority_normal_quota=settings.tenant_priority_normal_quota,
            tenant_priority_low_quota=settings.tenant_priority_low_quota,
            deadline_aware_threshold_ms=settings.deadline_aware_threshold_ms,
            provider_success_floor=settings.provider_success_floor,
            provider_warmup_blend=settings.provider_warmup_blend,
            tenant_soft_isolation_rpm=settings.tenant_soft_isolation_rpm,
            prompt_injection_risk_threshold=settings.prompt_injection_risk_threshold,
            thinking_complexity_threshold=settings.thinking_complexity_threshold,
            feedback_stats=self._feedback_store,
            dispatch_guard=self,
            image_guard=self,
            feedback_metric=settings.feedback_metric,
            feedback_min_samples=settings.feedback_min_samples,
        )
        self._audit_log = AuditLog(settings.audit_log_path)
        self._spend_ledger = SpendLedger(settings.spend_ledger_path)
        self._pii_scrubber = PiiScrubber(settings.enable_pii_scrubbing)
        self._rate_limiter = TokenBucketRateLimiter(
            settings.rate_limit_capacity,
            settings.rate_limit_refill_per_second,
        )
        self._fallback_scoreboard = ProviderFallbackScoreboard()
        # Reads the router's clock, so lifecycle dates follow an injected clock too.
        self._deprecation_guard = ModelDeprecationGuard(today=self._clock)
        self._logger = get_logger(__name__)
        self._catalog_priced_models, self._unpriced_models = self._classify_model_prices()

    def _catalog_setting(self, setting: str, model: str) -> str:
        """Return the catalog model that a model-valued setting routes to.

        A setting that still names a former catalog model (for example
        ``NEXUS_CANARY_MODEL=gemini-4-argon``) routes to its successor
        (``router.model_ids.CATALOG_SUCCESSORS``) instead of failing strategy
        construction; each substitution is logged.

        Args:
            setting: Settings field name, such as ``canary_model``.
            model: The model id the setting names.

        Returns:
            The model id to hand to the routing strategies.
        """
        resolved = resolve_catalog_model(model, self._list_catalog)
        if resolved != model:
            get_logger(__name__).warning(
                "former_catalog_model_setting",
                setting=f"NEXUS_{setting.upper()}",
                model=model,
                successor=resolved,
            )
        return resolved

    def _warn_if_deprecated(self, request: RouterRequest) -> None:
        """Log ``ModelDeprecationGuard``'s verdict when a request names a deprecated model.

        Routing is unchanged: the strategy decides as before. The warning names
        the replacement and, once the provider reroutes the model, the model it
        answers with (``routed_to``), so operators can find clients to migrate.
        """
        if not request.requested_model:
            return
        verdict = self._deprecation_guard.check(request.requested_model)
        if verdict.is_deprecated:
            self._logger.warning(
                "deprecated_model_requested",
                request_id=request.request_id,
                model=verdict.model_id,
                severity=verdict.severity,
                replacement=verdict.replacement,
                routed_to=verdict.routed_to,
                reason=verdict.reason,
            )

    @property
    def model_catalog(self) -> Mapping[str, ModelCandidate]:
        """Return the routable model catalog at the list prices in effect now (read-only)."""
        return MappingProxyType(catalog_at(self._list_catalog, self._clock()))

    @property
    def embedding_catalog(self) -> Mapping[str, EmbeddingModel]:
        """Return the embedding models ``embed`` serves (read-only)."""
        return MappingProxyType(self._embedding_catalog)

    @property
    def feedback_store(self) -> FeedbackStore:
        """Return the store that indexes completed requests and their feedback."""
        return self._feedback_store

    @property
    def spend_ledger(self) -> SpendLedger:
        """Return the spend ledger completions are recorded in (with retained failed writes)."""
        return self._spend_ledger

    @property
    def capability_catalog(self) -> ModelCapabilityCatalog:
        """Return the capability catalog that gates tool-calling and image requests.

        Call ``upsert`` on it to declare ``tools`` or ``vision`` for a custom catalog model.
        """
        return self._capability_catalog

    def supports_tools(self, model: str) -> bool:
        """Return whether ``model`` may serve requests that offer or replay tool calls.

        Args:
            model: Catalog model name.

        Returns:
            ``True`` when the capability catalog lists ``tools`` for the model.
        """
        return TOOL_CAPABILITY in (self._capability_catalog.get(model) or frozenset())

    def allows_dispatch(self, model: str, subject: str, estimated_cost_usd: float) -> bool:
        """Return whether ``model`` would pass the pre-dispatch price and budget checks.

        Read-only twin of the attempt loop's ``_assert_priced`` and
        ``BudgetGuardrail.assert_can_spend``, so a strategy can avoid choosing a
        model the engine would skip.

        Args:
            model: Catalog model name.
            subject: Budget subject (``RouterRequest.user_id``).
            estimated_cost_usd: Estimated cost of the request on ``model``.

        Returns:
            ``False`` when the model has no known price or does not fit the budget.
        """
        if model in self._unpriced_models:
            return False
        return self._budget_guardrail.can_spend(subject, estimated_cost_usd)

    def provider_routable(self, provider: str) -> bool:
        """Return whether the provider's circuit breaker currently allows routing.

        Args:
            provider: Provider name such as ``openai``.

        Returns:
            ``False`` while the provider's circuit is open.
        """
        return self._circuit_breakers.is_available(provider)

    def _strategy_for(self, request: RouterRequest) -> RoutingStrategy:
        """Filter a named pool before ranking so key restrictions never add outside spares."""
        allowed = request.key_limits.allowed_models if request.key_limits else None
        members = resolve_model_group(
            self._settings, request.requested_model, allowed, request.strategy
        )
        if members:
            return FailoverPriorityStrategy(
                self._model_catalog,
                self._circuit_breakers,
                list(members),
                group_name=request.requested_model,
            )
        return self._strategies[request.strategy or self._settings.default_strategy]

    async def complete(self, request: RouterRequest) -> RouterResponse:
        """Route and dispatch a completion request.

        Args:
            request: Router request.

        Returns:
            Router response.

        Raises:
            ProviderRejectedRequestError: If a provider rejects the request itself
                (HTTP 400, 413, or 422); no fallback is attempted.
            ResponseRecordingError: If a provider answered but recording the
                request failed unexpectedly; no fallback is attempted.
            RoutingFailedError: If all provider attempts fail.
        """
        state_machine = RoutingStateMachine()
        started_at = time.perf_counter()
        self._rate_limiter.assert_allowed(request.api_key_id)
        strategy = self._strategy_for(request)
        router_requests_total.labels(
            strategy.strategy_name.value, state_machine.current_state.value
        ).inc()

        signals = self._analyzer.analyze(request)
        state_machine.transition(RequestState.CLASSIFIED)
        priced_at, catalog = self._price_catalog()
        self._warn_if_deprecated(request)
        decision = self._restrict_to_key_models(request, strategy.choose(request, signals))
        state_machine.transition(RequestState.ROUTED)
        self._logger.info(
            "routing_decision",
            request_id=request.request_id,
            model=decision.chosen_model,
            strategy=decision.routing_strategy.value,
            rationale=decision.rationale,
        )
        attempts = self._order_attempts(decision.chosen_model, decision.fallback_chain)
        attempts, base_rationale = self._tool_capable_attempts(
            request, attempts, decision, state_machine
        )
        attempts, base_rationale = self._format_capable_attempts(
            request, attempts, base_rationale, decision, state_machine
        )
        attempts, base_rationale = self._image_capable_attempts(
            request, attempts, base_rationale, decision, state_machine
        )
        attempt_errors: list[Exception] = []

        for attempt_index, model_name in enumerate(attempts):
            candidate = catalog[model_name]
            is_last_attempt = attempt_index == len(attempts) - 1

            # Client-side guardrails (budget cap, open circuit) are not provider
            # faults. Skipping a candidate for these reasons must not record a
            # provider failure or trip its circuit breaker, otherwise repeated
            # budget rejections could open a healthy provider's circuit and
            # degrade unrelated traffic.
            try:
                self._assert_priced(model_name)
                estimated_cost = self._estimated_cost(
                    model_name, candidate, signals, request, priced_at
                )
                self._budget_guardrail.assert_can_spend(request.user_id, estimated_cost)
                self._assert_key_budget(request, model_name, estimated_cost)
                self._circuit_breakers.assert_available(candidate.provider)
            except (BudgetExceededError, CircuitOpenError, UnpricedModelError) as guardrail_error:
                attempt_errors.append(guardrail_error)
                self._logger.warning(
                    "provider_attempt_skipped",
                    request_id=request.request_id,
                    provider=candidate.provider,
                    model=model_name,
                    error=str(guardrail_error),
                )
                if is_last_attempt:
                    state_machine.transition(RequestState.FAILED)
                continue

            attempt_started_at = time.perf_counter()
            try:
                adapter = self._adapter_registry.get(candidate.provider)
                dispatchable_state = state_machine.current_state in {
                    RequestState.ROUTED,
                    RequestState.FALLBACK,
                }
                if dispatchable_state:
                    state_machine.transition(RequestState.DISPATCHED)
                sanitized_messages = self._pii_scrubber.scrub_messages(request.messages)
                tenant_key = self._tenant_inflight_key(request)
                self._inflight_stats.begin(candidate.provider)
                self._inflight_stats.begin_for_tenant(tenant_key, candidate.provider)
                try:
                    provider_response = await asyncio.wait_for(
                        adapter.complete(
                            model_name,
                            sanitized_messages,
                            request.max_tokens,
                            **self._adapter_options(request),
                        ),
                        timeout=self._settings.provider_settings.request_timeout_seconds,
                    )
                finally:
                    self._inflight_stats.finish_for_tenant(tenant_key, candidate.provider)
                    self._inflight_stats.finish(candidate.provider)
            except Exception as exception:
                rejection = self._client_rejection(
                    exception, request, candidate.provider, model_name, state_machine
                )
                if rejection is not None:
                    raise rejection from exception
                attempt_errors.append(exception)
                attempt_latency_ms = (time.perf_counter() - attempt_started_at) * 1000.0
                self._fallback_scoreboard.record_outcome(
                    candidate.provider,
                    False,
                    attempt_latency_ms,
                )
                self._circuit_breakers.record_failure(candidate.provider)
                self._success_stats.observe(candidate.provider, success=False)
                self._provider_error_budget_reset_stats.observe(
                    candidate.provider,
                    success=False,
                )
                self._provider_weight_stats.observe(candidate.provider, success=False)
                region_label = (request.region or "global").strip().lower()
                self._region_failover_hysteresis_stats.record_failure(region_label)
                rate_limited = self._is_rate_limit_error(exception)
                self._rate_limit_stats.observe(
                    candidate.provider,
                    rate_limited=rate_limited,
                )
                if rate_limited:
                    self._retry_after_cooldown.set_cooldown(
                        candidate.provider,
                        self._extract_retry_after_seconds(exception),
                    )
                provider_error_rate.labels(candidate.provider, model_name).inc()
                self._logger.warning(
                    "provider_attempt_failed",
                    request_id=request.request_id,
                    provider=candidate.provider,
                    model=model_name,
                    error=str(exception),
                )
                if not is_last_attempt:
                    if state_machine.current_state is RequestState.DISPATCHED:
                        state_machine.transition(RequestState.FALLBACK)
                    continue
                state_machine.transition(RequestState.FAILED)
            else:
                # The provider answered (and billed): an error from here on is the
                # gateway's, so it must never dispatch a fallback or count against
                # this provider.
                try:
                    return self._respond(
                        request=request,
                        provider_response=self._apply_list_price(
                            model_name,
                            self._with_estimated_usage(
                                request, provider_response, signals, candidate
                            ),
                            candidate,
                            adapter,
                            priced_at,
                        ),
                        strategy=strategy,
                        rationale=self._rationale(base_rationale, model_name, attempt_index),
                        state_machine=state_machine,
                        started_at=started_at,
                        provider=candidate.provider,
                        prompt_tokens_estimate=signals.prompt_tokens_estimate,
                        attempt_started_at=attempt_started_at,
                        domain=signals.domain_tag,
                    )
                except Exception as error:
                    raise self._recording_failure(request, candidate.provider, error) from error

        raise self._request_failure(request, attempt_errors)

    async def complete_stream(
        self,
        request: RouterRequest,
        *,
        on_complete: Callable[[RouterResponse], None] | None = None,
    ) -> AsyncGenerator[tuple[str, str], None]:
        """Route a request and stream provider chunks.

        Args:
            request: Router request.
            on_complete: Optional callback receiving the final ``RouterResponse``
                (usage, cost, latency, rationale) once the provider's answer is
                complete and recorded: before the first chunk when the adapter
                holds the whole answer, otherwise after the last one.

        Yields:
            Pairs of ``(model_name, text_chunk)`` from the selected provider.
            A final ``(model_name, "")`` chunk is not emitted; callers should
            send the SSE terminal frame themselves after the iterator ends.

        Raises:
            ProviderRejectedRequestError: If a provider rejects the request itself
                (HTTP 400, 413, or 422); no fallback is attempted.
            ResponseRecordingError: If the stream finished but recording the
                request failed unexpectedly; no fallback is attempted.
            RoutingFailedError: If all provider attempts fail, or if a provider
                fails after it already streamed text (falling back then would
                splice a second answer onto the partial one).
        """
        state_machine = RoutingStateMachine()
        started_at = time.perf_counter()
        self._rate_limiter.assert_allowed(request.api_key_id)
        strategy = self._strategy_for(request)
        router_requests_total.labels(
            strategy.strategy_name.value, state_machine.current_state.value
        ).inc()

        signals = self._analyzer.analyze(request)
        state_machine.transition(RequestState.CLASSIFIED)
        priced_at, catalog = self._price_catalog()
        self._warn_if_deprecated(request)
        decision = self._restrict_to_key_models(request, strategy.choose(request, signals))
        state_machine.transition(RequestState.ROUTED)
        self._logger.info(
            "routing_decision",
            request_id=request.request_id,
            model=decision.chosen_model,
            strategy=decision.routing_strategy.value,
            rationale=decision.rationale,
        )
        attempts = self._order_attempts(decision.chosen_model, decision.fallback_chain)
        attempts, base_rationale = self._tool_capable_attempts(
            request, attempts, decision, state_machine
        )
        attempts, base_rationale = self._format_capable_attempts(
            request, attempts, base_rationale, decision, state_machine
        )
        attempts, base_rationale = self._image_capable_attempts(
            request, attempts, base_rationale, decision, state_machine
        )
        attempt_errors: list[Exception] = []

        for attempt_index, model_name in enumerate(attempts):
            candidate = catalog[model_name]
            is_last_attempt = attempt_index == len(attempts) - 1

            try:
                self._assert_priced(model_name)
                estimated_cost = self._estimated_cost(
                    model_name, candidate, signals, request, priced_at
                )
                self._budget_guardrail.assert_can_spend(request.user_id, estimated_cost)
                self._assert_key_budget(request, model_name, estimated_cost)
                self._circuit_breakers.assert_available(candidate.provider)
            except (BudgetExceededError, CircuitOpenError, UnpricedModelError) as guardrail_error:
                attempt_errors.append(guardrail_error)
                self._logger.warning(
                    "provider_attempt_skipped",
                    request_id=request.request_id,
                    provider=candidate.provider,
                    model=model_name,
                    error=str(guardrail_error),
                )
                if is_last_attempt:
                    state_machine.transition(RequestState.FAILED)
                continue

            attempt_started_at = time.perf_counter()
            output_started = False
            try:
                adapter = self._adapter_registry.get(candidate.provider)
                dispatchable_state = state_machine.current_state in {
                    RequestState.ROUTED,
                    RequestState.FALLBACK,
                }
                if dispatchable_state:
                    state_machine.transition(RequestState.DISPATCHED)
                sanitized_messages = self._pii_scrubber.scrub_messages(request.messages)
                tenant_key = self._tenant_inflight_key(request)
                self._inflight_stats.begin(candidate.provider)
                self._inflight_stats.begin_for_tenant(tenant_key, candidate.provider)
                assembled = ""
                withheld: list[str] = []
                reported: ProviderResponse | None = None
                try:
                    stream = adapter.stream(
                        model_name,
                        sanitized_messages,
                        request.max_tokens,
                        **self._adapter_options(request),
                    )
                    async for chunk in stream:
                        if isinstance(chunk, ProviderResponse):
                            reported = chunk
                            continue
                        assembled += chunk
                        if reported is not None and not output_started:
                            # The adapter holds the whole answer: bill it before sending it.
                            withheld.append(chunk)
                            continue
                        output_started = output_started or bool(chunk)
                        yield model_name, chunk
                finally:
                    self._inflight_stats.finish_for_tenant(tenant_key, candidate.provider)
                    self._inflight_stats.finish(candidate.provider)
                if reported is not None:
                    # Provider-reported usage, cost, and stop reason for the text sent.
                    provider_response = reported.model_copy(
                        update={"content": assembled, "model": model_name}
                    )
                else:
                    provider_response = ProviderResponse(
                        content=assembled,
                        model=model_name,
                        input_tokens=0,
                        output_tokens=0,
                        cost_usd=0.0,
                        unreported_usage=frozenset({"input", "output"}),
                    )
            except Exception as exception:
                rejection = self._client_rejection(
                    exception, request, candidate.provider, model_name, state_machine
                )
                if rejection is not None:
                    raise rejection from exception
                attempt_errors.append(exception)
                attempt_latency_ms = (time.perf_counter() - attempt_started_at) * 1000.0
                self._fallback_scoreboard.record_outcome(
                    candidate.provider,
                    False,
                    attempt_latency_ms,
                )
                self._circuit_breakers.record_failure(candidate.provider)
                self._success_stats.observe(candidate.provider, success=False)
                self._provider_error_budget_reset_stats.observe(
                    candidate.provider,
                    success=False,
                )
                self._provider_weight_stats.observe(candidate.provider, success=False)
                region_label = (request.region or "global").strip().lower()
                self._region_failover_hysteresis_stats.record_failure(region_label)
                rate_limited = self._is_rate_limit_error(exception)
                self._rate_limit_stats.observe(
                    candidate.provider,
                    rate_limited=rate_limited,
                )
                if rate_limited:
                    self._retry_after_cooldown.set_cooldown(
                        candidate.provider,
                        self._extract_retry_after_seconds(exception),
                    )
                provider_error_rate.labels(candidate.provider, model_name).inc()
                self._logger.warning(
                    "provider_attempt_failed",
                    request_id=request.request_id,
                    provider=candidate.provider,
                    model=model_name,
                    error=str(exception),
                )
                if output_started:
                    # The caller already received this attempt's text; retrying a
                    # fallback would splice a second answer onto the first.
                    if state_machine.current_state is RequestState.DISPATCHED:
                        state_machine.transition(RequestState.FAILED)
                    message = (
                        f"provider {candidate.provider} failed after streaming output began: "
                        f"{exception}"
                    )
                    raise RoutingFailedError(message) from exception
                if not is_last_attempt:
                    if state_machine.current_state is RequestState.DISPATCHED:
                        state_machine.transition(RequestState.FALLBACK)
                    continue
                state_machine.transition(RequestState.FAILED)
            else:
                # The stream finished: as in ``complete``, an error from here on is
                # the gateway's, never this provider's.
                try:
                    router_response = self._respond(
                        request=request,
                        provider_response=self._apply_list_price(
                            model_name,
                            self._with_estimated_usage(
                                request, provider_response, signals, candidate
                            ),
                            candidate,
                            adapter,
                            priced_at,
                        ),
                        strategy=strategy,
                        rationale=self._rationale(base_rationale, model_name, attempt_index),
                        state_machine=state_machine,
                        started_at=started_at,
                        provider=candidate.provider,
                        prompt_tokens_estimate=signals.prompt_tokens_estimate,
                        attempt_started_at=attempt_started_at,
                        domain=signals.domain_tag,
                    )
                except Exception as error:
                    raise self._recording_failure(request, candidate.provider, error) from error
                if on_complete is not None:
                    on_complete(router_response)
                for text in withheld:
                    yield model_name, text
                return

        raise self._request_failure(request, attempt_errors)

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResult:
        """Embed texts with the model the caller named, under the same controls as chat.

        Rate limit, PII scrubbing, budgets, timeout, spend ledger, audit log, and
        cost metrics are those of :meth:`complete`. There is no routing strategy
        and no fallback model: vectors of different models are not comparable, so
        a transient failure is retried on the same model only. Embedding calls
        use their own circuit breaker and do not feed the latency and success
        statistics that chat strategies rank providers by.

        Args:
            request: Embeddings request.

        Returns:
            One vector per text, in input order, with usage and cost.

        Raises:
            ProviderRejectedRequestError: If the provider rejects the request itself.
            InvalidEmbeddingsError: If the provider's vectors do not match the request.
            NoEligibleModelError: If the API key may not use the model.
            ResponseRecordingError: If recording an answered request failed.
            RoutingFailedError: If no attempt succeeded or a budget refused the request.
        """
        model = request.embedding_model
        allowed = request.key_limits.allowed_models if request.key_limits else None
        if allowed is not None and model.model not in allowed:
            raise NoEligibleModelError(f"this API key may not use {model.model}")
        circuit = embedding_circuit(model.provider)
        state_machine = RoutingStateMachine()
        started_at = time.perf_counter()
        self._rate_limiter.assert_allowed(request.api_key_id)
        router_requests_total.labels(EMBEDDINGS_LABEL, state_machine.current_state.value).inc()
        state_machine.transition(RequestState.CLASSIFIED)
        texts = self._pii_scrubber.scrub_texts(request.texts)
        estimated_cost = model.cost(highest_embedding_tokens(model, texts))
        state_machine.transition(RequestState.ROUTED)
        attempt_errors: list[Exception] = []

        for attempt in range(1, self._settings.embedding_max_attempts + 1):
            try:
                self._budget_guardrail.assert_can_spend(request.user_id, estimated_cost)
                self._assert_key_budget(request, model.model, estimated_cost)
                self._circuit_breakers.assert_available(circuit)
            except (BudgetExceededError, CircuitOpenError) as guardrail_error:
                attempt_errors.append(guardrail_error)
                self._logger.warning(
                    "provider_attempt_skipped",
                    request_id=request.request_id,
                    provider=model.provider,
                    model=model.model,
                    error=str(guardrail_error),
                )
                break
            state_machine.transition(RequestState.DISPATCHED)
            try:
                answer = await asyncio.wait_for(
                    self._adapter_registry.get(model.provider).embed(
                        model.model, texts, request.dimensions
                    ),
                    timeout=self._settings.provider_settings.request_timeout_seconds,
                )
            except Exception as exception:
                rejection = self._client_rejection(
                    exception, request, model.provider, model.model, state_machine
                )
                if rejection is not None:
                    raise rejection from exception
                attempt_errors.append(exception)
                self._record_embedding_failure(
                    request,
                    self._error_kind(exception),
                    model_denied=isinstance(exception, ProviderError)
                    and exception.status_code in _MODEL_DENIED_STATUS_CODES,
                )
                if attempt == self._settings.embedding_max_attempts or not is_transient(exception):
                    break
                state_machine.transition(RequestState.FALLBACK)
                await asyncio.sleep(
                    self._settings.embedding_retry_backoff_seconds * 2 ** (attempt - 1)
                )
                continue
            try:
                return await self._respond_embeddings(
                    request, texts, answer, state_machine, attempt, started_at
                )
            except InvalidEmbeddingsError:
                raise
            except Exception as error:
                raise self._recording_failure(request, model.provider, error) from error

        state_machine.transition(RequestState.FAILED)
        raise self._request_failure(request, attempt_errors)

    @staticmethod
    def _error_kind(exception: Exception) -> str:
        """Name an error for the log without its message.

        Encoding and decoding errors carry the whole text or provider answer they
        failed on, so neither ``str`` nor ``repr`` of an exception is safe to log.
        """
        name = type(exception).__name__
        status_code = exception.status_code if isinstance(exception, ProviderError) else None
        return name if status_code is None else f"{name} (HTTP {status_code})"

    def _record_embedding_failure(
        self, request: EmbeddingRequest, error: str, *, model_denied: bool = False
    ) -> None:
        """Log one failed embedding attempt and count it against the provider's embeddings circuit.

        ``model_denied`` keeps it out of the circuit: an account without access to
        one model must not lose the provider's other models.
        """
        model = request.embedding_model
        if not model_denied:
            self._circuit_breakers.record_failure(embedding_circuit(model.provider))
        provider_error_rate.labels(model.provider, model.model).inc()
        self._logger.warning(
            "provider_attempt_failed",
            request_id=request.request_id,
            provider=model.provider,
            model=model.model,
            error=error,
        )

    async def _respond_embeddings(
        self,
        request: EmbeddingRequest,
        texts: Sequence[str],
        answer: ProviderEmbeddings,
        state_machine: RoutingStateMachine,
        attempts: int,
        started_at: float,
    ) -> EmbeddingResult:
        """Record what the provider billed, then return its vectors in input order.

        Spend is settled before the vectors are checked because the provider
        charges for an answer the gateway has to refuse. The check reads every
        number (up to 6.3 million), so it runs in a worker thread.
        """
        model = request.embedding_model
        billed = billed_model(answer.reported_model, model, self._embedding_catalog)
        usage = billed_usage(answer, billed, texts)
        cost_usd = billed.cost(usage.input_tokens)
        self._settle_spend(
            request,
            model.provider,
            ProviderResponse(
                content="",
                model=billed.model,
                input_tokens=usage.input_tokens,
                output_tokens=0,
                cost_usd=cost_usd,
            ),
        )
        failure: InvalidEmbeddingsError | None = None
        vectors: tuple[array[float], ...] = ()
        try:
            if not is_same_model(answer.reported_model, model.model):
                # Only a catalog id is repeated: any other name is unchecked provider text.
                ran = "another model" if billed is model else billed.model
                raise ValueError(f"vectors of {ran}")
            vectors = await asyncio.to_thread(
                ordered_vectors, answer, count=len(texts), dimensions=request.expected_dimensions
            )
        except ValueError as mismatch:
            failure = InvalidEmbeddingsError(
                f"{model.provider} returned {mismatch} for a {model.model} request"
            )
            state_machine.transition(RequestState.FAILED)
            self._record_embedding_failure(request, str(failure))
        else:
            state_machine.transition(RequestState.RESPONDED)
            self._circuit_breakers.record_success(embedding_circuit(model.provider))
        state = state_machine.current_state.value
        latency_ms = (time.perf_counter() - started_at) * 1000.0
        router_requests_total.labels(EMBEDDINGS_LABEL, state).inc()
        router_latency_seconds.labels(EMBEDDINGS_LABEL, model.provider).observe(latency_ms / 1000.0)
        # Counts and a digest only: neither the texts nor their vectors are logged.
        self._write_audit(
            request.request_id,
            lambda: self._audit_log.append_event(
                {
                    "record_type": "embedding",
                    "request_id": request.request_id,
                    "chosen_model": model.model,
                    "billed_model": billed.model,
                    "provider": model.provider,
                    "input_count": len(texts),
                    "input_sha256": texts_digest(texts),
                    "dimensions": request.expected_dimensions,
                    "input_tokens": usage.input_tokens,
                    "usage_estimated": usage.estimated,
                    "token_cost": cost_usd,
                    "attempts": attempts,
                    "latency_ms": latency_ms,
                    "state": state,
                    "api_key_id": request.api_key_id,
                    "tenant_id": request.tenant_id,
                }
            ),
        )
        if failure is not None:
            raise failure
        self._logger.info(
            "embeddings_response",
            request_id=request.request_id,
            model=model.model,
            input_count=len(texts),
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            attempts=attempts,
        )
        return EmbeddingResult(
            request_id=request.request_id,
            model=model.model,
            provider=model.provider,
            vectors=vectors,
            input_tokens=usage.input_tokens,
            usage_estimated=usage.estimated,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            attempts=attempts,
        )

    def _classify_model_prices(self) -> tuple[frozenset[str], frozenset[str]]:
        """Find catalog models that their provider adapter cannot price.

        Adapters keep their own price tables, and ``estimate_cost`` returns 0.0
        for a model missing from one, which would bill catalog-only SKUs
        (fine-tunes, newly released models) at $0. Those models are billed at
        their catalog prices instead (``_apply_list_price``). A model whose
        catalog rates are $0 too has no known price, so it is never dispatched
        (``_assert_priced``). Both cases are logged once per model. Models are
        classified by their static catalog prices, so the result does not
        depend on when the router started.

        Returns:
            ``(catalog_priced, unpriced)`` catalog model names.
        """
        adapters = dict(self._adapter_registry.items())
        catalog_priced: set[str] = set()
        unpriced: set[str] = set()
        for model_name, candidate in self._list_catalog.items():
            adapter = adapters.get(candidate.provider)
            if adapter is None or adapter.has_price(model_name):
                continue
            if candidate.input_cost_per_1k > 0 or candidate.output_cost_per_1k > 0:
                catalog_priced.add(model_name)
                self._logger.info(
                    "model_price_from_catalog",
                    provider=candidate.provider,
                    model=model_name,
                    reason="provider adapter has no price for the model",
                )
            else:
                unpriced.add(model_name)
                self._logger.warning(
                    "model_price_unknown",
                    provider=candidate.provider,
                    model=model_name,
                    reason="no adapter price and $0 catalog prices; the model is not dispatched",
                )
        return frozenset(catalog_priced), frozenset(unpriced)

    def _assert_priced(self, model_name: str) -> None:
        """Refuse to dispatch a model whose spend nothing can price.

        Args:
            model_name: Catalog model about to be attempted.

        Raises:
            UnpricedModelError: If neither its adapter nor the catalog prices it.
        """
        if model_name in self._unpriced_models:
            raise UnpricedModelError(
                f"model {model_name} has no price: its provider adapter does not list it "
                "and its catalog input and output prices are $0"
            )

    def _price_catalog(self) -> tuple[datetime, dict[str, ModelCandidate]]:
        """Fix one request's list prices: those in effect now.

        Routing strategies read the shared catalog, so it is re-priced in place
        before they choose. The request keeps the returned snapshot for its
        budget estimates and billing, so a scheduled change that takes effect
        while it runs (at 00:00 UTC, say) does not change what it is charged.

        Returns:
            The request's pricing instant and the catalog at its prices.
        """
        priced_at = self._clock()
        catalog = catalog_at(self._list_catalog, priced_at)
        self._model_catalog.update(catalog)
        return priced_at, catalog

    def _apply_list_price(
        self,
        model_name: str,
        provider_response: ProviderResponse,
        candidate: ModelCandidate,
        adapter: BaseProviderAdapter,
        priced_at: datetime,
    ) -> ProviderResponse:
        """Bill the list price in effect when the request was routed.

        Args:
            model_name: Catalog model that produced the response.
            provider_response: Normalized provider response.
            candidate: The model's catalog row at the request's prices.
            adapter: Adapter that served the response.
            priced_at: The request's pricing instant (``_price_catalog``).

        Returns:
            The response re-priced from the catalog (long-prompt tier included)
            when the adapter has no price for ``model_name``; re-priced by the
            adapter at ``priced_at`` when the model has a scheduled price change,
            because the adapter priced the response when it arrived; otherwise
            unchanged. Prompt tokens the provider served from its prompt cache
            bill at the cached-input rate where one is known.
        """
        input_tokens = provider_response.input_tokens
        if model_name in self._catalog_priced_models:
            return provider_response.billed(
                candidate.estimate_cost(input_tokens, provider_response.output_tokens),
                candidate.prompt_cache_rates(input_tokens),
            )
        if has_scheduled_price(model_name) or provider_response.unreported_usage:
            return adapter.bill(model_name, provider_response, at=priced_at)
        return provider_response

    def _estimated_cost(
        self,
        model_name: str,
        candidate: ModelCandidate,
        signals: TaskSignals,
        request: RouterRequest,
        priced_at: datetime,
    ) -> float:
        """Return what the request may cost on this model, for the budget checks.

        It assumes no prompt-cache hit. Where the provider stores prompts on its
        own and charges extra for that, it assumes the whole prompt is stored.
        """
        prompt_tokens = signals.prompt_tokens_estimate
        cost_usd = candidate.estimate_cost(prompt_tokens, request.max_tokens)
        adapter = dict(self._adapter_registry.items()).get(candidate.provider)
        if adapter is None or model_name in self._catalog_priced_models:
            return cost_usd
        rates = adapter.prompt_cache_rates(model_name, prompt_tokens, at=priced_at)
        return cost_usd if rates is None else cost_usd + rates.write_premium(prompt_tokens)

    def _with_estimated_usage(
        self,
        request: RouterRequest,
        provider_response: ProviderResponse,
        signals: TaskSignals,
        candidate: ModelCandidate,
    ) -> ProviderResponse:
        """Replace token counts the provider did not report with the router's estimates.

        An estimated prompt is billed without a prompt-cache discount, and never
        counts fewer tokens than the provider did report, its prompt-cache counts
        included when the model accepts a prompt of that size.
        """
        missing = provider_response.unreported_usage
        if not missing:
            return provider_response
        self._logger.warning(
            "provider_usage_estimated",
            request_id=request.request_id,
            model=provider_response.model,
            unreported=sorted(missing),
        )
        updates: dict[str, object] = {}
        if "input" in missing:
            cache = provider_response.prompt_cache
            cache_tokens = cache.cached_tokens + cache.write_tokens
            updates["input_tokens"] = max(
                provider_response.input_tokens,
                signals.prompt_tokens_estimate,
                cache_tokens if cache_tokens <= candidate.input_token_limit else 0,
            )
            updates["prompt_cache"] = PromptCacheUsage()
        if "output" in missing:
            answer = [provider_response.content, provider_response.refusal or ""]
            for call in provider_response.tool_calls:
                answer += (call.function.name, call.function.arguments)
            # Gemini may still have reported its thinking, which the answer does not show.
            updates["output_tokens"] = provider_response.output_tokens + estimate_prompt_tokens(
                "".join(answer)
            )
        return provider_response.model_copy(update=updates)

    @staticmethod
    def _routing_failure(attempt_errors: Sequence[Exception]) -> RoutingFailedError:
        """Return the error for a request that no attempt could serve.

        Candidates refused before dispatch for the budget or for a missing price
        never reached a provider. When those refusals cover every attempt, the
        request fails for that reason: ``BudgetRefusedError`` (HTTP 402) when the
        budget refused at least one priced candidate, else ``UnpricedModelError``
        (HTTP 500). An open circuit or a provider failure means an affordable,
        priced candidate could not be served, which a retry may get past, so the
        request fails with ``RoutingFailedError`` (HTTP 503).

        Args:
            attempt_errors: Why each attempt was skipped or failed, in order.

        Returns:
            The error to raise.
        """
        last_error = attempt_errors[-1] if attempt_errors else None
        budget_refusals = [
            error for error in attempt_errors if isinstance(error, BudgetExceededError)
        ]
        refused_before_dispatch = all(
            isinstance(error, (BudgetExceededError, UnpricedModelError)) for error in attempt_errors
        )
        if attempt_errors and refused_before_dispatch:
            if budget_refusals:
                return BudgetRefusedError(str(budget_refusals[-1]))
            return UnpricedModelError(str(last_error))
        return RoutingFailedError(f"all provider attempts failed: {last_error}")

    def _request_failure(
        self, request: RouterRequest, attempt_errors: Sequence[Exception]
    ) -> RoutingFailedError:
        """Return the request's routing failure and report a key-budget refusal.

        When the request fails with HTTP 402 and the API key's remaining budget
        refused at least one candidate, the key spend listener hears about it
        (``budget.exhausted``).
        """
        failure = self._routing_failure(attempt_errors)
        if (
            self._key_spend_listener is not None
            and request.key_limits is not None
            and isinstance(failure, BudgetRefusedError)
            and any(isinstance(error, KeyBudgetExceededError) for error in attempt_errors)
        ):
            try:
                self._key_spend_listener.key_budget_refused(
                    request.api_key_id, request.request_id, time.time()
                )
            except Exception as error:  # a listener never changes the outcome
                self._logger.warning(
                    "key_spend_listener_failed", request_id=request.request_id, error=str(error)
                )
        return failure

    def _respond(
        self,
        request: RouterRequest,
        provider_response: ProviderResponse,
        strategy: RoutingStrategy,
        rationale: str,
        state_machine: RoutingStateMachine,
        started_at: float,
        provider: str,
        prompt_tokens_estimate: int,
        attempt_started_at: float | None = None,
        domain: DomainTag | None = None,
    ) -> RouterResponse:
        """Build the router response and persist observability side effects."""
        self._circuit_breakers.record_success(provider)
        self._success_stats.observe(provider, success=True)
        self._provider_error_budget_reset_stats.observe(provider, success=True)
        self._provider_weight_stats.observe(provider, success=True)
        self._rate_limit_stats.observe(provider, rate_limited=False)
        self._retry_after_cooldown.clear(provider)
        state_machine.transition(RequestState.RESPONDED)
        latency_ms = (time.perf_counter() - started_at) * 1000.0
        latency_seconds = latency_ms / 1000.0
        scoreboard_latency_ms = (
            (time.perf_counter() - attempt_started_at) * 1000.0
            if attempt_started_at is not None
            else latency_ms
        )
        self._fallback_scoreboard.record_outcome(provider, True, scoreboard_latency_ms)
        self._latency_stats.observe(provider, latency_ms)
        self._latency_slope_stats.observe(provider, latency_ms)
        self._settle_spend(request, provider, provider_response)
        self._token_rpm_window.record(provider, prompt_tokens_estimate)
        region_label = (request.region or "global").strip().lower()
        self._region_failover_hysteresis_stats.record_success(region_label)
        total_tokens = provider_response.input_tokens + provider_response.output_tokens
        if total_tokens > 0:
            # Strategies compare this mean with estimates that assume no prompt-cache
            # hit, so discounts must not make the next ordinary request look like a spike.
            full_cost_usd = provider_response.cost_usd + provider_response.prompt_cache_savings_usd
            self._cost_anomaly_stats.observe((full_cost_usd / total_tokens) * 1000.0)
        router_latency_seconds.labels(strategy.strategy_name.value, provider).observe(
            latency_seconds
        )
        router_requests_total.labels(
            strategy.strategy_name.value, state_machine.current_state.value
        ).inc()
        response = RouterResponse(
            content=provider_response.content,
            model_used=provider_response.model,
            routing_strategy=strategy.strategy_name,
            latency_ms=latency_ms,
            input_tokens=provider_response.input_tokens,
            output_tokens=provider_response.output_tokens,
            cost_usd=provider_response.cost_usd,
            rationale=rationale,
            request_id=request.request_id,
            finish_reason=provider_response.finish_reason,
            tool_calls=provider_response.tool_calls,
            refusal=provider_response.refusal,
            prompt_cache=provider_response.prompt_cache,
        )
        cache = provider_response.prompt_cache
        used_cache = cache.cached_tokens > 0 or cache.write_tokens > 0
        tool_call_names = (
            [call.function.name for call in provider_response.tool_calls]
            if request.uses_tools
            else None
        )
        audit_record = AuditRecord(
            request_id=request.request_id,
            chosen_model=provider_response.model,
            provider=provider,
            routing_strategy=strategy.strategy_name,
            rationale=rationale,
            latency_ms=latency_ms,
            token_cost=provider_response.cost_usd,
            input_tokens=provider_response.input_tokens,
            output_tokens=provider_response.output_tokens,
            state=state_machine.current_state.value,
            api_key_id=request.api_key_id,
            tenant_id=request.tenant_id,
            domain=domain,
            tool_count=len(request.tool_config.tools) if request.tool_config else None,
            tool_call_names=tool_call_names,
            images=[image.audit_fields() for image in request.images] or None,
            prompt_id=request.prompt_id,
            prompt_version=request.prompt_version,
            prompt_digest=request.prompt_digest,
            cached_tokens=cache.cached_tokens if used_cache else None,
            cache_write_tokens=cache.write_tokens if used_cache else None,
            prompt_cache_savings_usd=(
                provider_response.prompt_cache_savings_usd if used_cache else None
            ),
            usage_estimated=True if provider_response.unreported_usage else None,
        )
        self._append_audit(audit_record)
        self._register_for_feedback(audit_record)
        # Tool arguments and results never reach logs or the audit trail: names and counts only.
        tool_fields: dict[str, object] = (
            {"tools_offered": audit_record.tool_count, "tool_calls": tool_call_names}
            if tool_call_names is not None
            else {}
        )
        self._logger.info(
            "routing_response",
            request_id=request.request_id,
            model=response.model_used,
            latency_ms=response.latency_ms,
            cost_usd=response.cost_usd,
            **tool_fields,
        )
        return response

    def _settle_spend(
        self, request: RouterRequest, provider: str, provider_response: ProviderResponse
    ) -> None:
        """Count an answered request's cost in every budget, spend window, ledger, and metric."""
        cost_usd = provider_response.cost_usd
        self._budget_guardrail.record_spend(request.user_id, cost_usd)
        ledger_record = self._record_ledger_spend(request, provider, provider_response)
        self._notify_key_spend(request, ledger_record)
        self._tenant_budget_cascade_stats.record_spend(
            TenantBudgetCascadeStrategy._tenant_key(request), cost_usd
        )
        self._family_spend_window.record(provider, cost_usd)
        self._provider_hourly_spend_window.record(provider, cost_usd)
        router_cost_usd_total.labels(provider, provider_response.model).inc(cost_usd)
        if cached_tokens := provider_response.prompt_cache.cached_tokens:
            provider_cached_tokens_total.labels(provider, provider_response.model).inc(
                cached_tokens
            )

    def _record_ledger_spend(
        self, request: RouterRequest, provider: str, provider_response: ProviderResponse
    ) -> SpendRecord | None:
        """Persist a completion's spend in the durable spend ledger.

        A failing ledger (SQLite ``database is locked``, a full or read-only
        disk) never fails the request: the provider already answered and billed
        it, and the budget guardrail has counted the spend. Failing the request
        would only make the client retry, and pay, again. The warning carries
        the fields needed to reconcile the ledger.

        Returns:
            The written record, or ``None`` when the write failed.
        """
        try:
            return self._spend_ledger.record(
                request_id=request.request_id,
                tenant=request.user_id,
                provider=provider,
                model=provider_response.model,
                cost_usd=provider_response.cost_usd,
                input_tokens=provider_response.input_tokens,
                output_tokens=provider_response.output_tokens,
                api_key_id=request.api_key_id,
                cached_tokens=provider_response.prompt_cache.cached_tokens,
                cache_write_tokens=provider_response.prompt_cache.write_tokens,
                prompt_cache_savings_usd=provider_response.prompt_cache_savings_usd,
                # A virtual key's budget reads the ledger: keep a failed row for retry.
                retain_on_failure=request.key_limits is not None,
            )
        except (sqlite3.Error, OSError) as error:
            self._logger.warning(
                "spend_ledger_write_failed",
                request_id=request.request_id,
                tenant=request.user_id,
                api_key_id=request.api_key_id,
                provider=provider,
                model=provider_response.model,
                cost_usd=provider_response.cost_usd,
                input_tokens=provider_response.input_tokens,
                output_tokens=provider_response.output_tokens,
                cached_tokens=provider_response.prompt_cache.cached_tokens,
                cache_write_tokens=provider_response.prompt_cache.write_tokens,
                prompt_cache_savings_usd=provider_response.prompt_cache_savings_usd,
                error=str(error),
            )
            return None

    def _notify_key_spend(self, request: RouterRequest, record: SpendRecord | None) -> None:
        """Tell the key spend listener that a virtual key's spend settled.

        Only requests admitted with a virtual key (``key_limits``) whose ledger
        row was written are reported, with that row's timestamp; a row whose
        write failed is evaluated once it lands (by the key's next settlement or
        the alert reconciliation). A failing listener is logged and never fails
        the answered request.
        """
        if self._key_spend_listener is None or request.key_limits is None or record is None:
            return
        try:
            self._key_spend_listener.key_spend_settled(
                request.api_key_id, request.request_id, record.recorded_at
            )
        except Exception as error:  # a listener never changes the outcome
            self._logger.warning(
                "key_spend_listener_failed", request_id=request.request_id, error=str(error)
            )

    def _append_audit(self, record: AuditRecord) -> None:
        """Append a completed request's audit record."""
        self._write_audit(record.request_id, lambda: self._audit_log.append(record))

    def _write_audit(self, request_id: str, write: Callable[[], None]) -> None:
        """Run one audit log write.

        A failing audit log (a full or read-only disk) never fails the request,
        for the same reason as :meth:`_record_ledger_spend`; the warning names
        the request whose audit line is missing.
        """
        try:
            write()
        except OSError as error:
            self._logger.warning("audit_log_write_failed", request_id=request_id, error=str(error))

    def _register_for_feedback(self, record: AuditRecord) -> None:
        """Make a completed request addressable by ``POST /v1/feedback``.

        A failing feedback store never fails the request: the provider already
        answered (and billed) it. Feedback for this request then returns 404.
        """
        try:
            self._feedback_store.register_request(record)
        except (sqlite3.Error, OSError) as error:
            self._logger.warning(
                "feedback_index_failed", request_id=record.request_id, error=str(error)
            )

    def _recording_failure(
        self, request: RouterRequest, provider: str, error: Exception
    ) -> ResponseRecordingError:
        """Log an unexpected error recording an answered request; return the error to raise.

        The client-facing message names the request but not the internal error,
        which only goes to the gateway log.
        """
        self._logger.error(
            "response_recording_failed",
            request_id=request.request_id,
            provider=provider,
            error=repr(error),
        )
        return ResponseRecordingError(
            f"provider {provider} answered the request, but nexus failed to record it "
            f"(request id {request.request_id}); see the gateway logs"
        )

    def _client_rejection(
        self,
        exception: Exception,
        request: RouterRequest,
        provider: str,
        model_name: str,
        state_machine: RoutingStateMachine,
    ) -> ProviderRejectedRequestError | None:
        """Return the error to raise when a provider rejected the request itself.

        HTTP 400, 413, and 422 describe the request, not provider health. Counting
        them as provider failures would let a few malformed requests from one
        client open every provider's circuit breaker and fail all other traffic,
        and retrying them on fallback providers would only repeat the rejection.
        They are logged, but no circuit-breaker, success-rate, scoreboard, or
        error-rate signal is recorded and the fallback chain stops.

        Args:
            exception: Failure raised by the provider attempt.
            request: Router request.
            provider: Provider that answered.
            model_name: Model that was attempted.
            state_machine: Request lifecycle state machine.

        Returns:
            The rejection to raise, or ``None`` when the failure is a provider fault.
        """
        status_code = exception.status_code if isinstance(exception, ProviderError) else None
        if status_code is None or status_code not in _CLIENT_ERROR_STATUS_CODES:
            return None
        if state_machine.current_state is RequestState.DISPATCHED:
            state_machine.transition(RequestState.FAILED)
        self._logger.warning(
            "provider_request_rejected",
            request_id=request.request_id,
            provider=provider,
            model=model_name,
            status_code=status_code,
            error=str(exception),
        )
        return ProviderRejectedRequestError(
            f"provider {provider} rejected the request (HTTP {status_code}): {exception}",
            status_code=status_code,
        )

    def _restrict_to_key_models(
        self, request: RouterRequest, decision: RoutingDecision
    ) -> RoutingDecision:
        """Keep a decision on the models the request's API key may use.

        Strategies rank the whole catalog. When the key has a model allowlist,
        disallowed models leave the chosen model and fallback chain; the key's
        other catalog models, best quality prior first, take their places, so
        the request keeps as many attempts as before and never reaches a
        disallowed model. Models that lack the tool calling, response format, or
        image input the request needs do not use up those attempts.

        Args:
            request: Router request carrying the key's limits.
            decision: The strategy's decision.

        Returns:
            The decision to dispatch.

        Raises:
            NoEligibleModelError: When none of the key's models is in the catalog.
        """
        limits = request.key_limits
        if limits is None or limits.allowed_models is None:
            return decision
        allowed = limits.allowed_models
        ranked = [decision.chosen_model, *decision.fallback_chain]
        kept = [model for model in ranked if model in allowed]
        if len(kept) == len(ranked):
            return decision
        spare = sorted(
            (model for model in self._model_catalog if model in allowed and model not in kept),
            key=lambda model: self._model_catalog[model].quality_score,
            reverse=True,
        )
        chain = self._serving_first(request, [*kept, *spare])[: len(ranked)]
        if not chain:
            raise NoEligibleModelError(
                "none of the models this API key may use is in the gateway's model catalog"
            )
        chosen = chain[0]
        rationale = decision.rationale
        if chosen != decision.chosen_model:
            reason = (
                "cannot serve this request"
                if decision.chosen_model in allowed
                else "is not allowed for this API key"
            )
            rationale = f"{rationale}; {decision.chosen_model} {reason}, so routed to {chosen}"
        return decision.model_copy(
            update={
                "chosen_model": chosen,
                "provider": self._model_catalog[chosen].provider,
                "fallback_chain": chain[1:],
                "rationale": rationale,
            }
        )

    @staticmethod
    def _assert_key_budget(request: RouterRequest, model_name: str, estimated_cost: float) -> None:
        """Refuse a candidate whose estimated cost exceeds the API key's remaining budget.

        Args:
            request: Router request carrying the key's limits.
            model_name: Candidate model.
            estimated_cost: The candidate's estimated cost for the request.

        Raises:
            BudgetExceededError: When the estimate does not fit; like the budget
                guardrail's refusal, it skips the candidate before dispatch.
        """
        limits = request.key_limits
        if limits is None or limits.remaining_budget_usd is None:
            return
        remaining = limits.remaining_budget_usd
        if estimated_cost > remaining + _KEY_BUDGET_EPSILON_USD:
            raise KeyBudgetExceededError(
                f"API key budget exceeded for {request.api_key_id}: {model_name} is estimated "
                f"at ${estimated_cost:.6f} and ${max(remaining, 0.0):.6f} is left in the "
                "budget window"
            )

    def _tool_capable_attempts(
        self,
        request: RouterRequest,
        attempts: list[str],
        decision: RoutingDecision,
        state_machine: RoutingStateMachine,
    ) -> tuple[list[str], str]:
        """Keep only tool-capable attempts for a request that offers or replays tools.

        The strategy's order is kept; models without the ``tools`` capability are
        skipped and named in the rationale. Models outside the routing decision
        are never added, so strategies that restrict providers or regions keep
        their guarantees.

        Args:
            request: Router request.
            attempts: Ordered attempt list (chosen model, then fallbacks).
            decision: Strategy decision the attempts came from.
            state_machine: Request lifecycle state machine.

        Returns:
            The attempts to make and the rationale to report.

        Raises:
            ToolCallingUnsupportedError: If no attempt supports tool calling.
        """
        if not request.uses_tools:
            return attempts, decision.rationale
        capable = [model for model in attempts if self.supports_tools(model)]
        skipped = [model for model in attempts if model not in capable]
        if not capable:
            state_machine.transition(RequestState.FAILED)
            self._logger.warning(
                "tool_calling_unsupported",
                request_id=request.request_id,
                strategy=decision.routing_strategy.value,
                models=attempts,
            )
            raise ToolCallingUnsupportedError(
                "no model in the routing decision supports tool calling: "
                f"{decision.routing_strategy.value} chose {', '.join(attempts)}, and the "
                f"capability catalog lists '{TOOL_CAPABILITY}' for none of them"
            )
        rationale = decision.rationale
        if skipped:
            rationale += f"; tool calling skipped {', '.join(skipped)} (no tools capability)"
        return capable, rationale

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether ``model``'s adapter can request ``format_type`` output.

        Args:
            model: Catalog model name.
            format_type: ``json_object`` or ``json_schema``.

        Returns:
            ``False`` too when no adapter is registered for the model's provider,
            or when a subclass inherited the declaration but overrides ``complete``
            or ``stream`` without a ``response_format`` argument.
        """
        try:
            adapter = self._adapter_registry.get(self._model_catalog[model].provider)
        except KeyError:
            return False
        return adapter.supports_response_format(model, format_type) and all(
            _accepts_response_format(method) for method in (adapter.complete, adapter.stream)
        )

    def _format_capable_attempts(
        self,
        request: RouterRequest,
        attempts: list[str],
        rationale: str,
        decision: RoutingDecision,
        state_machine: RoutingStateMachine,
    ) -> tuple[list[str], str]:
        """Keep only attempts whose provider offers the requested ``response_format``.

        Works like :meth:`_tool_capable_attempts`: the strategy's order is kept,
        skipped models are named in the rationale, and no model is added.

        Args:
            request: Router request.
            attempts: Ordered attempt list, already filtered for tool calling.
            rationale: Rationale so far.
            decision: Strategy decision the attempts came from.
            state_machine: Request lifecycle state machine.

        Returns:
            The attempts to make and the rationale to report.

        Raises:
            ResponseFormatUnsupportedError: If no attempt offers the format.
        """
        if request.response_format is None:
            return attempts, rationale
        format_type = request.response_format.type
        capable = [model for model in attempts if self.supports_response_format(model, format_type)]
        skipped = [model for model in attempts if model not in capable]
        if not capable:
            state_machine.transition(RequestState.FAILED)
            self._logger.warning(
                "response_format_unsupported",
                request_id=request.request_id,
                strategy=decision.routing_strategy.value,
                response_format=format_type,
                models=attempts,
            )
            raise ResponseFormatUnsupportedError(
                f"no model in the routing decision supports response_format type '{format_type}' "
                f"({decision.routing_strategy.value} chose {', '.join(attempts)})"
            )
        if skipped:
            rationale += f"; response_format {format_type} skipped {', '.join(skipped)}"
        return capable, rationale

    def supports_image_input(self, model: str, mime_types: Collection[str]) -> bool:
        """Return whether ``model`` can serve a request with images of ``mime_types``.

        Args:
            model: Catalog model name.
            mime_types: Media types such as ``image/png``.

        Returns:
            ``True`` when the capability catalog lists ``vision`` for the model and
            its adapter sends every type.
        """
        if VISION_CAPABILITY not in (self._capability_catalog.get(model) or frozenset()):
            return False
        try:
            adapter = self._adapter_registry.get(self._model_catalog[model].provider)
        except KeyError:
            return False
        return all(adapter.supports_image_input(model, mime_type) for mime_type in mime_types)

    def _serving_first(self, request: RouterRequest, models: Sequence[str]) -> list[str]:
        """Put the models that support what the request needs first, keeping their order.

        A key's allowlist can hold more models than a request gets attempts. Ordering
        before the list is cut keeps a model that offers the request's tools, response
        format, and image types from being cut in favour of one that does not.

        Args:
            request: Router request.
            models: Ordered candidates.

        Returns:
            The candidates, unchanged for a plain text request.
        """
        mime_types = {image.mime_type for image in request.images}
        output = request.response_format

        def cannot_serve(model: str) -> bool:
            return not (
                (not mime_types or self.supports_image_input(model, mime_types))
                and (not request.uses_tools or self.supports_tools(model))
                and (output is None or self.supports_response_format(model, output.type))
            )

        return sorted(models, key=cannot_serve)

    def _image_capable_attempts(
        self,
        request: RouterRequest,
        attempts: list[str],
        rationale: str,
        decision: RoutingDecision,
        state_machine: RoutingStateMachine,
    ) -> tuple[list[str], str]:
        """Keep only attempts that can read the request's images.

        Works like :meth:`_format_capable_attempts`.

        Args:
            request: Router request.
            attempts: Ordered attempt list, already filtered for tools and format.
            rationale: Rationale so far.
            decision: Strategy decision the attempts came from.
            state_machine: Request lifecycle state machine.

        Returns:
            The attempts to make and the rationale to report.

        Raises:
            ImageInputUnsupportedError: If no attempt can read the images.
        """
        mime_types = sorted({image.mime_type for image in request.images})
        if not mime_types:
            return attempts, rationale
        capable = [model for model in attempts if self.supports_image_input(model, mime_types)]
        skipped = [model for model in attempts if model not in capable]
        if not capable:
            state_machine.transition(RequestState.FAILED)
            self._logger.warning(
                "image_input_unsupported",
                request_id=request.request_id,
                strategy=decision.routing_strategy.value,
                mime_types=mime_types,
                models=attempts,
            )
            raise ImageInputUnsupportedError(
                f"no model in the routing decision accepts {', '.join(mime_types)} input "
                f"({decision.routing_strategy.value} chose {', '.join(attempts)})"
            )
        if skipped:
            rationale += f"; image input skipped {', '.join(skipped)}"
        return capable, rationale

    @staticmethod
    def _adapter_options(request: RouterRequest) -> dict[str, Any]:
        """Return the adapter keyword arguments that carry tools and the response format.

        Requests without them pass none, so adapters written before either
        feature keep working for them.
        """
        options: dict[str, Any] = {}
        if request.tool_config is not None:
            options["tool_config"] = request.tool_config
        if request.response_format is not None:
            options["response_format"] = request.response_format
        return options

    def _order_attempts(self, chosen_model: str, fallback_chain: Sequence[str]) -> list[str]:
        """Keep the strategy primary model, reorder fallbacks by provider health.

        Uses ``ProviderFallbackScoreboard.rank()`` so healthier providers are
        tried earlier in the fallback chain. Unknown providers keep their
        relative input order after known scored providers.
        """
        if not fallback_chain:
            return [chosen_model]
        provider_order: list[str] = []
        models_by_provider: dict[str, list[str]] = {}
        for model_name in fallback_chain:
            provider = self._model_catalog[model_name].provider
            if provider not in models_by_provider:
                provider_order.append(provider)
                models_by_provider[provider] = []
            models_by_provider[provider].append(model_name)
        ranked_providers = self._fallback_scoreboard.rank(provider_order)
        ordered_fallbacks = [
            model_name
            for provider in ranked_providers
            for model_name in models_by_provider[provider]
        ]
        return [chosen_model, *ordered_fallbacks]

    @staticmethod
    def _tenant_inflight_key(request: RouterRequest) -> str:
        """Resolve the tenant/session key used for tenant-scoped InflightStats."""
        metadata = request.metadata
        for key in ("tenant_id", "user_id", "sticky_key"):
            value = metadata.get(key)
            if value is not None and str(value).strip():
                return str(value)
        if request.user_id != "anonymous":
            return request.user_id
        return request.session_id

    @staticmethod
    def _rationale(base_rationale: str, model_name: str, attempt_index: int) -> str:
        """Return rationale with fallback context.

        Args:
            base_rationale: Original strategy rationale.
            model_name: Model that produced the response.
            attempt_index: Attempt index in the fallback chain.

        Returns:
            Rationale text.
        """
        if attempt_index == 0:
            return base_rationale
        return f"{base_rationale}; fallback attempt {attempt_index} succeeded with {model_name}"

    @staticmethod
    def _extract_retry_after_seconds(exception: Exception) -> float | None:
        """Parse a numeric Retry-After wait from a provider exception when present."""
        candidates: list[object] = [
            getattr(exception, "retry_after", None),
            getattr(exception, "retry_after_seconds", None),
        ]
        headers = getattr(exception, "headers", None)
        if isinstance(headers, Mapping):
            candidates.append(headers.get("Retry-After") or headers.get("retry-after"))
        response = getattr(exception, "response", None)
        response_headers = getattr(response, "headers", None)
        if isinstance(response_headers, Mapping):
            candidates.append(
                response_headers.get("Retry-After") or response_headers.get("retry-after")
            )
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                return max(0.0, float(str(candidate)))
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _is_rate_limit_error(exception: Exception) -> bool:
        """Return whether a provider error carries a 429/rate-limit signal."""
        status_candidates: list[object] = [
            getattr(exception, "status_code", None),
            getattr(exception, "status", None),
            getattr(getattr(exception, "response", None), "status_code", None),
        ]
        if 429 in status_candidates or "429" in {str(status) for status in status_candidates}:
            return True

        message = str(exception).lower()
        return any(
            marker in message
            for marker in (
                "rate limit",
                "rate-limit",
                "rate_limit",
                "too many requests",
                "http 429",
                "status 429",
            )
        )
