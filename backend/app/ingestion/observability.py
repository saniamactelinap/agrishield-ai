"""Bounded async/thread-safe provider metrics, structured logging, and health diagnostics."""

from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import logging
import math
import threading
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from app.core.request_context import get_logger, get_request_id
from app.ingestion.circuit_breaker import CircuitBreakerSnapshot
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderCircuitOpenError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ResponseSizeLimitError,
    SchemaNormalizationError,
)
from app.ingestion.response_cache import CacheStats, ProviderCacheRegistry
from app.schemas.common import DataSourceType


logger = get_logger("agrishield.provider")

UtcNowFn = Callable[[], datetime]

DEFAULT_OBSERVATION_WINDOW_SECONDS: float = 900.0  # 15 minutes
DEFAULT_STALE_AFTER_SECONDS: float = 3600.0  # 1 hour
DEFAULT_RECENT_EVENTS_LIMIT: int = 20


class ProviderHealthStatus(str, Enum):
    """Operational availability assessment based strictly on observed recent evidence."""

    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ProviderDescriptor:
    """Canonical static descriptor avoiding unbounded coordinate/URL metric cardinality."""

    provider_key: str
    provider_name: str
    source_type: DataSourceType


CANONICAL_PROVIDERS: Tuple[ProviderDescriptor, ...] = (
    ProviderDescriptor(
        provider_key=ProviderCacheRegistry.FORECAST_SCOPE,
        provider_name="Open-Meteo Forecast",
        source_type=DataSourceType.FORECAST,
    ),
    ProviderDescriptor(
        provider_key=ProviderCacheRegistry.ERA5_SCOPE,
        provider_name="Open-Meteo ERA5 Historical",
        source_type=DataSourceType.REANALYSIS,
    ),
    ProviderDescriptor(
        provider_key=ProviderCacheRegistry.SOILGRIDS_SCOPE,
        provider_name="ISRIC SoilGrids v2.0",
        source_type=DataSourceType.MODELLED,
    ),
)

_CANONICAL_BY_KEY: Dict[str, ProviderDescriptor] = {
    item.provider_key: item for item in CANONICAL_PROVIDERS
}


@dataclass
class _ActiveOperationTrace:
    """Task-local collector linking HTTP/retry/cache activity into one logical provider operation."""

    provider_key: str
    operation_name: str
    retry_count: int = 0
    rate_limit_count: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    coalesced: int = 0
    bypassed: int = 0
    completeness_status: Optional[str] = None
    completeness_ratio: Optional[float] = None
    chunk_count: int = 0
    chunks_succeeded: int = 0
    chunks_failed: int = 0

    def resolved_cache_status(self) -> str:
        if self.cache_hits > 0 and self.cache_misses == 0:
            return "hit"
        if self.coalesced > 0 and self.cache_misses == 0:
            return "coalesced"
        if self.cache_misses > 0:
            return "miss"
        if self.bypassed > 0:
            return "bypass"
        return "none"


_active_op_trace_var: ContextVar[Optional[_ActiveOperationTrace]] = ContextVar(
    "agrishield_active_provider_op_trace",
    default=None,
)


def begin_operation_trace(
    *,
    provider_key: str,
    operation_name: str,
) -> Tuple[Any, _ActiveOperationTrace]:
    """Attach a task-local operation trace for correlating HTTP retries and cache outcomes."""
    trace = _ActiveOperationTrace(provider_key=provider_key, operation_name=operation_name)
    token = _active_op_trace_var.set(trace)
    return token, trace


def end_operation_trace(token: Any) -> None:
    """Restore previous task-local operation trace cleanly."""
    _active_op_trace_var.reset(token)


def get_active_operation_trace() -> Optional[_ActiveOperationTrace]:
    """Return the active task-local operation trace, if inside a provider operation."""
    return _active_op_trace_var.get()


