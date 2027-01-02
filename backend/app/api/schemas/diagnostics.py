"""Typed Pydantic response schemas for read-only provider observability and diagnostics."""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.ingestion.circuit_breaker import CircuitState
from app.ingestion.observability import ProviderHealthStatus, ProviderTelemetrySnapshot
from app.schemas.common import DataSourceType


class ProviderLatencySummary(BaseModel):
    """Bounded operational latency summary in milliseconds."""

    sample_count: int = Field(..., ge=0, description="Number of recorded latency samples")
    avg_ms: Optional[float] = Field(default=None, ge=0.0, description="Mean duration in milliseconds")
    min_ms: Optional[float] = Field(default=None, ge=0.0, description="Minimum observed duration in ms")
    max_ms: Optional[float] = Field(default=None, ge=0.0, description="Maximum observed duration in ms")
    last_ms: Optional[float] = Field(default=None, ge=0.0, description="Most recent duration in ms")

    model_config = ConfigDict(extra="forbid")


class ProviderRetryStats(BaseModel):
    """Retry and rate-limit statistics accumulated for a provider."""

    retry_attempts_total: int = Field(..., ge=0, description="Total backoff retry attempts triggered")
    retry_exhausted_total: int = Field(..., ge=0, description="Calls that exhausted retry limits/budget")
    rate_limit_429_total: int = Field(..., ge=0, description="Upstream HTTP 429 rate-limit responses observed")
    retryable_http_errors_total: int = Field(..., ge=0, description="Upstream HTTP 5xx transient responses observed")

    model_config = ConfigDict(extra="forbid")


class ProviderCacheStatsSummary(BaseModel):
    """Point-in-time summary of the provider's bounded in-process response cache."""

    hits: int = Field(..., ge=0, description="Total cache hits")
    misses: int = Field(..., ge=0, description="Total cache misses")
    expirations: int = Field(..., ge=0, description="Total TTL expirations")
    evictions: int = Field(..., ge=0, description="Total capacity LRU evictions")
    coalesced_requests: int = Field(..., ge=0, description="Total single-flight coalesced concurrent misses")
    entries: int = Field(..., ge=0, description="Active cached entries currently stored")
    max_entries: int = Field(..., ge=1, description="Configured maximum bounded entry capacity")
    inflight: int = Field(..., ge=0, description="Currently executing upstream fetches")

    model_config = ConfigDict(extra="forbid")


class Era5DiagnosticsSummary(BaseModel):
    """ERA5 historical reanalysis chunking and completeness summary."""

    chunks_total: int = Field(..., ge=0, description="Total ERA5 date-range chunks attempted")
    chunks_succeeded: int = Field(..., ge=0, description="ERA5 chunks retrieved cleanly")
    chunks_failed: int = Field(..., ge=0, description="ERA5 chunks that failed upstream or validation")
    complete_series_total: int = Field(..., ge=0, description="Series normalized with COMPLETE coverage")
    partial_series_total: int = Field(..., ge=0, description="Series normalized with PARTIAL coverage")
    last_completeness_status: Optional[str] = Field(
        default=None,
        description="Completeness classification of the latest ERA5 series (COMPLETE or PARTIAL)",
    )
    last_completeness_ratio: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Latest ERA5 completeness fraction in [0.0, 1.0]",
    )

    model_config = ConfigDict(extra="forbid")


