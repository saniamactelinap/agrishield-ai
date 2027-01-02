"""Thread/async-safe per-provider circuit breaker with monotonic recovery timeouts and trial limits."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import math
import threading
import time
from typing import Callable, Dict, Optional

from app.core.config import Settings, settings
from app.core.request_context import get_logger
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
from app.ingestion.response_cache import ProviderCacheRegistry


logger = get_logger("agrishield.circuit_breaker")

MonotonicClockFn = Callable[[], float]
UtcNowFn = Callable[[], datetime]


class CircuitState(str, Enum):
    """Operational circuit breaker states governing upstream request admission."""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class CircuitBreakerConfig:
    """Validated immutable configuration parameters for a provider CircuitBreaker."""

    enabled: bool = True
    failure_threshold: int = 5
    recovery_timeout_seconds: float = 30.0
    half_open_max_calls: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be boolean.")
        if isinstance(self.failure_threshold, bool) or self.failure_threshold < 1:
            raise ValueError("failure_threshold must be a positive integer (>= 1).")
        if (
            isinstance(self.recovery_timeout_seconds, bool)
            or not math.isfinite(self.recovery_timeout_seconds)
            or self.recovery_timeout_seconds <= 0.0
        ):
            raise ValueError("recovery_timeout_seconds must be finite and positive (> 0).")
        if isinstance(self.half_open_max_calls, bool) or self.half_open_max_calls < 1:
            raise ValueError("half_open_max_calls must be a positive integer (>= 1).")

    @classmethod
    def from_settings(cls, app_settings: Optional[Settings] = None) -> "CircuitBreakerConfig":
        """Construct CircuitBreakerConfig from central Pydantic Settings."""
        cfg = app_settings or settings
        return cls(
            enabled=cfg.PROVIDER_CIRCUIT_BREAKER_ENABLED,
            failure_threshold=cfg.PROVIDER_CIRCUIT_FAILURE_THRESHOLD,
            recovery_timeout_seconds=cfg.PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS,
            half_open_max_calls=cfg.PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS,
        )


@dataclass(frozen=True)
class CircuitPermit:
    """Execution permit returned by ``before_call()`` binding a request to its admission state."""

    state_at_acquire: CircuitState
    enabled: bool
    released: bool = False


@dataclass(frozen=True)
class CircuitBreakerSnapshot:
    """Immutable diagnostics view of a provider's circuit breaker state and counters."""

    provider_key: str
    provider_name: str
    enabled: bool
    state: CircuitState
    consecutive_failures: int
    failure_threshold: int
    recovery_timeout_seconds: float
    half_open_max_calls: int
    half_open_in_flight: int
    total_opens: int
    total_half_open_transitions: int
    successful_recoveries_total: int
    rejected_while_open_total: int
    last_state_change_at: Optional[datetime]
    recovery_eligible: bool


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_circuit_countable_failure(exc: BaseException) -> bool:
    """Return True strictly for upstream availability/transport failures that should trip a breaker.

    Excludes caller cancellation, validation errors, bad user inputs, missing coordinates,
    and circuit-open rejections themselves.
    """
    if isinstance(exc, (asyncio.CancelledError, ProviderCircuitOpenError)):
        return False
    if isinstance(
        exc,
        (
            ProviderTimeoutError,
            ProviderConnectionError,
            ProviderRateLimitError,
            ResponseSizeLimitError,
        ),
    ):
        return True
    if isinstance(exc, (ProviderAuthenticationError, ProviderAccessVerificationError)):
        return True
    if isinstance(exc, SchemaNormalizationError):
        return False
    if isinstance(exc, DataExtractionError):
        status_code = exc.details.get("status_code") if isinstance(exc.details, dict) else None
        # Only count HTTP 5xx server/gateway errors or unexpected content/JSON upstream failures;
        # exclude local client validation (no status_code) and HTTP 400/404/422 client errors.
        if status_code is None:
            return False
        return int(status_code) >= 500
    return False


