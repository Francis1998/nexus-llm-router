"""Runtime configuration for Nexus LLM Router."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictInt,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from router.feedback import DEFAULT_FEEDBACK_WINDOW_SECONDS, METRIC_PATTERN
from router.model_ids import (
    ANTHROPIC_FAST_MODEL,
    ANTHROPIC_SAFETY_MODEL,
    GEMINI_FLASH_MODEL,
    GEMINI_FRONTIER_MODEL,
    GEMINI_PRO_MODEL,
    GPT6_LONG_PROMPT_THRESHOLD_TOKENS,
    GPT6_MAX_INPUT_TOKENS,
    HAIKU_5_5_LONG_PROMPT_THRESHOLD_TOKENS,
    MOONSHOT_BALANCED_MODEL,
    OPENAI_BALANCED_MODEL,
    OPENAI_EVERYDAY_MODEL,
    OPENAI_FRONTIER_MODEL,
)
from router.schemas import DomainTag, LongPromptPricing, ModelCandidate, RoutingStrategyName
from safety.alert_webhooks import MAX_WEBHOOK_URLS, check_webhook_url, parse_webhook_secret
from safety.virtual_keys import DEFAULT_ALERT_THRESHOLDS, check_alert_thresholds

# Admin and hashing secrets shorter than this are refused (``openssl rand -hex 32`` gives 64).
MASTER_KEY_MIN_LENGTH = 16
KEY_HASH_PEPPER_MIN_LENGTH = 16
MESSAGES_MODEL_MAP_MAX_ENTRIES = 64
MODEL_GROUP_PREFIX = "group:"
GroupName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
# FailoverPriorityStrategy has room for a primary and three fallbacks.
GroupMembers = Annotated[list[str], Field(min_length=1, max_length=4)]


class ProviderSettings(BaseSettings):
    """Provider API settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    google_api_key: str | None = None
    moonshot_api_key: str | None = None
    moonshot_base_url: str = "https://api.moonshot.ai/v1"
    request_timeout_seconds: float = 30.0


