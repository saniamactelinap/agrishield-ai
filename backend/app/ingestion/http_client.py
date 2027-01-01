"""Shared asynchronous HTTPX client infrastructure and connection pooling for ingestion providers."""

from datetime import datetime, timezone
from types import TracebackType
from typing import Any, Callable, Dict, Optional, Sequence, Type
import httpx

from app.core.config import Settings, settings
from app.core.request_context import get_logger
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.ingestion.response_cache import (
    BoundedResponseCache,
    CacheMetadata,
    CachedJsonResult,
    build_provider_cache_key,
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
        self._owned_client: Optional[httpx.AsyncClient] = None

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

    async def _send_single_request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Any],
        timeout: httpx.Timeout,
        headers: Dict[str, str],
    ) -> httpx.Response:
        active_client = self._injected_client or self._owned_client
        if active_client is not None and not active_client.is_closed:
            return await active_client.request(
                method,
                url,
                params=params,
                timeout=timeout,
                headers=headers,
            )
        async with self._create_pooled_client() as ephemeral_client:
            return await ephemeral_client.request(method, url, params=params)

    async def _execute_json_request_with_retry(
        self,
        url: str,
        *,
        params: Optional[Any],
        http_method: str,
    ) -> tuple[Dict[str, Any], datetime]:
        """Execute HTTP request with bounded retry/backoff and return validated JSON + UTC timestamp."""
        timeout = self.build_timeout()
        headers = self.build_headers()
        policy = self._retry_policy
        method_retryable = policy.is_method_retryable(http_method)
        remaining_budget = policy.max_total_seconds

        for attempt in range(policy.max_attempts):
            has_next_attempt = (attempt + 1) < policy.max_attempts
            try:
                response = await self._send_single_request(
                    http_method,
                    url,
                    params=params,
                    timeout=timeout,
                    headers=headers,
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
                        logger.warning(
                            "Retrying %s after timeout | attempt=%s/%s delay_s=%.3f",
                            self.provider_name,
                            attempt + 1,
                            policy.max_attempts,
                            delay,
                        )
                        await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                        continue
                raise ProviderTimeoutError(
                    message=f"Request to {self.provider_name} timed out: {exc}",
                    provider_name=self.provider_name,
                ) from exc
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
                        logger.warning(
                            "Retrying %s after connection error | attempt=%s/%s delay_s=%.3f",
                            self.provider_name,
                            attempt + 1,
                            policy.max_attempts,
                            delay,
                        )
                        await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                        continue
                raise ProviderConnectionError(
                    message=f"Network failure while contacting {self.provider_name}: {exc}",
                    provider_name=self.provider_name,
                ) from exc

            if policy.is_status_retryable(response.status_code) and method_retryable and has_next_attempt:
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
                    remaining_budget -= delay
                    logger.warning(
                        "Retrying %s after HTTP %s | attempt=%s/%s delay_s=%.3f",
                        self.provider_name,
                        response.status_code,
                        attempt + 1,
                        policy.max_attempts,
                        delay,
                    )
                    await sleep_with_policy(delay, sleep_fn=self._sleep_fn)
                    continue

            payload = self.handle_response(response)
            retrieved_at = self._now_fn()
            if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
                retrieved_at = retrieved_at.replace(tzinfo=timezone.utc)
            else:
                retrieved_at = retrieved_at.astimezone(timezone.utc)
            return payload, retrieved_at

        raise ProviderConnectionError(
            message=f"Exceeded retry budget while contacting {self.provider_name}.",
            provider_name=self.provider_name,
        )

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
            cache_key = build_provider_cache_key(
                namespace=self._cache_namespace,
                method=http_method,
                url=url,
                params=params,
            )
            return await self._response_cache.get_or_fetch(
                key=cache_key,
                ttl_seconds=self._cache_ttl_seconds,
                provider_name=self.provider_name,
                fetcher=lambda: self._execute_json_request_with_retry(
                    url,
                    params=params,
                    http_method=http_method,
                ),
            )

        payload, retrieved_at = await self._execute_json_request_with_retry(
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

    def handle_response(self, response: httpx.Response) -> Dict[str, Any]:
        """Translate HTTP error statuses and validate JSON object payloads."""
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

        if status_code >= 400:
            reason = extract_error_reason(response, json_keys=self._error_reason_keys)
            raise DataExtractionError(
                message=f"{self.provider_name} API request failed (HTTP {status_code}): {reason}",
                provider_name=self.provider_name,
                details={"status_code": status_code, "reason": reason},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise DataExtractionError(
                message=f"{self.provider_name} returned invalid JSON.",
                provider_name=self.provider_name,
            ) from exc

        if not isinstance(payload, dict):
            raise DataExtractionError(
                message=f"{self.provider_name} response JSON must be an object.",
                provider_name=self.provider_name,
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