class CircuitBreaker:
    """Per-provider stateful circuit breaker using monotonic clocks and thread/async locking."""

    def __init__(
        self,
        *,
        provider_key: str,
        provider_name: str,
        config: Optional[CircuitBreakerConfig] = None,
        mono_clock: Optional[MonotonicClockFn] = None,
        utc_now: Optional[UtcNowFn] = None,
    ) -> None:
        self._provider_key = provider_key.strip() or provider_name.strip()
        self._provider_name = provider_name.strip() or provider_key.strip()
        self._config = config or CircuitBreakerConfig.from_settings()
        self._mono_clock: MonotonicClockFn = mono_clock or time.monotonic
        self._utc_now: UtcNowFn = utc_now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

        self._state: CircuitState = CircuitState.CLOSED
        self._consecutive_failures: int = 0
        self._opened_at_monotonic: Optional[float] = None
        self._half_open_in_flight: int = 0

        self._total_opens: int = 0
        self._total_half_open_transitions: int = 0
        self._successful_recoveries_total: int = 0
        self._rejected_while_open_total: int = 0
        self._last_state_change_at: Optional[datetime] = None

    @property
    def provider_key(self) -> str:
        return self._provider_key

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def config(self) -> CircuitBreakerConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def state(self) -> CircuitState:
        with self._lock:
            return self._state

    def before_call(self) -> CircuitPermit:
        """Authorize an upstream HTTP call or raise ``ProviderCircuitOpenError`` cleanly."""
        with self._lock:
            if not self._config.enabled:
                return CircuitPermit(state_at_acquire=CircuitState.CLOSED, enabled=False)

            if self._state == CircuitState.CLOSED:
                return CircuitPermit(state_at_acquire=CircuitState.CLOSED, enabled=True)

            if self._state == CircuitState.OPEN:
                now_mono = self._mono_clock()
                opened_at = self._opened_at_monotonic if self._opened_at_monotonic is not None else now_mono
                elapsed = max(0.0, now_mono - opened_at)
                if elapsed < self._config.recovery_timeout_seconds:
                    self._rejected_while_open_total += 1
                    retry_after = max(0.0, self._config.recovery_timeout_seconds - elapsed)
                    raise ProviderCircuitOpenError(
                        message=(
                            f"Circuit breaker for {self._provider_name} is OPEN; "
                            f"recovery trial eligible in {retry_after:.1f}s."
                        ),
                        provider_name=self._provider_name,
                        retry_after_seconds=retry_after,
                        circuit_state=CircuitState.OPEN.value,
                    )

                # Transition OPEN -> HALF_OPEN for controlled recovery trial
                self._state = CircuitState.HALF_OPEN
                self._half_open_in_flight = 1
                self._total_half_open_transitions += 1
                self._last_state_change_at = _ensure_utc(self._utc_now())
                logger.info(
                    "Circuit breaker transitioned OPEN -> HALF_OPEN | provider=%s max_trials=%s",
                    self._provider_name,
                    self._config.half_open_max_calls,
                )
                return CircuitPermit(state_at_acquire=CircuitState.HALF_OPEN, enabled=True)

            # HALF_OPEN: enforce strict concurrent trial cap
            if self._half_open_in_flight >= self._config.half_open_max_calls:
                self._rejected_while_open_total += 1
                raise ProviderCircuitOpenError(
                    message=(
                        f"Circuit breaker for {self._provider_name} is HALF_OPEN and "
                        "trial call capacity is exhausted."
                    ),
                    provider_name=self._provider_name,
                    retry_after_seconds=None,
                    circuit_state=CircuitState.HALF_OPEN.value,
                )

            self._half_open_in_flight += 1
            return CircuitPermit(state_at_acquire=CircuitState.HALF_OPEN, enabled=True)

    def record_success(self, permit: CircuitPermit) -> None:
        """Record a successful live upstream call (never invoked on cache hits)."""
        if not permit.enabled:
            return
        with self._lock:
            if permit.state_at_acquire == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                if self._state == CircuitState.HALF_OPEN:
                    self._state = CircuitState.CLOSED
                    self._consecutive_failures = 0
                    self._opened_at_monotonic = None
                    self._half_open_in_flight = 0
                    self._successful_recoveries_total += 1
                    self._last_state_change_at = _ensure_utc(self._utc_now())
                    logger.info(
                        "Circuit breaker recovered HALF_OPEN -> CLOSED | provider=%s",
                        self._provider_name,
                    )
                return

            if self._state == CircuitState.CLOSED:
                self._consecutive_failures = 0

    def record_failure(self, permit: CircuitPermit, exc: BaseException) -> None:
        """Record an upstream call exception, opening the breaker only on countable failures."""
        if not permit.enabled:
            return
        if not is_circuit_countable_failure(exc):
            self.record_cancelled(permit)
            return

        with self._lock:
            now_mono = self._mono_clock()
            now_utc = _ensure_utc(self._utc_now())

            if permit.state_at_acquire == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                if self._state in (CircuitState.HALF_OPEN, CircuitState.CLOSED):
                    self._state = CircuitState.OPEN
                    self._consecutive_failures += 1
                    self._opened_at_monotonic = now_mono
                    self._half_open_in_flight = 0
                    self._total_opens += 1
                    self._last_state_change_at = now_utc
                    logger.warning(
                        "Circuit breaker reopened HALF_OPEN -> OPEN | provider=%s",
                        self._provider_name,
                    )
                return

            if self._state == CircuitState.CLOSED:
                self._consecutive_failures += 1
                if self._consecutive_failures >= self._config.failure_threshold:
                    self._state = CircuitState.OPEN
                    self._opened_at_monotonic = now_mono
                    self._total_opens += 1
                    self._last_state_change_at = now_utc
                    logger.warning(
                        "Circuit breaker tripped CLOSED -> OPEN | provider=%s consecutive_failures=%s threshold=%s",
                        self._provider_name,
                        self._consecutive_failures,
                        self._config.failure_threshold,
                    )

    def record_cancelled(self, permit: CircuitPermit) -> None:
        """Release a half-open permit without counting a failure when caller cancels or validation rejects."""
        if not permit.enabled:
            return
        with self._lock:
            if permit.state_at_acquire == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)

    def snapshot(self) -> CircuitBreakerSnapshot:
        """Return an immutable snapshot of state, counters, and current recovery eligibility."""
        with self._lock:
            recovery_eligible = False
            if self._config.enabled:
                if self._state == CircuitState.HALF_OPEN:
                    recovery_eligible = True
                elif self._state == CircuitState.OPEN and self._opened_at_monotonic is not None:
                    elapsed = self._mono_clock() - self._opened_at_monotonic
                    recovery_eligible = elapsed >= self._config.recovery_timeout_seconds

            return CircuitBreakerSnapshot(
                provider_key=self._provider_key,
                provider_name=self._provider_name,
                enabled=self._config.enabled,
                state=self._state,
                consecutive_failures=self._consecutive_failures,
                failure_threshold=self._config.failure_threshold,
                recovery_timeout_seconds=self._config.recovery_timeout_seconds,
                half_open_max_calls=self._config.half_open_max_calls,
                half_open_in_flight=self._half_open_in_flight,
                total_opens=self._total_opens,
                total_half_open_transitions=self._total_half_open_transitions,
                successful_recoveries_total=self._successful_recoveries_total,
                rejected_while_open_total=self._rejected_while_open_total,
                last_state_change_at=self._last_state_change_at,
                recovery_eligible=recovery_eligible,
            )

    def reset(self) -> None:
        """Reset breaker state and counters cleanly (used on shutdown/test teardown)."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._opened_at_monotonic = None
            self._half_open_in_flight = 0
            self._total_opens = 0
            self._total_half_open_transitions = 0
            self._successful_recoveries_total = 0
            self._rejected_while_open_total = 0
            self._last_state_change_at = None


class ProviderCircuitBreakerRegistry:
    """Process-local registry maintaining isolated CircuitBreaker instances per external provider."""

    def __init__(
        self,
        *,
        app_settings: Optional[Settings] = None,
        mono_clock: Optional[MonotonicClockFn] = None,
        utc_now: Optional[UtcNowFn] = None,
    ) -> None:
        cfg = app_settings or settings
        self._config = CircuitBreakerConfig.from_settings(cfg)
        self._mono_clock = mono_clock
        self._utc_now = utc_now
        self._lock = threading.Lock()
        self._breakers: Dict[str, CircuitBreaker] = {
            ProviderCacheRegistry.FORECAST_SCOPE: CircuitBreaker(
                provider_key=ProviderCacheRegistry.FORECAST_SCOPE,
                provider_name="Open-Meteo Forecast",
                config=self._config,
                mono_clock=mono_clock,
                utc_now=utc_now,
            ),
            ProviderCacheRegistry.ERA5_SCOPE: CircuitBreaker(
                provider_key=ProviderCacheRegistry.ERA5_SCOPE,
                provider_name="Open-Meteo ERA5 Historical",
                config=self._config,
                mono_clock=mono_clock,
                utc_now=utc_now,
            ),
            ProviderCacheRegistry.SOILGRIDS_SCOPE: CircuitBreaker(
                provider_key=ProviderCacheRegistry.SOILGRIDS_SCOPE,
                provider_name="ISRIC SoilGrids v2.0",
                config=self._config,
                mono_clock=mono_clock,
                utc_now=utc_now,
            ),
        }

    def get_breaker(self, scope: str, *, provider_name: Optional[str] = None) -> CircuitBreaker:
        """Return the isolated CircuitBreaker for ``scope``."""
        clean = scope.strip() or "unknown"
        with self._lock:
            breaker = self._breakers.get(clean)
            if breaker is None:
                breaker = CircuitBreaker(
                    provider_key=clean,
                    provider_name=provider_name or clean,
                    config=self._config,
                    mono_clock=self._mono_clock,
                    utc_now=self._utc_now,
                )
                self._breakers[clean] = breaker
            return breaker

    @property
    def forecast(self) -> CircuitBreaker:
        return self.get_breaker(ProviderCacheRegistry.FORECAST_SCOPE)

    @property
    def era5(self) -> CircuitBreaker:
        return self.get_breaker(ProviderCacheRegistry.ERA5_SCOPE)

    @property
    def soilgrids(self) -> CircuitBreaker:
        return self.get_breaker(ProviderCacheRegistry.SOILGRIDS_SCOPE)

    def snapshots(self) -> Dict[str, CircuitBreakerSnapshot]:
        with self._lock:
            items = list(self._breakers.items())
        return {key: breaker.snapshot() for key, breaker in items}

    def reset_all(self) -> None:
        with self._lock:
            breakers = list(self._breakers.values())
        for breaker in breakers:
            breaker.reset()