class ProviderCircuitBreakerSummary(BaseModel):
    """Typed diagnostics view of a provider's isolated circuit breaker."""

    enabled: bool = Field(..., description="Whether circuit breaking is enabled for this provider")
    state: CircuitState = Field(..., description="Current circuit state: CLOSED, OPEN, or HALF_OPEN")
    consecutive_failures: int = Field(..., ge=0, description="Consecutive countable upstream failures")
    failure_threshold: int = Field(..., ge=1, description="Failure threshold required to trip OPEN")
    recovery_timeout_seconds: float = Field(
        ...,
        gt=0.0,
        description="Monotonic cooldown duration in seconds before HALF_OPEN trial",
    )
    half_open_max_calls: int = Field(
        ...,
        ge=1,
        description="Maximum concurrent trial calls permitted in HALF_OPEN",
    )
    total_opens: int = Field(..., ge=0, description="Total transitions into OPEN state")
    total_half_open_transitions: int = Field(..., ge=0, description="Total transitions into HALF_OPEN state")
    successful_recoveries_total: int = Field(..., ge=0, description="Total HALF_OPEN -> CLOSED recoveries")
    rejected_while_open_total: int = Field(
        ...,
        ge=0,
        description="Requests rejected immediately because breaker was OPEN or HALF_OPEN capacity full",
    )
    last_state_change_at: Optional[datetime] = Field(
        default=None,
        description="UTC timestamp of most recent circuit breaker state transition, if any",
    )
    recovery_eligible: bool = Field(
        ...,
        description="True when OPEN cooldown elapsed or breaker is HALF_OPEN and eligible for trial probe",
    )

    model_config = ConfigDict(extra="forbid")