def classify_exception_category(exc: Optional[BaseException]) -> Optional[str]:
    """Return a sanitized error category without exposing URLs, credentials, or raw payloads."""
    if exc is None:
        return None
    if isinstance(exc, ProviderCircuitOpenError):
        return "PROVIDER_CIRCUIT_OPEN"
    if isinstance(exc, ProviderTimeoutError):
        return "PROVIDER_TIMEOUT"
    if isinstance(exc, ProviderRateLimitError):
        return "PROVIDER_RATE_LIMITED"
    if isinstance(exc, ProviderConnectionError):
        return "PROVIDER_UNAVAILABLE"
    if isinstance(exc, (ProviderAuthenticationError, ProviderAccessVerificationError)):
        return "PROVIDER_AUTH_FAILED"
    if isinstance(exc, ResponseSizeLimitError):
        return "RESPONSE_SIZE_LIMIT"
    if isinstance(exc, SchemaNormalizationError):
        return "SCHEMA_NORMALIZATION_ERROR"
    if isinstance(exc, DataExtractionError):
        return "UPSTREAM_BAD_RESPONSE"
    return type(exc).__name__.upper()


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class _RecentOutcome:
    timestamp: datetime
    success: bool
    retry_count: int = 0
    rate_limited: bool = False
    error_category: Optional[str] = None


@dataclass
class _ProviderMetricState:
    descriptor: ProviderDescriptor
    operations_total: int = 0
    operations_succeeded: int = 0
    operations_failed: int = 0

    http_requests_total: int = 0
    http_requests_succeeded: int = 0
    http_requests_failed: int = 0
    http_attempts_total: int = 0

    retry_attempts_total: int = 0
    retry_exhausted_total: int = 0
    timeout_errors_total: int = 0
    connection_errors_total: int = 0
    rate_limit_429_total: int = 0
    retryable_http_errors_total: int = 0
    response_size_rejections_total: int = 0
    content_type_rejections_total: int = 0
    json_validation_errors_total: int = 0

    cache_hits_total: int = 0
    cache_misses_total: int = 0
    cache_coalesced_total: int = 0

    latency_count: int = 0
    latency_sum_ms: float = 0.0
    latency_min_ms: Optional[float] = None
    latency_max_ms: Optional[float] = None
    latency_last_ms: Optional[float] = None

    last_success_at: Optional[datetime] = None
    last_failure_at: Optional[datetime] = None
    last_error_category: Optional[str] = None
    consecutive_successes: int = 0
    consecutive_failures: int = 0

    # ERA5-specific chunking and completeness counters
    era5_chunks_total: int = 0
    era5_chunks_succeeded: int = 0
    era5_chunks_failed: int = 0
    era5_complete_series_total: int = 0
    era5_partial_series_total: int = 0
    era5_last_completeness_status: Optional[str] = None
    era5_last_completeness_ratio: Optional[float] = None

    recent_outcomes: Deque[_RecentOutcome] = field(
        default_factory=lambda: deque(maxlen=DEFAULT_RECENT_EVENTS_LIMIT)
    )


@dataclass(frozen=True)
class ProviderTelemetrySnapshot:
    """Immutable point-in-time diagnostic snapshot for a single provider."""

    provider_key: str
    provider_name: str
    source_type: DataSourceType
    health_status: ProviderHealthStatus
    status_reasons: List[str]
    last_success_at: Optional[datetime]
    last_failure_at: Optional[datetime]
    operations_total: int
    operations_succeeded: int
    operations_failed: int
    recent_success_count: int
    recent_failure_count: int
    http_requests_total: int
    http_attempts_total: int
    retry_attempts_total: int
    retry_exhausted_total: int
    timeout_errors_total: int
    connection_errors_total: int
    rate_limit_429_total: int
    retryable_http_errors_total: int
    response_size_rejections_total: int
    cache_hits_total: int
    cache_misses_total: int
    cache_coalesced_total: int
    latency_sample_count: int
    latency_avg_ms: Optional[float]
    latency_min_ms: Optional[float]
    latency_max_ms: Optional[float]
    latency_last_ms: Optional[float]
    era5_chunks_total: int
    era5_chunks_succeeded: int
    era5_chunks_failed: int
    era5_complete_series_total: int
    era5_partial_series_total: int
    era5_last_completeness_status: Optional[str]
    era5_last_completeness_ratio: Optional[float]
    last_error_category: Optional[str]
    warnings: List[str]
    cache_stats: Optional[CacheStats] = None
    circuit_breaker: Optional[CircuitBreakerSnapshot] = None


