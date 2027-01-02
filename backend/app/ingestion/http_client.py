"""Shared asynchronous HTTPX client infrastructure and connection pooling for ingestion providers."""

import asyncio
from datetime import datetime, timezone
import time
from types import TracebackType
from typing import Any, Callable, Dict, Optional, Sequence, Tuple, Type
import httpx

from app.core.config import Settings, settings
from app.core.request_context import get_logger
from app.ingestion.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ResponseSizeLimitError,
)
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.response_cache import (
    BoundedResponseCache,
    CacheMetadata,
    CachedJsonResult,
    build_provider_cache_key,
)
from app.ingestion.response_safety import (
    DEFAULT_MAX_JSON_NESTING_DEPTH,
    extract_error_reason_from_bytes,
    parse_safe_json_object,
    read_bounded_error_bytes,
    read_bounded_stream_bytes,
    validate_json_content_type,
)
from app.ingestion.retry import (
    JitterRngFn,
    NowFn,
    RetryPolicy,
    SleepFn,
    compute_backoff_delay,
    parse_retry_after,
    sleep_with_policy,
)


logger = get_logger("agrishield.http_client")
ApiErrorExtractor = Callable[[Dict[str, Any]], Optional[str]]
SAFE_CACHEABLE_METHODS = frozenset({"GET", "HEAD"})


def build_http_limits(app_settings: Optional[Settings] = None) -> httpx.Limits:
    """Construct HTTPX connection pool limits from validated application settings."""
    cfg = app_settings or settings
    return httpx.Limits(
        max_connections=cfg.HTTP_MAX_CONNECTIONS,
        max_keepalive_connections=cfg.HTTP_MAX_KEEPALIVE_CONNECTIONS,
    )


def build_http_timeout(
    connect_timeout_seconds: float,
    read_timeout_seconds: float,
) -> httpx.Timeout:
    """Build explicit connect, read, write, and pool HTTPX timeouts."""
    return httpx.Timeout(
        connect=connect_timeout_seconds,
        read=read_timeout_seconds,
        write=read_timeout_seconds,
        pool=connect_timeout_seconds,
    )