class ProviderDiagnosticReport(BaseModel):
    """Sanitized operational health and telemetry summary for a single external data provider."""

    provider_key: str = Field(..., description="Canonical bounded provider telemetry identifier")
    provider_name: str = Field(..., description="Human-readable provider identity")
    source_type: DataSourceType = Field(..., description="Scientific provenance classification")
    health_status: ProviderHealthStatus = Field(..., description="Assessed operational health status")
    status_reasons: List[str] = Field(
        default_factory=list,
        description="Evidence-based diagnostic reasons explaining health_status",
    )
    last_success_at: Optional[datetime] = Field(
        default=None,
        description="UTC timestamp of most recent successful provider operation, if any",
    )
    last_failure_at: Optional[datetime] = Field(
        default=None,
        description="UTC timestamp of most recent failed provider operation, if any",
    )
    operations_total: int = Field(..., ge=0, description="Total logical provider operations recorded")
    operations_succeeded: int = Field(..., ge=0, description="Total logical operations that succeeded")
    operations_failed: int = Field(..., ge=0, description="Total logical operations that failed")
    recent_success_count: int = Field(..., ge=0, description="Successes inside the active observation window")
    recent_failure_count: int = Field(..., ge=0, description="Failures inside the active observation window")
    http_requests_total: int = Field(..., ge=0, description="Upstream HTTP calls initiated (excluding cache hits)")
    http_attempts_total: int = Field(..., ge=0, description="Total HTTP wire attempts including retries")
    timeout_errors_total: int = Field(..., ge=0, description="Upstream timeout failures observed")
    connection_errors_total: int = Field(..., ge=0, description="Network/socket failures observed")
    response_size_rejections_total: int = Field(
        ...,
        ge=0,
        description="Upstream payloads rejected for exceeding HTTP_MAX_RESPONSE_BYTES",
    )
    retry_stats: ProviderRetryStats = Field(..., description="Retry and rate-limit counters")
    cache_stats: Optional[ProviderCacheStatsSummary] = Field(
        default=None,
        description="Bounded response-cache statistics, if initialized",
    )
    latency_ms: ProviderLatencySummary = Field(..., description="Latency summary in milliseconds")
    era5_diagnostics: Optional[Era5DiagnosticsSummary] = Field(
        default=None,
        description="ERA5 chunking and completeness summary when provider is ERA5",
    )
    circuit_breaker: Optional[ProviderCircuitBreakerSummary] = Field(
        default=None,
        description="Per-provider circuit breaker state and recovery diagnostics",
    )
    last_error_category: Optional[str] = Field(
        default=None,
        description="Sanitized error category of most recent failure (no credentials, URLs, or payloads)",
    )
    warnings: List[str] = Field(
        default_factory=list,
        description="Active operational warnings derived from observed metrics",
    )

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def from_snapshot(cls, snap: ProviderTelemetrySnapshot) -> "ProviderDiagnosticReport":
        """Convert an immutable internal ProviderTelemetrySnapshot to a validated API schema."""
        cache_summary = (
            ProviderCacheStatsSummary(
                hits=snap.cache_stats.hits,
                misses=snap.cache_stats.misses,
                expirations=snap.cache_stats.expirations,
                evictions=snap.cache_stats.evictions,
                coalesced_requests=snap.cache_stats.coalesced_requests,
                entries=snap.cache_stats.entries,
                max_entries=snap.cache_stats.max_entries,
                inflight=snap.cache_stats.inflight,
            )
            if snap.cache_stats is not None
            else None
        )
        era5_summary = (
            Era5DiagnosticsSummary(
                chunks_total=snap.era5_chunks_total,
                chunks_succeeded=snap.era5_chunks_succeeded,
                chunks_failed=snap.era5_chunks_failed,
                complete_series_total=snap.era5_complete_series_total,
                partial_series_total=snap.era5_partial_series_total,
                last_completeness_status=snap.era5_last_completeness_status,
                last_completeness_ratio=snap.era5_last_completeness_ratio,
            )
            if snap.provider_key == "open_meteo_era5"
            else None
        )
        breaker_summary = (
            ProviderCircuitBreakerSummary(
                enabled=snap.circuit_breaker.enabled,
                state=snap.circuit_breaker.state,
                consecutive_failures=snap.circuit_breaker.consecutive_failures,
                failure_threshold=snap.circuit_breaker.failure_threshold,
                recovery_timeout_seconds=snap.circuit_breaker.recovery_timeout_seconds,
                half_open_max_calls=snap.circuit_breaker.half_open_max_calls,
                total_opens=snap.circuit_breaker.total_opens,
                total_half_open_transitions=snap.circuit_breaker.total_half_open_transitions,
                successful_recoveries_total=snap.circuit_breaker.successful_recoveries_total,
                rejected_while_open_total=snap.circuit_breaker.rejected_while_open_total,
                last_state_change_at=snap.circuit_breaker.last_state_change_at,
                recovery_eligible=snap.circuit_breaker.recovery_eligible,
            )
            if snap.circuit_breaker is not None
            else None
        )

        return cls(
            provider_key=snap.provider_key,
            provider_name=snap.provider_name,
            source_type=snap.source_type,
            health_status=snap.health_status,
            status_reasons=list(snap.status_reasons),
            last_success_at=snap.last_success_at,
            last_failure_at=snap.last_failure_at,
            operations_total=snap.operations_total,
            operations_succeeded=snap.operations_succeeded,
            operations_failed=snap.operations_failed,
            recent_success_count=snap.recent_success_count,
            recent_failure_count=snap.recent_failure_count,
            http_requests_total=snap.http_requests_total,
            http_attempts_total=snap.http_attempts_total,
            timeout_errors_total=snap.timeout_errors_total,
            connection_errors_total=snap.connection_errors_total,
            response_size_rejections_total=snap.response_size_rejections_total,
            retry_stats=ProviderRetryStats(
                retry_attempts_total=snap.retry_attempts_total,
                retry_exhausted_total=snap.retry_exhausted_total,
                rate_limit_429_total=snap.rate_limit_429_total,
                retryable_http_errors_total=snap.retryable_http_errors_total,
            ),
            cache_stats=cache_summary,
            latency_ms=ProviderLatencySummary(
                sample_count=snap.latency_sample_count,
                avg_ms=snap.latency_avg_ms,
                min_ms=snap.latency_min_ms,
                max_ms=snap.latency_max_ms,
                last_ms=snap.latency_last_ms,
            ),
            era5_diagnostics=era5_summary,
            circuit_breaker=breaker_summary,
            last_error_category=snap.last_error_category,
            warnings=list(snap.warnings),
        )


class ProvidersDiagnosticsResponse(BaseModel):
    """Aggregate read-only provider observability response for ``GET /api/diagnostics/providers``."""

    generated_at: datetime = Field(
        ...,
        description="UTC timestamp when this diagnostics snapshot was assembled",
    )
    overall_status: ProviderHealthStatus = Field(
        ...,
        description="Aggregate operational state derived strictly from observed provider statuses",
    )
    process_local_notice: str = Field(
        default="Provider telemetry and response caches reflect this worker process only.",
        description="Scope note clarifying process-local in-memory telemetry",
    )
    providers: List[ProviderDiagnosticReport] = Field(
        default_factory=list,
        description="Per-provider operational health, retry, latency, and cache diagnostics",
    )

    model_config = ConfigDict(extra="forbid")