class RouterSettings(BaseSettings):
    """Application settings loaded from environment variables."""

    # The master key and hashing pepper are secrets: keep rejected values out of errors.
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="NEXUS_", extra="ignore", hide_input_in_errors=True
    )

    app_name: str = "nexus-llm-router"
    environment: str = "development"
    default_strategy: RoutingStrategyName = RoutingStrategyName.RULE_BASED
    audit_log_path: str = "migrations/audit-log.jsonl"
    provider_settings: ProviderSettings = Field(default_factory=ProviderSettings)
    budget_cap_usd: float = 25.0
    rate_limit_capacity: int = 120
    rate_limit_refill_per_second: float = 2.0
    enable_pii_scrubbing: bool = False
    ab_model_a: str = OPENAI_BALANCED_MODEL
    ab_model_b: str = ANTHROPIC_FAST_MODEL
    ab_model_a_weight: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5
    quality_floor: Annotated[float, Field(ge=0.0, le=1.0)] = 0.72
    blend_quality_weight: Annotated[float, Field(ge=0.0)] = 0.5
    blend_cost_weight: Annotated[float, Field(ge=0.0)] = 0.3
    blend_latency_weight: Annotated[float, Field(ge=0.0)] = 0.2
    request_cost_ceiling_usd: Annotated[float, Field(ge=0.0)] = 0.05
    provider_family_cost_ceiling_usd: Annotated[float, Field(ge=0.0)] = 0.05
    soft_family_budget_usd: Annotated[float, Field(ge=0.0)] = 5.0
    soft_family_budget_window_seconds: Annotated[float, Field(gt=0.0)] = 3600.0
    canary_stable_model: str = OPENAI_BALANCED_MODEL
    canary_model: str = OPENAI_FRONTIER_MODEL
    canary_weight: Annotated[float, Field(ge=0.0, le=1.0)] = 0.1
    latency_sla_ms: Annotated[float, Field(ge=0.0)] = 750.0
    epsilon: Annotated[float, Field(ge=0.0, le=1.0)] = 0.1
    adaptive_exploration_base: Annotated[float, Field(ge=0.0, le=1.0)] = 0.2
    adaptive_exploration_min: Annotated[float, Field(ge=0.0, le=1.0)] = 0.02
    availability_slo: Annotated[float, Field(ge=0.0, le=1.0)] = 0.99
    health_blend_success_weight: Annotated[float, Field(ge=0.0)] = 0.35
    health_blend_latency_weight: Annotated[float, Field(ge=0.0)] = 0.25
    health_blend_quality_weight: Annotated[float, Field(ge=0.0)] = 0.25
    health_blend_cost_weight: Annotated[float, Field(ge=0.0)] = 0.15
    hcl_health_weight: Annotated[float, Field(ge=0.0)] = 0.4
    hcl_cost_weight: Annotated[float, Field(ge=0.0)] = 0.3
    hcl_latency_weight: Annotated[float, Field(ge=0.0)] = 0.3
    prompt_prefix_cache_min_chars: Annotated[int, Field(ge=1)] = 512
    concurrency_cap: Annotated[int, Field(ge=1)] = 8
    token_bucket_capacity: Annotated[int, Field(ge=1)] = 10
    token_bucket_refill_per_sec: Annotated[float, Field(gt=0.0)] = 1.0
    tier_frontier_rpm: Annotated[int, Field(ge=1)] = 30
    tier_mid_rpm: Annotated[int, Field(ge=1)] = 60
    tier_economy_rpm: Annotated[int, Field(ge=1)] = 120
    failover_priority: list[str] = Field(
        default_factory=lambda: [
            OPENAI_FRONTIER_MODEL,
            ANTHROPIC_SAFETY_MODEL,
            GEMINI_PRO_MODEL,
            MOONSHOT_BALANCED_MODEL,
        ]
    )
    sticky_region_failover_preferences: list[str] = Field(
        default_factory=lambda: ["eu", "us", "cn", "global"]
    )
    latency_slo_ms: Annotated[float, Field(ge=0.0)] = 2000.0
    shadow_traffic_percent: Annotated[float, Field(ge=0.0, le=100.0)] = 5.0
    canary_cost_blend_percent: Annotated[float, Field(ge=0.0, le=100.0)] = 10.0
    token_cost_anomaly_ratio: Annotated[float, Field(gt=0.0)] = 2.0
    latency_hedge_ms: Annotated[float, Field(ge=0.0)] = 500.0
    prompt_length_tier_tokens: Annotated[int, Field(ge=1)] = 8000
    retry_budget_default: Annotated[int, Field(ge=0)] = 3
    cache_hit_sticky_min_chars: Annotated[int, Field(ge=1)] = 64
    embedding_cache_namespace_prefix: str = "embed"
    embedding_max_attempts: Annotated[int, Field(ge=1, le=5)] = 2
    embedding_retry_backoff_seconds: Annotated[float, Field(ge=0.0, le=30.0)] = 0.5
    circuit_half_open_probe_budget: Annotated[int, Field(ge=1)] = 2
    semantic_cache_ttl_seconds: Annotated[float, Field(ge=0.0)] = 300.0
    provider_spend_soft_usd: Annotated[float, Field(ge=0.0)] = 10.0
    carbon_aware_max_intensity: Annotated[float, Field(ge=0.0)] = 400.0
    tenant_concurrency_lease: Annotated[int, Field(ge=1)] = 8
    provider_error_budget_rate: Annotated[float, Field(ge=0.0, le=1.0)] = 0.15
    region_latency_p99_ms: Annotated[float, Field(ge=0.0)] = 3000.0
    sticky_canary_cost_percent: Annotated[float, Field(ge=0.0, le=100.0)] = 10.0
    queue_depth_soft_cap: Annotated[int, Field(ge=1)] = 4
    provider_quota_lookback: Annotated[int, Field(ge=1)] = 100
    adaptive_timeout_hedge_ratio: Annotated[float, Field(ge=1.0)] = 1.5
    token_bucket_tenant_rate: Annotated[float, Field(gt=0.0)] = 5.0
    region_carbon_blend_weight: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5
    provider_weight_decay_factor: Annotated[float, Field(gt=0.0, le=1.0)] = 0.5
    provider_weight_recover: Annotated[float, Field(ge=0.0)] = 0.1
    retry_after_default_seconds: Annotated[float, Field(ge=0.0)] = 30.0
    latency_slope_window: Annotated[int, Field(ge=2)] = 10
    latency_slope_threshold_ms: Annotated[float, Field(ge=0.0)] = 25.0

    provider_hourly_cost_ceiling_usd: Annotated[float, Field(ge=0.0)] = 5.0
    token_rpm_ceiling: Annotated[int, Field(ge=1)] = 100_000
    provider_circuit_probe_budget: Annotated[int, Field(ge=1)] = 1
    carbon_latency_latency_weight: Annotated[float, Field(ge=0.0)] = 0.5
    adaptive_concurrency_base_cap: Annotated[int, Field(ge=1)] = 8
    adaptive_concurrency_min_cap: Annotated[int, Field(ge=1)] = 1
    adaptive_concurrency_latency_ms: Annotated[float, Field(gt=0.0)] = 2000.0
    provider_token_fair_share_ceiling: Annotated[int, Field(ge=1)] = 100_000
    region_failover_hysteresis_successes: Annotated[int, Field(ge=1)] = 3
    carbon_latency_carbon_weight: Annotated[float, Field(ge=0.0)] = 0.5
    tenant_budget_cascade_soft: Annotated[float, Field(ge=0.0)] = 10.0
    provider_error_budget_reset_fraction: Annotated[float, Field(ge=0.0, le=1.0)] = 0.15
    provider_error_budget_reset_seconds: Annotated[float, Field(gt=0.0)] = 60.0
    sticky_region_warmup_requests: Annotated[int, Field(ge=1)] = 3
    tenant_budget_cascade_hard: Annotated[float, Field(gt=0.0)] = 12.5
    tenant_quota_burst_soft: Annotated[int, Field(ge=1)] = 60
    tenant_quota_burst_hard: Annotated[int, Field(ge=1)] = 75
    tenant_quota_burst_window_seconds: Annotated[float, Field(gt=0.0)] = 60.0
    provider_tail_latency_hedge_ms: Annotated[float, Field(ge=0.0)] = 1500.0
    sticky_session_migrate_success_threshold: Annotated[float, Field(ge=0.0, le=1.0)] = 0.9
    provider_cold_start_lookback: Annotated[int, Field(ge=1)] = 100
    provider_cold_start_target: Annotated[int, Field(ge=1)] = 5
    tenant_fair_queue_lookback: Annotated[int, Field(ge=1)] = 100
    sticky_region_drain_regions: list[str] = Field(default_factory=list)
    provider_canary_primary_provider: str = "openai"
    provider_canary_shadow_percent: Annotated[float, Field(ge=0.0, le=100.0)] = 5.0
    sticky_model_pin_ttl_seconds: Annotated[float, Field(gt=0.0)] = 300.0
    tenant_priority_high_tenants: list[str] = Field(default_factory=list)
    tenant_priority_low_tenants: list[str] = Field(default_factory=list)
    tenant_priority_lane_lookback: Annotated[int, Field(ge=1)] = 100
    tenant_priority_high_quota: Annotated[int, Field(ge=1)] = 100
    tenant_priority_normal_quota: Annotated[int, Field(ge=1)] = 60
    tenant_priority_low_quota: Annotated[int, Field(ge=1)] = 30
    deadline_aware_threshold_ms: Annotated[float, Field(ge=0.0)] = 500.0
    provider_success_floor: Annotated[float, Field(ge=0.0, le=1.0)] = 0.85
    provider_warmup_blend: Annotated[float, Field(ge=0.0, le=1.0)] = 0.3
    tenant_soft_isolation_rpm: Annotated[int, Field(ge=1)] = 60
    prompt_injection_risk_threshold: Annotated[float, Field(ge=0.0, le=1.0)] = 0.7
    thinking_complexity_threshold: Annotated[float, Field(ge=0.0, le=1.0)] = 0.7
    spend_ledger_path: str = "migrations/spend-ledger.sqlite3"
    response_cache_enabled: bool = True
    response_cache_ttl_seconds: Annotated[float, Field(ge=0.0)] = 300.0
    # JSON file of content rules for live traffic; unset means no rule runs.
    guardrails_file: str | None = None
    idempotency_path: str = "migrations/idempotency.sqlite3"
    idempotency_ttl_seconds: Annotated[float, Field(gt=0.0)] = 86_400.0
    idempotency_lease_seconds: Annotated[float, Field(gt=0.0)] = 300.0
    tenant_rate_limit_capacity: Annotated[int, Field(gt=0)] = 60
    tenant_rate_limit_refill_per_second: Annotated[float, Field(gt=0.0)] = 1.0
    # ``/v1/messages`` model aliases, e.g. the Claude ids Claude Code sends mapped to
    # catalog models of any provider; JSON object in NEXUS_MESSAGES_MODEL_MAP.
    messages_model_map: dict[str, str] = Field(default_factory=dict)
    model_groups: dict[GroupName, GroupMembers] = Field(default_factory=dict)
    feedback_path: str = "migrations/feedback.sqlite3"
    prompts_path: str = "migrations/prompts.sqlite3"
    feedback_metric: Annotated[str, Field(pattern=METRIC_PATTERN)] = "quality"
    feedback_min_samples: Annotated[int, Field(ge=1)] = 20
    feedback_window_seconds: Annotated[float, Field(gt=0.0)] = DEFAULT_FEEDBACK_WINDOW_SECONDS
    # ``open`` keeps today's behaviour: any Authorization value is fingerprinted and
    # served. ``virtual_keys`` admits only the master key and keys it issued.
    auth_mode: Literal["open", "virtual_keys"] = "open"
    master_key: Annotated[SecretStr | None, Field(min_length=MASTER_KEY_MIN_LENGTH)] = None
    virtual_keys_path: str = "migrations/virtual-keys.sqlite3"
    key_hash_pepper: Annotated[SecretStr | None, Field(min_length=KEY_HASH_PEPPER_MIN_LENGTH)] = (
        None
    )
    # Budget alerts (off by default): virtual keys' alert thresholds, soft budgets,
    # and first hard-budget refusals become signed Standard Webhooks events.
    budget_alerts_enabled: bool = False
    budget_alert_webhook_urls: list[str] = Field(default_factory=list)
    budget_alert_webhook_secret: SecretStr | None = None
    # Strict: true, "50", or 50.0 must not quietly become a percentage.
    budget_alert_default_thresholds: list[StrictInt] = Field(
        default_factory=lambda: list(DEFAULT_ALERT_THRESHOLDS)
    )
    budget_alert_timeout_seconds: Annotated[float, Field(gt=0.0, le=60.0)] = 5.0
    budget_alert_max_attempts: Annotated[int, Field(ge=1, le=20)] = 8
    budget_alert_retry_base_seconds: Annotated[float, Field(gt=0.0, le=3_600.0)] = 5.0
    budget_alert_retry_max_seconds: Annotated[float, Field(gt=0.0, le=86_400.0)] = 3_600.0
    budget_alert_allow_insecure_http: bool = False
    budget_alert_allow_private_targets: bool = False

    @field_validator("messages_model_map")
    @classmethod
    def _check_messages_model_map(cls, model_map: dict[str, str]) -> dict[str, str]:
        """Refuse blank ids and maps whose targets are themselves mapped (no chains)."""
        if len(model_map) > MESSAGES_MODEL_MAP_MAX_ENTRIES:
            raise ValueError(
                f"NEXUS_MESSAGES_MODEL_MAP accepts at most {MESSAGES_MODEL_MAP_MAX_ENTRIES} entries"
            )
        for source, target in model_map.items():
            if source.startswith(MODEL_GROUP_PREFIX) or target.startswith(MODEL_GROUP_PREFIX):
                raise ValueError("NEXUS_MESSAGES_MODEL_MAP cannot use reserved group: names")
            if not source.strip() or not target.strip():
                raise ValueError("NEXUS_MESSAGES_MODEL_MAP model ids must be non-empty strings")
            if target in model_map:
                raise ValueError(
                    f"NEXUS_MESSAGES_MODEL_MAP maps '{source}' to '{target}', which is mapped "
                    "itself; map every id straight to a catalog model"
                )
        return model_map

    @field_validator("model_groups")
    @classmethod
    def _check_model_groups(cls, groups: dict[str, list[str]]) -> dict[str, list[str]]:
        """Each attempt in a named group must be a distinct, concrete model."""
        for name, members in groups.items():
            if len(set(members)) != len(members):
                raise ValueError(f"NEXUS_MODEL_GROUPS group '{name}' repeats a model")
            if any(not model.strip() or model.startswith(MODEL_GROUP_PREFIX) for model in members):
                raise ValueError(f"NEXUS_MODEL_GROUPS group '{name}' needs concrete model ids")
        return groups

    @model_validator(mode="after")
    def _require_master_key_for_virtual_keys(self) -> Self:
        """Refuse ``virtual_keys`` mode without an admin master key."""
        if self.auth_mode == "virtual_keys" and self.master_key is None:
            raise ValueError("NEXUS_MASTER_KEY is required when NEXUS_AUTH_MODE=virtual_keys")
        return self

    @model_validator(mode="after")
    def _check_budget_alerts(self) -> Self:
        """Validate webhook URLs, the signing secret, and the default thresholds.

        A URL needs a ``whsec_`` secret; the error messages never contain it.
        """
        urls: list[str] = []
        for url in self.budget_alert_webhook_urls:
            checked = check_webhook_url(
                url,
                allow_insecure_http=self.budget_alert_allow_insecure_http,
                allow_private_targets=self.budget_alert_allow_private_targets,
            )
            if checked in urls:
                raise ValueError("NEXUS_BUDGET_ALERT_WEBHOOK_URLS must not repeat a URL")
            urls.append(checked)
        if len(urls) > MAX_WEBHOOK_URLS:
            raise ValueError(
                f"NEXUS_BUDGET_ALERT_WEBHOOK_URLS accepts at most {MAX_WEBHOOK_URLS} URLs"
            )
        self.budget_alert_webhook_urls = urls
        secret = self.budget_alert_webhook_secret
        if urls and secret is None:
            raise ValueError(
                "NEXUS_BUDGET_ALERT_WEBHOOK_SECRET is required when "
                "NEXUS_BUDGET_ALERT_WEBHOOK_URLS is set"
            )
        if secret is not None:
            parse_webhook_secret(secret.get_secret_value())
        thresholds = check_alert_thresholds(self.budget_alert_default_thresholds)
        self.budget_alert_default_thresholds = list(thresholds or ())
        if self.budget_alert_retry_max_seconds < self.budget_alert_retry_base_seconds:
            raise ValueError(
                "NEXUS_BUDGET_ALERT_RETRY_MAX_SECONDS must be at least "
                "NEXUS_BUDGET_ALERT_RETRY_BASE_SECONDS"
            )
        return self


