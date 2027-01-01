"""Shared asynchronous HTTPX client infrastructure and connection pooling for ingestion providers."""

from types import TracebackType
from typing import Any, Callable, Dict, Optional, Sequence, Tuple, Type
import httpx

from app.core.config import Settings, settings
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)


ApiErrorExtractor = Callable[[Dict[str, Any]], Optional[str]]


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


def parse_retry_after_seconds(header_value: Optional[str]) -> Optional[float]:
    """Parse numeric ``Retry-After`` header values into non-negative seconds."""
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
        return seconds if seconds >= 0.0 else None
    except ValueError:
        return None


def extract_error_reason(
    response: httpx.Response,
    *,
    json_keys: Sequence[str] = ("reason", "detail", "message"),
) -> str:
    """Extract a concise error message from an upstream HTTP error response."""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            for key in json_keys:
                value = payload.get(key)
                if value is not None and str(value).strip():
                    return str(value)
    except ValueError:
        pass
    text = response.text.strip()
    return text if text else f"HTTP {response.status_code}"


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
        self._owned_client: Optional[httpx.AsyncClient] = None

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

    async def get_json(
        self,
        url: str,
        *,
        params: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Execute an HTTP GET request and decode a validated JSON object response."""
        timeout = self.build_timeout()
        headers = self.build_headers()

        try:
            active_client = self._injected_client or self._owned_client
            if active_client is not None and not active_client.is_closed:
                response = await active_client.get(
                    url,
                    params=params,
                    timeout=timeout,
                    headers=headers,
                )
            else:
                async with self._create_pooled_client() as ephemeral_client:
                    response = await ephemeral_client.get(url, params=params)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                message=f"Request to {self.provider_name} timed out: {exc}",
                provider_name=self.provider_name,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(
                message=f"Network failure while contacting {self.provider_name}: {exc}",
                provider_name=self.provider_name,
            ) from exc

        return self.handle_response(response)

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
            retry_after = parse_retry_after_seconds(response.headers.get("Retry-After"))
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