def evaluate_provider_health(
    *,
    now_utc: datetime,
    operations_total: int,
    http_requests_total: int,
    last_success_at: Optional[datetime],
    last_failure_at: Optional[datetime],
    consecutive_failures: int,
    recent_outcomes: Tuple[_RecentOutcome, ...],
    observation_window_seconds: float,
    stale_after_seconds: float,
    last_error_category: Optional[str],
    era5_last_completeness_status: Optional[str] = None,
) -> Tuple[ProviderHealthStatus, List[str], int, int, List[str]]:
    """Evaluate operational health status solely from observed recent telemetry."""
    warnings: List[str] = []

    window_cutoff = now_utc - timedelta(seconds=observation_window_seconds)
    recent_in_window = [item for item in recent_outcomes if item.timestamp >= window_cutoff]
    recent_successes = sum(1 for item in recent_in_window if item.success)
    recent_failures = sum(1 for item in recent_in_window if not item.success)
    recent_retries = sum(item.retry_count for item in recent_in_window)
    recent_rate_limits = sum(1 for item in recent_in_window if item.rate_limited)

    if operations_total == 0 and http_requests_total == 0:
        return (
            ProviderHealthStatus.UNKNOWN,
            ["No observed provider operations yet since startup."],
            0,
            0,
            warnings,
        )

    latest_activity: Optional[datetime] = None
    if last_success_at is not None and last_failure_at is not None:
        latest_activity = max(last_success_at, last_failure_at)
    elif last_success_at is not None:
        latest_activity = last_success_at
    elif last_failure_at is not None:
        latest_activity = last_failure_at

    if latest_activity is None or (now_utc - latest_activity).total_seconds() > stale_after_seconds:
        return (
            ProviderHealthStatus.UNKNOWN,
            [
                "Latest observed provider activity exceeds the staleness threshold; "
                "current availability cannot be inferred from historical runs."
            ],
            recent_successes,
            recent_failures,
            warnings,
        )

    latest_failed = (
        last_failure_at is not None
        and (last_success_at is None or last_failure_at >= last_success_at)
    )

    if era5_last_completeness_status == "PARTIAL":
        warnings.append("Most recent historical ERA5 retrieval reported PARTIAL completeness.")

    if latest_failed:
        err_note = f" ({last_error_category})" if last_error_category else ""
        if recent_successes == 0 or consecutive_failures >= 3:
            return (
                ProviderHealthStatus.UNAVAILABLE,
                [
                    f"Most recent operation failed{err_note} with {consecutive_failures} "
                    f"consecutive failure(s) and no recent successes."
                ],
                recent_successes,
                recent_failures,
                warnings,
            )
        return (
            ProviderHealthStatus.DEGRADED,
            [
                f"Latest operation failed{err_note} following earlier successes in the "
                "observation window."
            ],
            recent_successes,
            recent_failures,
            warnings,
        )

    degradation_reasons: List[str] = []
    if recent_failures > 0:
        degradation_reasons.append(
            f"Recovered on latest call, but {recent_failures} failure(s) occurred within the observation window."
        )
    if recent_retries > 0:
        degradation_reasons.append(
            f"Recent operations experienced {recent_retries} retry attempt(s)."
        )
    if recent_rate_limits > 0:
        degradation_reasons.append(
            f"Upstream rate limiting (HTTP 429) occurred {recent_rate_limits} time(s) recently."
        )

    if degradation_reasons:
        warnings.extend(degradation_reasons)
        return (
            ProviderHealthStatus.DEGRADED,
            degradation_reasons,
            recent_successes,
            recent_failures,
            warnings,
        )

    return (
        ProviderHealthStatus.HEALTHY,
        ["Recent provider operations succeeded cleanly without transient retries or failures."],
        recent_successes,
        recent_failures,
        warnings,
    )