def create_shared_http_client(
    *,
    app_settings: Optional[Settings] = None,
    connect_timeout_seconds: Optional[float] = None,
    read_timeout_seconds: Optional[float] = None,
    headers: Optional[Dict[str, str]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> httpx.AsyncClient:
    """Create a pooled ``httpx.AsyncClient`` configured from central application settings."""
    cfg = app_settings or settings
    connect_s = (
        connect_timeout_seconds
        if connect_timeout_seconds is not None
        else cfg.OPEN_METEO_CONNECT_TIMEOUT_SECONDS
    )
    read_s = (
        read_timeout_seconds
        if read_timeout_seconds is not None
        else cfg.OPEN_METEO_READ_TIMEOUT_SECONDS
    )
    client_kwargs: Dict[str, Any] = {
        "limits": build_http_limits(cfg),
        "timeout": build_http_timeout(connect_s, read_s),
    }
    if headers:
        client_kwargs["headers"] = dict(headers)
    if transport is not None:
        client_kwargs["transport"] = transport
    return httpx.AsyncClient(**client_kwargs)


def parse_retry_after_seconds(
    header_value: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Parse numeric or HTTP-date ``Retry-After`` header values into non-negative seconds."""
    return parse_retry_after(header_value, now=now)


def extract_error_reason(
    response: httpx.Response,
    *,
    json_keys: Sequence[str] = ("reason", "detail", "message"),
) -> str:
    """Extract a concise sanitized error message from an upstream HTTP error response."""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            for key in json_keys:
                value = payload.get(key)
                if value is not None and str(value).strip():
                    return str(value)[:256]
    except ValueError:
        pass
    text = response.text.strip()
    return text[:256] if text else f"HTTP {response.status_code}"


class SharedHttpClient:
    """Reusable async HTTP client wrapper with pooling, timeouts, and exception translation.

    Supports three safe lifecycle modes without mutating global request state:
    1. Injected caller/lifespan ``client``: reuses the external client and never closes it.
    2. Managed context (`async with SharedHttpClient(...)`): creates one pooled client
       for the context lifetime and closes it cleanly on exit.
    3. Standalone one-shot call: creates and immediately closes a bounded ``AsyncClient``
       when neither an external client nor an open context is active.
    """

    def __init__(
        self,
        *,
        provider_name: str,
        connect_timeout_seconds: float,
        read_timeout_seconds: float,
        user_agent: str,
        client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        app_settings: Optional[Settings] = None,
        api_error_extractor: Optional[ApiErrorExtractor] = None,
        rate_limit_message: Optional[str] = None,
        error_reason_keys: Sequence[str] = ("reason", "detail", "message"),
        retry_policy: Optional[RetryPolicy] = None,
        sleep_fn: Optional[SleepFn] = None,
        jitter_rng: Optional[JitterRngFn] = None,
        now_fn: Optional[NowFn] = None,
        response_cache: Optional[BoundedResponseCache] = None,
        cache_ttl_seconds: float = 0.0,
        cache_namespace: Optional[str] = None,
        max_response_bytes: Optional[int] = None,
        max_json_nesting_depth: int = DEFAULT_MAX_JSON_NESTING_DEPTH,
        metrics_registry: Optional[ProviderMetricsRegistry] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        self.provider_name = provider_name
        self._connect_timeout_seconds = connect_timeout_seconds
        self._read_timeout_seconds = read_timeout_seconds
        self._user_agent = user_agent
        self._injected_client = client
        self._transport = transport
        self._settings = app_settings or settings
        self._api_error_extractor = api_error_extractor
        self._rate_limit_message = rate_limit_message
        self._error_reason_keys = tuple(error_reason_keys)
        self._retry_policy = retry_policy or RetryPolicy.from_settings(self._settings)
        self._sleep_fn = sleep_fn
        self._jitter_rng = jitter_rng
        self._now_fn: NowFn = now_fn or (lambda: datetime.now(timezone.utc))
        self._response_cache = response_cache
        self._cache_ttl_seconds = float(cache_ttl_seconds)
        self._cache_namespace = (cache_namespace or provider_name).strip()
        resolved_max_bytes = (
            self._settings.HTTP_MAX_RESPONSE_BYTES
            if max_response_bytes is None
            else max_response_bytes
        )
        if isinstance(resolved_max_bytes, bool) or resolved_max_bytes < 1:
            raise ValueError("max_response_bytes must be a positive integer (>= 1).")
        self._max_response_bytes: int = int(resolved_max_bytes)
        if isinstance(max_json_nesting_depth, bool) or max_json_nesting_depth < 1:
            raise ValueError("max_json_nesting_depth must be a positive integer (>= 1).")
        self._max_json_nesting_depth: int = int(max_json_nesting_depth)
        self._metrics = metrics_registry
        self._circuit_breaker = circuit_breaker
        self._owned_client: Optional[httpx.AsyncClient] = None

    @property
    def circuit_breaker(self) -> Optional[CircuitBreaker]:
        """Return the optional per-provider CircuitBreaker bound to this client."""
        return self._circuit_breaker

    @property
    def metrics_registry(self) -> Optional[ProviderMetricsRegistry]:
        """Return the optional ProviderMetricsRegistry attached to this client."""
        return self._metrics

    @property
    def max_response_bytes(self) -> int:
        """Return configured maximum permitted upstream response body size in bytes."""
        return self._max_response_bytes

    @property
    def retry_policy(self) -> RetryPolicy:
        """Return the active bounded RetryPolicy for this client."""
        return self._retry_policy

    @property
    def response_cache(self) -> Optional[BoundedResponseCache]:
        """Return the optional BoundedResponseCache bound to this client."""
        return self._response_cache

    @property
    def cache_ttl_seconds(self) -> float:
        """Return configured response cache TTL in seconds (0 disables caching)."""
        return self._cache_ttl_seconds

    @property
    def is_using_injected_client(self) -> bool:
        """Return True when configured with a caller- or lifespan-owned AsyncClient."""
        return self._injected_client is not None

    def build_timeout(self) -> httpx.Timeout:
        """Return configured HTTPX timeout settings for this provider."""
        return build_http_timeout(
            self._connect_timeout_seconds,
            self._read_timeout_seconds,
        )

    def build_headers(self) -> Dict[str, str]:
        """Return standard HTTP request headers preserving provider User-Agent."""
        return {
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }

    def _create_pooled_client(self) -> httpx.AsyncClient:
        return create_shared_http_client(
            app_settings=self._settings,
            connect_timeout_seconds=self._connect_timeout_seconds,
            read_timeout_seconds=self._read_timeout_seconds,
            headers=self.build_headers(),
            transport=self._transport,
        )

    async def __aenter__(self) -> "SharedHttpClient":
        if self._injected_client is None and (
            self._owned_client is None or self._owned_client.is_closed
        ):
            self._owned_client = self._create_pooled_client()
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close only a client owned by this wrapper; caller-injected clients remain open."""
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None

    async def _stream_single_attempt(
        self,
        client: httpx.AsyncClient,
        http_method: str,
        url: str,
        *,
        params: Optional[Any],
        timeout: httpx.Timeout,
        headers: Dict[str, str],
        policy: RetryPolicy,
        method_retryable: bool,
        has_next_attempt: bool,
        attempt: int,
        remaining_budget: float,
    ) -> Tuple[str, Any, Any]:
        """Open a streamed HTTP request, enforce retry/safety bounds before full buffering, and close cleanly."""
        async with client.stream(
            http_method,
            url,
            params=params,
            timeout=timeout,
            headers=headers,
        ) as response:
            status_code = response.status_code

            if (
                policy.is_status_retryable(status_code)
                and method_retryable
                and has_next_attempt
            ):
                retry_after: Optional[float] = None
                raw_retry_after = response.headers.get("Retry-After")
                if raw_retry_after is not None:
                    retry_after = parse_retry_after(raw_retry_after, now=self._now_fn())
                delay = compute_backoff_delay(
                    attempt,
                    policy,
                    remaining_budget_seconds=remaining_budget,
                    retry_after_seconds=retry_after,
                    jitter_rng=self._jitter_rng,
                )
                if delay is not None:
                    return ("retry", delay, status_code)

            if status_code in (401, 403):
                raise ProviderAuthenticationError(
                    message=f"Authentication or authorization failed (HTTP {status_code}).",
                    provider_name=self.provider_name,
                    details={"status_code": status_code},
                )

            if status_code == 429:
                retry_after = parse_retry_after(
                    response.headers.get("Retry-After"),
                    now=self._now_fn(),
                )
                msg = self._rate_limit_message or (
                    f"{self.provider_name} rate limit exceeded (HTTP 429)."
                )
                raise ProviderRateLimitError(
                    message=msg,
                    provider_name=self.provider_name,
                    retry_after_seconds=retry_after,
                    details={"status_code": status_code},
                )

            content_type = response.headers.get("content-type")
            if status_code >= 400:
                err_bytes = await read_bounded_error_bytes(
                    response,
                    max_bytes=self._max_response_bytes,
                )
                reason = extract_error_reason_from_bytes(
                    err_bytes,
                    status_code=status_code,
                    content_type=content_type,
                    json_keys=self._error_reason_keys,
                )
                raise DataExtractionError(
                    message=f"{self.provider_name} API request failed (HTTP {status_code}): {reason}",
                    provider_name=self.provider_name,
                    details={"status_code": status_code, "reason": reason},
                )

            # Successful HTTP response: validate Content-Type before streaming full payload
            validate_json_content_type(content_type, provider_name=self.provider_name)
            raw_bytes = await read_bounded_stream_bytes(
                response,
                max_bytes=self._max_response_bytes,
                provider_name=self.provider_name,
            )
            return ("ok", raw_bytes, content_type)

    async def _send_and_stream_attempt(
        self,
        http_method: str,
        url: str,
        *,
        params: Optional[Any],
        timeout: httpx.Timeout,
        headers: Dict[str, str],
        policy: RetryPolicy,
        method_retryable: bool,
        has_next_attempt: bool,
        attempt: int,
        remaining_budget: float,
    ) -> Tuple[str, Any, Any]:
        active_client = self._injected_client or self._owned_client
        if active_client is not None and not active_client.is_closed:
            return await self._stream_single_attempt(
                active_client,
                http_method,
                url,
                params=params,
                timeout=timeout,
                headers=headers,
                policy=policy,
                method_retryable=method_retryable,
                has_next_attempt=has_next_attempt,
                attempt=attempt,
                remaining_budget=remaining_budget,
            )

        async with self._create_pooled_client() as ephemeral_client:
            return await self._stream_single_attempt(
                ephemeral_client,
                http_method,
                url,
                params=params,
                timeout=timeout,
                headers=headers,
                policy=policy,
                method_retryable=method_retryable,
                has_next_attempt=has_next_attempt,
                attempt=attempt,
                remaining_budget=remaining_budget,
            )

    def _validate_and_decode_json_bytes(
        self,
        raw_bytes: bytes,
        *,
        content_type: Optional[str],
    ) -> Dict[str, Any]:
        payload = parse_safe_json_object(
            raw_bytes,
            provider_name=self.provider_name,
            content_type=content_type,
            max_nesting_depth=self._max_json_nesting_depth,
        )
        if self._api_error_extractor is not None:
            api_error = self._api_error_extractor(payload)
            if api_error is not None:
                raise DataExtractionError(
                    message=f"{self.provider_name} returned an API error: {api_error}",
                    provider_name=self.provider_name,
                    details={"reason": api_error},
                )
        return payload

    async def _execute_json_request_with_retry(
        self,
        url: str,
        *,
        params: Optional[Any],
        http_method: str,
    ) -> tuple[Dict[str, Any], datetime]:
        """Execute HTTP request with bounded retry/backoff and streaming safety validation."""
        timeout = self.build_timeout()
        headers = self.build_headers()
        policy = self._retry_policy
        method_retryable = policy.is_method_retryable(http_method)
        remaining_budget = policy.max_total_seconds
        start_mono = time.perf_counter()
        attempts_used = 0

        def _record_failure(exc: BaseException, *, exhausted: bool = False) -> None:
            if self._metrics is None:
                return
            details = getattr(exc, "details", None)
            err_status = details.get("status_code") if isinstance(details, dict) else None
            self._metrics.record_http_call_completion(
                self._cache_namespace,
                attempts=max(1, attempts_used),
                duration_ms=(time.perf_counter() - start_mono) * 1000.0,
                success=False,
                status_code=err_status,
                error=exc,
                retry_exhausted=exhausted,
                provider_name=self.provider_name,
            )

        for attempt in range(policy.max_attempts):
            attempts_used = attempt + 1
            has_next_attempt = (attempt + 1) < policy.max_attempts
            try:
                outcome, first, second = await self._send_and_stream_attempt(
                    http_method,
                    url,
                    params=params,
                    timeout=timeout,
                    headers=headers,
                    policy=policy,
                    method_retryable=method_retryable,
                    has_next_attempt=has_next_attempt,
                    attempt=attempt,
                    remaining_budget=remaining_budget,
                )
            except httpx.TimeoutException as exc:
                if method_retryable and has_next_attempt:
                    delay = compute_backoff_delay(
                        attempt,
                        policy,
                        remaining_budget_seconds=remaining_budget,
                        jitter_rng=self._jitter_rng,
                    )
                    if delay is not None:
                        remaining_budget -= delay
                        if self._metrics is not None:
                            self._metrics.record_http_retry_signal(
                                self._cache_namespace,
                                is_timeout=True,
                                provider_name=self.provider_name,
                            )
                        logger.warning(
                            "Retrying %s after timeout | attempt=%s/%s delay_s=%.3f",
                            self.provider_name,
                            attempt + 1,
                            policy.max_attempts,
                            delay,
                        )
                        await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                        continue
                err = ProviderTimeoutError(
                    message=f"Request to {self.provider_name} timed out: {exc}",
                    provider_name=self.provider_name,
                )
                _record_failure(err, exhausted=(method_retryable and policy.max_attempts > 1))
                raise err from exc
            except httpx.RequestError as exc:
                if method_retryable and has_next_attempt:
                    delay = compute_backoff_delay(
                        attempt,
                        policy,
                        remaining_budget_seconds=remaining_budget,
                        jitter_rng=self._jitter_rng,
                    )
                    if delay is not None:
                        remaining_budget -= delay
                        if self._metrics is not None:
                            self._metrics.record_http_retry_signal(
                                self._cache_namespace,
                                is_connection_error=True,
                                provider_name=self.provider_name,
                            )
                        logger.warning(
                            "Retrying %s after connection error | attempt=%s/%s delay_s=%.3f",
                            self.provider_name,
                            attempt + 1,
                            policy.max_attempts,
                            delay,
                        )
                        await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                        continue
                err = ProviderConnectionError(
                    message=f"Network failure while contacting {self.provider_name}: {exc}",
                    provider_name=self.provider_name,
                )
                _record_failure(err, exhausted=(method_retryable and policy.max_attempts > 1))
                raise err from exc
            except Exception as exc:
                was_exhausted = (
                    isinstance(exc, ProviderRateLimitError) or (attempts_used > 1)
                ) and method_retryable and policy.max_attempts > 1
                _record_failure(exc, exhausted=was_exhausted)
                raise

            if outcome == "retry":
                delay = float(first)
                retry_status = int(second)
                remaining_budget -= delay
                if self._metrics is not None:
                    self._metrics.record_http_retry_signal(
                        self._cache_namespace,
                        status_code=retry_status,
                        provider_name=self.provider_name,
                    )
                logger.warning(
                    "Retrying %s after HTTP %s | attempt=%s/%s delay_s=%.3f",
                    self.provider_name,
                    retry_status,
                    attempt + 1,
                    policy.max_attempts,
                    delay,
                )
                await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                continue

            try:
                payload = self._validate_and_decode_json_bytes(
                    first,
                    content_type=second,
                )
            except Exception as exc:
                _record_failure(exc, exhausted=(attempts_used > 1))
                raise

            retrieved_at = self._now_fn()
            if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
                retrieved_at = retrieved_at.replace(tzinfo=timezone.utc)
            else:
                retrieved_at = retrieved_at.astimezone(timezone.utc)

            if self._metrics is not None:
                self._metrics.record_http_call_completion(
                    self._cache_namespace,
                    attempts=max(1, attempts_used),
                    duration_ms=(time.perf_counter() - start_mono) * 1000.0,
                    success=True,
                    status_code=200,
                    provider_name=self.provider_name,
                )
            return payload, retrieved_at

        budget_err = ProviderConnectionError(
            message=f"Exceeded retry budget while contacting {self.provider_name}.",
            provider_name=self.provider_name,
        )
        _record_failure(budget_err, exhausted=True)
        raise budget_err

    async def _execute_guarded_upstream_request(
        self,
        url: str,
        *,
        params: Optional[Any],
        http_method: str,
    ) -> tuple[Dict[str, Any], datetime]:
        """Enforce circuit breaker admission strictly around live upstream HTTP calls."""
        breaker = self._circuit_breaker
        if breaker is None:
            return await self._execute_json_request_with_retry(
                url,
                params=params,
                http_method=http_method,
            )

        permit = breaker.before_call()
        try:
            result = await self._execute_json_request_with_retry(
                url,
                params=params,
                http_method=http_method,
            )
        except asyncio.CancelledError:
            breaker.record_cancelled(permit)
            raise
        except BaseException as exc:
            breaker.record_failure(permit, exc)
            raise

        breaker.record_success(permit)
        return result

    async def get_json_with_metadata(
        self,
        url: str,
        *,
        params: Optional[Any] = None,
        method: str = "GET",
        use_cache: bool = True,
    ) -> CachedJsonResult:
        """Execute HTTP request with optional bounded response caching and return payload + timing metadata."""
        http_method = method.strip().upper()
        cache_eligible = (
            use_cache
            and self._response_cache is not None
            and self._cache_ttl_seconds > 0.0
            and http_method in SAFE_CACHEABLE_METHODS
        )

        if cache_eligible and self._response_cache is not None:
            start_mono = time.perf_counter()
            cache_key = build_provider_cache_key(
                namespace=self._cache_namespace,
                method=http_method,
                url=url,
                params=params,
            )
            res = await self._response_cache.get_or_fetch(
                key=cache_key,
                ttl_seconds=self._cache_ttl_seconds,
                provider_name=self.provider_name,
                fetcher=lambda: self._execute_guarded_upstream_request(
                    url,
                    params=params,
                    http_method=http_method,
                ),
            )
            if self._metrics is not None:
                self._metrics.record_cache_outcome(
                    self._cache_namespace,
                    from_cache=res.cache_metadata.from_cache,
                    coalesced=res.cache_metadata.coalesced,
                    cache_enabled=True,
                    provider_name=self.provider_name,
                )
                if res.cache_metadata.from_cache or res.cache_metadata.coalesced:
                    self._metrics.record_http_call_completion(
                        self._cache_namespace,
                        attempts=0,
                        duration_ms=(time.perf_counter() - start_mono) * 1000.0,
                        success=True,
                        provider_name=self.provider_name,
                        from_cache=res.cache_metadata.from_cache,
                        coalesced=res.cache_metadata.coalesced,
                    )
            return res

        if self._metrics is not None:
            self._metrics.record_cache_outcome(
                self._cache_namespace,
                from_cache=False,
                cache_enabled=False,
                provider_name=self.provider_name,
            )

        payload, retrieved_at = await self._execute_guarded_upstream_request(
            url,
            params=params,
            http_method=http_method,
        )
        return CachedJsonResult(
            payload=payload,
            cache_metadata=CacheMetadata(
                from_cache=False,
                retrieved_at=retrieved_at,
                accessed_at=retrieved_at,
                provider_name=self.provider_name,
                ttl_seconds=0.0,
                cache_key=None,
                cache_age_seconds=0.0,
                expires_in_seconds=0.0,
                coalesced=False,
            ),
        )

    async def get_json(
        self,
        url: str,
        *,
        params: Optional[Any] = None,
        method: str = "GET",
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """Execute an HTTP request with bounded retry/backoff and optional caching, returning decoded JSON."""
        result = await self.get_json_with_metadata(
            url,
            params=params,
            method=method,
            use_cache=use_cache,
        )
        return result.payload

    def handle_response(
        self,
        response: httpx.Response,
        *,
        raw_body: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """Translate HTTP error statuses and validate Content-Type, size, and JSON object payloads."""
        status_code = response.status_code

        if status_code in (401, 403):
            raise ProviderAuthenticationError(
                message=f"Authentication or authorization failed (HTTP {status_code}).",
                provider_name=self.provider_name,
                details={"status_code": status_code},
            )

        if status_code == 429:
            retry_after = parse_retry_after(
                response.headers.get("Retry-After"),
                now=self._now_fn(),
            )
            msg = self._rate_limit_message or (
                f"{self.provider_name} rate limit exceeded (HTTP 429)."
            )
            raise ProviderRateLimitError(
                message=msg,
                provider_name=self.provider_name,
                retry_after_seconds=retry_after,
                details={"status_code": status_code},
            )

        content_type = response.headers.get("content-type")
        if status_code >= 400:
            body_bytes = raw_body if raw_body is not None else response.content[: self._max_response_bytes]
            reason = extract_error_reason_from_bytes(
                body_bytes,
                status_code=status_code,
                content_type=content_type,
                json_keys=self._error_reason_keys,
            )
            raise DataExtractionError(
                message=f"{self.provider_name} API request failed (HTTP {status_code}): {reason}",
                provider_name=self.provider_name,
                details={"status_code": status_code, "reason": reason},
            )

        validate_json_content_type(content_type, provider_name=self.provider_name)
        body_bytes = raw_body if raw_body is not None else response.content
        if len(body_bytes) > self._max_response_bytes:
            raise ResponseSizeLimitError(
                message=(
                    f"{self.provider_name} response exceeded maximum allowed size of "
                    f"{self._max_response_bytes} bytes."
                ),
                provider_name=self.provider_name,
                max_bytes=self._max_response_bytes,
                observed_bytes=len(body_bytes),
            )
        return self._validate_and_decode_json_bytes(
            body_bytes,
            content_type=content_type,
        )