def default_model_catalog() -> dict[str, ModelCandidate]:
    """Return the built-in model catalog with cost and quality priors.

    Costs are provider list prices per 1K tokens (input, output), re-verified
    on 2026-12-13; context windows come from the provider model pages. Quality
    scores are per-role routing priors. GPT-6.x models accept at most 922K input
    tokens of their 1.05M window and bill the whole request at 2x input / 1.5x
    output above 272K input tokens; Claude Haiku 5.5 bills $0.50 / $2.50 per 1M
    above 100K prompt tokens. These are the static prices: announced changes are
    ``PRICE_SCHEDULE`` entries, which the router applies from their effective
    instant (``catalog_at``). Gemini 4 Carbon rose to $4 / $20 per 1M tokens on
    2026-12-01 and Gemini 3.8 Flash rises to $1.50 / $7.50 on 2027-01-01 that
    way. Update this catalog and the adapter price tables, which bill
    completions, together when a price changes without a schedule entry. Gemini
    4 Carbon and Neon are served on Google's paid tier only. GPT-6.3 Astra took
    over the OpenAI frontier role from GPT-6.2 Astra at the same $8 / $40 list
    price, and Gemini 4 Carbon took over the Google pro role from Gemini 4 Argon,
    which Google deprecated on 2026-12-01 (``router.model_ids.CATALOG_SUCCESSORS``).
    The adapters also price current models outside the catalog (for example
    Claude Fable 5.2, Gemini Helium and Gemini 4 Hydrogen, Kimi K3.2 Flash, and the
    superseded GPT-6.2 Astra, GPT-6 Astra and GPT-6.1 Sol), and the deprecated Gemini
    4 Argon, for operators who add them to the catalog.

    Returns:
        Mapping of model names to model candidates.
    """
    return {
        OPENAI_FRONTIER_MODEL: ModelCandidate(
            model=OPENAI_FRONTIER_MODEL,
            provider="openai",
            quality_score=0.97,
            input_cost_per_1k=0.008,
            output_cost_per_1k=0.040,
            supports_domains={DomainTag.CODE, DomainTag.LEGAL, DomainTag.GENERAL},
            context_window=1_050_000,
            max_input_tokens=GPT6_MAX_INPUT_TOKENS,
            long_prompt_pricing=LongPromptPricing(
                threshold_tokens=GPT6_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=0.016,
                output_cost_per_1k=0.060,
            ),
            supported_regions={"us", "global"},
        ),
        OPENAI_BALANCED_MODEL: ModelCandidate(
            model=OPENAI_BALANCED_MODEL,
            provider="openai",
            quality_score=0.84,
            input_cost_per_1k=0.0001,
            output_cost_per_1k=0.0005,
            supports_domains={DomainTag.CODE, DomainTag.GENERAL},
            context_window=1_050_000,
            max_input_tokens=GPT6_MAX_INPUT_TOKENS,
            long_prompt_pricing=LongPromptPricing(
                threshold_tokens=GPT6_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=0.0002,
                output_cost_per_1k=0.00075,
            ),
            supported_regions={"us", "global"},
        ),
        ANTHROPIC_SAFETY_MODEL: ModelCandidate(
            model=ANTHROPIC_SAFETY_MODEL,
            provider="anthropic",
            quality_score=0.98,
            input_cost_per_1k=0.004,
            output_cost_per_1k=0.020,
            supports_domains={
                DomainTag.CODE,
                DomainTag.MEDICAL,
                DomainTag.LEGAL,
                DomainTag.GENERAL,
            },
            context_window=1_000_000,
            supported_regions={"us", "eu", "global"},
        ),
        ANTHROPIC_FAST_MODEL: ModelCandidate(
            model=ANTHROPIC_FAST_MODEL,
            provider="anthropic",
            quality_score=0.82,
            input_cost_per_1k=0.0001,
            output_cost_per_1k=0.0005,
            supports_domains={DomainTag.GENERAL, DomainTag.LEGAL},
            context_window=1_000_000,
            long_prompt_pricing=LongPromptPricing(
                threshold_tokens=HAIKU_5_5_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=0.0005,
                output_cost_per_1k=0.0025,
            ),
            supported_regions={"us", "eu", "global"},
        ),
        GEMINI_PRO_MODEL: ModelCandidate(
            model=GEMINI_PRO_MODEL,
            provider="google",
            quality_score=0.95,
            input_cost_per_1k=0.002,
            output_cost_per_1k=0.010,
            supports_domains={
                DomainTag.CODE,
                DomainTag.MEDICAL,
                DomainTag.LEGAL,
                DomainTag.GENERAL,
            },
            supports_realtime=False,
            context_window=1_048_576,
            supported_regions={"us", "eu", "global"},
        ),
        GEMINI_FLASH_MODEL: ModelCandidate(
            model=GEMINI_FLASH_MODEL,
            provider="google",
            quality_score=0.81,
            input_cost_per_1k=0.00075,
            output_cost_per_1k=0.00375,
            supports_domains={DomainTag.CODE, DomainTag.GENERAL},
            context_window=1_048_576,
            supported_regions={"us", "eu", "global"},
        ),
        MOONSHOT_BALANCED_MODEL: ModelCandidate(
            model=MOONSHOT_BALANCED_MODEL,
            provider="moonshot",
            quality_score=0.76,
            input_cost_per_1k=0.002,
            output_cost_per_1k=0.010,
            supports_domains={DomainTag.CODE, DomainTag.GENERAL},
            context_window=1_048_576,
            supported_regions={"cn", "global"},
        ),
        # Listed last so cost and quality ties keep resolving to the roles above.
        OPENAI_EVERYDAY_MODEL: ModelCandidate(
            model=OPENAI_EVERYDAY_MODEL,
            provider="openai",
            quality_score=0.92,
            input_cost_per_1k=0.002,
            output_cost_per_1k=0.010,
            supports_domains={DomainTag.CODE, DomainTag.GENERAL},
            context_window=1_050_000,
            max_input_tokens=GPT6_MAX_INPUT_TOKENS,
            long_prompt_pricing=LongPromptPricing(
                threshold_tokens=GPT6_LONG_PROMPT_THRESHOLD_TOKENS,
                input_cost_per_1k=0.004,
                output_cost_per_1k=0.015,
            ),
            supported_regions={"us", "global"},
        ),
        GEMINI_FRONTIER_MODEL: ModelCandidate(
            model=GEMINI_FRONTIER_MODEL,
            provider="google",
            quality_score=0.94,
            input_cost_per_1k=0.003,
            output_cost_per_1k=0.015,
            supports_domains={DomainTag.CODE, DomainTag.GENERAL},
            supports_realtime=False,
            context_window=1_048_576,
            supported_regions={"us", "eu", "global"},
        ),
    }


Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Return the current time in UTC, the default clock for dated list prices."""
    return datetime.now(UTC)


class ScheduledPrice(BaseModel):
    """An announced list-price change for one model.

    From ``effective_from`` on, the rates replace the model's standard
    (input, output) rates in the adapter price tables and in every catalog the
    router serves. Long-prompt tiers are not scheduled. Rates are USD per 1K
    tokens, like ``ModelCandidate``. ``cached_input_cost_per_1k`` is the rate for
    prompt tokens read from the provider's prompt cache from that instant on;
    ``None`` bills them as normal input.
    """

    model_config = ConfigDict(frozen=True)

    model: str
    effective_from: AwareDatetime
    input_cost_per_1k: float = Field(gt=0.0)
    output_cost_per_1k: float = Field(gt=0.0)
    cached_input_cost_per_1k: float | None = Field(default=None, gt=0.0)

    @field_validator("effective_from")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


# Announced list-price changes: the one source of truth for dated prices, used by
# adapter billing, the budget estimate, routing, and ``GET /v1/models``. Google's
# pricing page (verified 2026-11-27, re-checked 2026-12-06) gives dates only, so
# each change applies from 00:00 UTC on its date. Gemini 4 Argon keeps its entry
# for custom catalogs that still list it: Google bills its requests at Carbon's
# rates, and serves them with Carbon from 2026-12-15. Cached-input rates were read
# from the same page on 2026-12-31.
PRICE_SCHEDULE: tuple[ScheduledPrice, ...] = (
    ScheduledPrice(
        model="gemini-4-carbon",
        effective_from=datetime(2026, 12, 1, tzinfo=UTC),
        input_cost_per_1k=0.004,
        output_cost_per_1k=0.020,
        cached_input_cost_per_1k=0.0002,
    ),
    ScheduledPrice(
        model="gemini-4-argon",
        effective_from=datetime(2026, 12, 1, tzinfo=UTC),
        input_cost_per_1k=0.004,
        output_cost_per_1k=0.020,
        cached_input_cost_per_1k=0.0002,
    ),
    ScheduledPrice(
        model="gemini-3.8-flash",
        effective_from=datetime(2027, 1, 1, tzinfo=UTC),
        input_cost_per_1k=0.0015,
        output_cost_per_1k=0.0075,
        cached_input_cost_per_1k=0.00015,
    ),
)


def has_scheduled_price(model: str) -> bool:
    """Return whether ``PRICE_SCHEDULE`` lists a change for ``model``."""
    return any(change.model == model for change in PRICE_SCHEDULE)


def scheduled_price(model: str, at: datetime) -> ScheduledPrice | None:
    """Return the price change of ``model`` in effect at ``at``.

    Args:
        model: Provider model id.
        at: Timezone-aware instant.

    Returns:
        The latest change in effect at ``at`` (``effective_from`` at or before
        it), or ``None`` when none is, so the static price applies.

    Raises:
        ValueError: If ``at`` is naive.
    """
    if at.utcoffset() is None:
        raise ValueError("price instants must be timezone-aware, for example datetime.now(UTC)")
    in_effect = [
        change
        for change in PRICE_SCHEDULE
        if change.model == model and change.effective_from <= at
    ]
    if not in_effect:
        return None
    return max(in_effect, key=lambda change: change.effective_from)


def scheduled_rates(model: str, at: datetime) -> tuple[float, float] | None:
    """Return the per-1K (input, output) rates scheduled for ``model`` at ``at``.

    Args:
        model: Provider model id.
        at: Timezone-aware instant.

    Returns:
        The rates of :func:`scheduled_price`, or ``None`` when the static price applies.
    """
    change = scheduled_price(model, at)
    return None if change is None else (change.input_cost_per_1k, change.output_cost_per_1k)


def list_rates(
    model: str, static_rates: tuple[float, float], at: datetime | None = None
) -> tuple[float, float]:
    """Return ``model``'s per-1K (input, output) list rates at ``at``.

    Args:
        model: Provider model id.
        static_rates: The rates from an adapter's static price table.
        at: Instant to price; defaults to now (``utc_now``).

    Returns:
        The scheduled rates in effect at ``at``, otherwise ``static_rates``.
    """
    rates = scheduled_rates(model, utc_now() if at is None else at)
    return static_rates if rates is None else rates


def list_cached_rate(
    model: str, static_rate: float | None, at: datetime | None = None
) -> float | None:
    """Return ``model``'s per-1K rate for cached input at ``at``.

    Args:
        model: Provider model id.
        static_rate: The rate from an adapter's static price table, if documented.
        at: Instant to price; defaults to now (``utc_now``).

    Returns:
        The rate of the scheduled change in effect at ``at``, otherwise
        ``static_rate``; ``None`` when the vendor documents no such rate.
    """
    change = scheduled_price(model, utc_now() if at is None else at)
    return static_rate if change is None else change.cached_input_cost_per_1k


def catalog_at(catalog: Mapping[str, ModelCandidate], at: datetime) -> dict[str, ModelCandidate]:
    """Return ``catalog`` with the list prices in effect at ``at``.

    Args:
        catalog: Model candidates at their static prices, keyed by model id.
        at: Timezone-aware instant.

    Returns:
        A new mapping: rows with a scheduled change in effect carry its rates;
        every other row is the same object. A row's cached-input rate changes
        with them; a row without one keeps billing cached tokens as normal input.
    """
    priced: dict[str, ModelCandidate] = {}
    for model, candidate in catalog.items():
        change = scheduled_price(model, at)
        if change is None:
            priced[model] = candidate
            continue
        cached_rate = candidate.cached_input_cost_per_1k
        priced[model] = candidate.model_copy(
            update={
                "input_cost_per_1k": change.input_cost_per_1k,
                "output_cost_per_1k": change.output_cost_per_1k,
                "cached_input_cost_per_1k": (
                    None if cached_rate is None else change.cached_input_cost_per_1k
                ),
            }
        )
    return priced


@lru_cache(maxsize=1)
def load_settings() -> RouterSettings:
    """Load and cache application settings.

    Returns:
        Runtime settings instance.
    """
    return RouterSettings()