def log_provider_operation(
    *,
    provider: str,
    operation: str,
    duration_ms: float,
    outcome: str,
    cache_status: str = "none",
    retry_count: int = 0,
    error_category: Optional[str] = None,
    completeness_status: Optional[str] = None,
) -> None:
    """Emit a single concise structured log line with active request correlation ID and zero secrets."""
    req_id = get_request_id() or "-"
    completeness_part = completeness_status or "N/A"
    err_part = error_category or "NONE"

    if outcome == "failure":
        level = logging.WARNING
    elif retry_count > 0 or completeness_status == "PARTIAL":
        level = logging.WARNING
    elif cache_status == "hit":
        level = logging.DEBUG
    else:
        level = logging.INFO

    logger.log(
        level,
        "provider=%s operation=%s outcome=%s cache_status=%s retry_count=%s duration_ms=%.2f error_category=%s completeness=%s",
        provider,
        operation,
        outcome,
        cache_status,
        retry_count,
        max(0.0, duration_ms),
        err_part,
        completeness_part,
        extra={"request_id": req_id},
    )


class ProviderMetricsRegistry:
    """Bounded async/thread-safe in-memory telemetry registry for external ingestion providers."""

    def __init__(
        self,
        *,
        utc_now: Optional[UtcNowFn] = None,
        observation_window_seconds: float = DEFAULT_OBSERVATION_WINDOW_SECONDS,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
    ) -> None:
        if not math.isfinite(observation_window_seconds) or observation_window_seconds <= 0.0:
            raise ValueError("observation_window_seconds must be finite and positive.")
        if not math.isfinite(stale_after_seconds) or stale_after_seconds < observation_window_seconds:
            raise ValueError("stale_after_seconds must be finite and >= observation_window_seconds.")

        self._utc_now: UtcNowFn = utc_now or (lambda: datetime.now(timezone.utc))
        self._observation_window_seconds = float(observation_window_seconds)
        self._stale_after_seconds = float(stale_after_seconds)
        self._lock = threading.Lock()
        self._states: Dict[str, _ProviderMetricState] = {
            desc.provider_key: _ProviderMetricState(descriptor=desc)
            for desc in CANONICAL_PROVIDERS
        }

    def _get_or_create_state_locked(
        self,
        provider_key: str,
        *,
        provider_name: Optional[str] = None,
        source_type: Optional[DataSourceType] = None,
    ) -> _ProviderMetricState:
        clean_key = provider_key.strip() or "unknown"
        existing = self._states.get(clean_key)
        if existing is not None:
            return existing

        canonical = _CANONICAL_BY_KEY.get(clean_key)
        descriptor = canonical or ProviderDescriptor(
            provider_key=clean_key,
            provider_name=(provider_name or clean_key).strip(),
            source_type=source_type or DataSourceType.ESTIMATED,
        )
        state = _ProviderMetricState(descriptor=descriptor)
        self._states[clean_key] = state
        return state

    def record_cache_outcome(
        self,
        provider_key: str,
        *,
        from_cache: bool,
        coalesced: bool = False,
        cache_enabled: bool = True,
        provider_name: Optional[str] = None,
    ) -> None:
        """Record cache lookup outcome at the HTTP boundary."""
        with self._lock:
            state = self._get_or_create_state_locked(provider_key, provider_name=provider_name)
            if cache_enabled:
                if from_cache:
                    state.cache_hits_total += 1
                else:
                    state.cache_misses_total += 1
                    if coalesced:
                        state.cache_coalesced_total += 1

        trace = get_active_operation_trace()
        if trace is not None and trace.provider_key == provider_key:
            if cache_enabled:
                if from_cache:
                    trace.cache_hits += 1
                else:
                    trace.cache_misses += 1
                    if coalesced:
                        trace.coalesced += 1
            else:
                trace.bypassed += 1

    def record_http_retry_signal(
        self,
        provider_key: str,
        *,
        status_code: Optional[int] = None,
        is_timeout: bool = False,
        is_connection_error: bool = False,
        provider_name: Optional[str] = None,
    ) -> None:
        """Record an individual retryable signal and backoff attempt."""
        with self._lock:
            state = self._get_or_create_state_locked(provider_key, provider_name=provider_name)
            state.retry_attempts_total += 1
            if is_timeout:
                state.timeout_errors_total += 1
            elif is_connection_error:
                state.connection_errors_total += 1
            if status_code == 429:
                state.rate_limit_429_total += 1
            elif status_code is not None and status_code >= 500:
                state.retryable_http_errors_total += 1

        trace = get_active_operation_trace()
        if trace is not None and trace.provider_key == provider_key:
            trace.retry_count += 1
            if status_code == 429:
                trace.rate_limit_count += 1

    def record_http_call_completion(
        self,
        provider_key: str,
        *,
        attempts: int,
        duration_ms: float,
        success: bool,
        status_code: Optional[int] = None,
        error: Optional[BaseException] = None,
        retry_exhausted: bool = False,
        provider_name: Optional[str] = None,
        from_cache: bool = False,
        coalesced: bool = False,
    ) -> None:
        """Record the terminal result of one logical HTTP request (1 or more wire attempts)."""
        now_ts = _ensure_utc(self._utc_now())
        err_cat = classify_exception_category(error) if not success else None
        trace = get_active_operation_trace()
        standalone_http_call = trace is None or trace.provider_key != provider_key

        with self._lock:
            state = self._get_or_create_state_locked(provider_key, provider_name=provider_name)
            if not from_cache:
                state.http_requests_total += 1
                state.http_attempts_total += max(1, attempts)
                if success:
                    state.http_requests_succeeded += 1
                else:
                    state.http_requests_failed += 1
                    if retry_exhausted:
                        state.retry_exhausted_total += 1
                    if isinstance(error, ProviderTimeoutError):
                        state.timeout_errors_total += 1
                    elif isinstance(error, ProviderConnectionError):
                        state.connection_errors_total += 1
                    elif isinstance(error, ProviderRateLimitError) or status_code == 429:
                        state.rate_limit_429_total += 1
                    elif isinstance(error, ResponseSizeLimitError):
                        state.response_size_rejections_total += 1
                    elif isinstance(error, DataExtractionError):
                        msg_lower = str(error).lower()
                        if "content-type" in msg_lower:
                            state.content_type_rejections_total += 1
                        elif "json" in msg_lower:
                            state.json_validation_errors_total += 1
                        elif status_code is not None and status_code >= 500:
                            state.retryable_http_errors_total += 1

            # When invoked directly outside BaseIngestionProvider.ingest, treat as standalone op
            if standalone_http_call:
                state.operations_total += 1
                self._record_latency_locked(state, duration_ms)
                if success:
                    state.operations_succeeded += 1
                    state.last_success_at = now_ts
                    state.consecutive_successes += 1
                    state.consecutive_failures = 0
                else:
                    state.operations_failed += 1
                    state.last_failure_at = now_ts
                    state.last_error_category = err_cat
                    state.consecutive_failures += 1
                    state.consecutive_successes = 0
                state.recent_outcomes.append(
                    _RecentOutcome(
                        timestamp=now_ts,
                        success=success,
                        retry_count=max(0, attempts - 1),
                        rate_limited=(status_code == 429 or isinstance(error, ProviderRateLimitError)),
                        error_category=err_cat,
                    )
                )

        if standalone_http_call:
            cache_lbl = "hit" if from_cache else ("coalesced" if coalesced else "miss")
            log_provider_operation(
                provider=provider_name or provider_key,
                operation="http_fetch",
                duration_ms=duration_ms,
                outcome="success" if success else "failure",
                cache_status=cache_lbl,
                retry_count=max(0, attempts - 1),
                error_category=err_cat,
            )

    def record_operation_outcome(
        self,
        *,
        provider_key: str,
        provider_name: str,
        source_type: DataSourceType,
        operation_name: str,
        duration_ms: float,
        success: bool,
        error: Optional[BaseException] = None,
        trace: Optional[_ActiveOperationTrace] = None,
    ) -> None:
        """Record a logical provider ingestion operation (never double-counted on retries)."""
        now_ts = _ensure_utc(self._utc_now())
        err_cat = classify_exception_category(error) if not success else None
        retries = trace.retry_count if trace is not None else 0
        rate_limited = (
            (trace is not None and trace.rate_limit_count > 0)
            or isinstance(error, ProviderRateLimitError)
        )
        completeness_status = trace.completeness_status if trace is not None else None
        completeness_ratio = trace.completeness_ratio if trace is not None else None
        cache_status = trace.resolved_cache_status() if trace is not None else "none"

        with self._lock:
            state = self._get_or_create_state_locked(
                provider_key,
                provider_name=provider_name,
                source_type=source_type,
            )
            state.operations_total += 1
            self._record_latency_locked(state, duration_ms)

            if success:
                state.operations_succeeded += 1
                state.last_success_at = now_ts
                state.consecutive_successes += 1
                state.consecutive_failures = 0
            else:
                state.operations_failed += 1
                state.last_failure_at = now_ts
                state.last_error_category = err_cat
                state.consecutive_failures += 1
                state.consecutive_successes = 0

            if trace is not None and trace.chunk_count > 0:
                state.era5_chunks_total += trace.chunk_count
                state.era5_chunks_succeeded += trace.chunks_succeeded
                state.era5_chunks_failed += trace.chunks_failed

            if completeness_status is not None:
                state.era5_last_completeness_status = completeness_status
                state.era5_last_completeness_ratio = completeness_ratio
                if completeness_status == "COMPLETE":
                    state.era5_complete_series_total += 1
                elif completeness_status == "PARTIAL":
                    state.era5_partial_series_total += 1

            state.recent_outcomes.append(
                _RecentOutcome(
                    timestamp=now_ts,
                    success=success,
                    retry_count=retries,
                    rate_limited=rate_limited,
                    error_category=err_cat,
                )
            )

        log_provider_operation(
            provider=state.descriptor.provider_name,
            operation=operation_name,
            duration_ms=duration_ms,
            outcome="success" if success else "failure",
            cache_status=cache_status,
            retry_count=retries,
            error_category=err_cat,
            completeness_status=completeness_status,
        )

    @staticmethod
    def _record_latency_locked(state: _ProviderMetricState, duration_ms: float) -> None:
        val = max(0.0, round(duration_ms, 3))
        state.latency_count += 1
        state.latency_sum_ms += val
        state.latency_last_ms = val
        state.latency_min_ms = val if state.latency_min_ms is None else min(state.latency_min_ms, val)
        state.latency_max_ms = val if state.latency_max_ms is None else max(state.latency_max_ms, val)

    def snapshot_provider(
        self,
        provider_key: str,
        *,
        cache_stats: Optional[CacheStats] = None,
        circuit_breaker: Optional[CircuitBreakerSnapshot] = None,
    ) -> ProviderTelemetrySnapshot:
        """Build a bounded immutable telemetry & health snapshot for one provider."""
        now_ts = _ensure_utc(self._utc_now())
        with self._lock:
            state = self._get_or_create_state_locked(provider_key)
            recent_tuple = tuple(state.recent_outcomes)
            avg_ms = (
                round(state.latency_sum_ms / state.latency_count, 3)
                if state.latency_count > 0
                else None
            )
            health, reasons, recent_ok, recent_err, warnings = evaluate_provider_health(
                now_utc=now_ts,
                operations_total=state.operations_total,
                http_requests_total=state.http_requests_total,
                last_success_at=state.last_success_at,
                last_failure_at=state.last_failure_at,
                consecutive_failures=state.consecutive_failures,
                recent_outcomes=recent_tuple,
                observation_window_seconds=self._observation_window_seconds,
                stale_after_seconds=self._stale_after_seconds,
                last_error_category=state.last_error_category,
                era5_last_completeness_status=state.era5_last_completeness_status,
            )

            return ProviderTelemetrySnapshot(
                provider_key=state.descriptor.provider_key,
                provider_name=state.descriptor.provider_name,
                source_type=state.descriptor.source_type,
                health_status=health,
                status_reasons=reasons,
                last_success_at=state.last_success_at,
                last_failure_at=state.last_failure_at,
                operations_total=state.operations_total,
                operations_succeeded=state.operations_succeeded,
                operations_failed=state.operations_failed,
                recent_success_count=recent_ok,
                recent_failure_count=recent_err,
                http_requests_total=state.http_requests_total,
                http_attempts_total=state.http_attempts_total,
                retry_attempts_total=state.retry_attempts_total,
                retry_exhausted_total=state.retry_exhausted_total,
                timeout_errors_total=state.timeout_errors_total,
                connection_errors_total=state.connection_errors_total,
                rate_limit_429_total=state.rate_limit_429_total,
                retryable_http_errors_total=state.retryable_http_errors_total,
                response_size_rejections_total=state.response_size_rejections_total,
                cache_hits_total=state.cache_hits_total,
                cache_misses_total=state.cache_misses_total,
                cache_coalesced_total=state.cache_coalesced_total,
                latency_sample_count=state.latency_count,
                latency_avg_ms=avg_ms,
                latency_min_ms=state.latency_min_ms,
                latency_max_ms=state.latency_max_ms,
                latency_last_ms=state.latency_last_ms,
                era5_chunks_total=state.era5_chunks_total,
                era5_chunks_succeeded=state.era5_chunks_succeeded,
                era5_chunks_failed=state.era5_chunks_failed,
                era5_complete_series_total=state.era5_complete_series_total,
                era5_partial_series_total=state.era5_partial_series_total,
                era5_last_completeness_status=state.era5_last_completeness_status,
                era5_last_completeness_ratio=state.era5_last_completeness_ratio,
                last_error_category=state.last_error_category,
                warnings=warnings,
                cache_stats=cache_stats,
                circuit_breaker=circuit_breaker,
            )

    def snapshot_all(
        self,
        *,
        cache_stats_by_provider: Optional[Dict[str, CacheStats]] = None,
        circuit_breakers_by_provider: Optional[Dict[str, CircuitBreakerSnapshot]] = None,
    ) -> List[ProviderTelemetrySnapshot]:
        """Return telemetry & health snapshots for all known providers in stable order."""
        with self._lock:
            keys = list(self._states.keys())
        cache_map = cache_stats_by_provider or {}
        cb_map = circuit_breakers_by_provider or {}
        return [
            self.snapshot_provider(
                key,
                cache_stats=cache_map.get(key),
                circuit_breaker=cb_map.get(key),
            )
            for key in keys
        ]

    def reset(self) -> None:
        """Reset all collected provider telemetry cleanly (used on shutdown/test teardown)."""
        with self._lock:
            self._states = {
                desc.provider_key: _ProviderMetricState(descriptor=desc)
                for desc in CANONICAL_PROVIDERS
            }
