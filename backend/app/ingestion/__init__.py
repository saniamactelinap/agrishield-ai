"""AgriShield AI ingestion layer foundation."""

from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    IngestionResult,
    ProviderStatus,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ResponseSizeLimitError,
    SchemaNormalizationError,
)
from app.ingestion.http_client import (
    SharedHttpClient,
    build_http_limits,
    build_http_timeout,
    create_shared_http_client,
)
from app.ingestion.observability import (
    ProviderHealthStatus,
    ProviderMetricsRegistry,
    ProviderTelemetrySnapshot,
)
from app.ingestion.response_cache import (
    BoundedResponseCache,
    CacheMetadata,
    CacheStats,
    CachedJsonResult,
    ProviderCacheRegistry,
    build_provider_cache_key,
)
from app.ingestion.retry import (
    RetryPolicy,
    compute_backoff_delay,
    parse_retry_after,
)

__all__ = [
    # Base contracts
    "BaseIngestionProvider",
    "IngestionParameters",
    "IngestionResult",
    "ProviderStatus",
    # Shared HTTP infrastructure, caching & retry policy
    "SharedHttpClient",
    "ProviderHealthStatus",
    "ProviderMetricsRegistry",
    "ProviderTelemetrySnapshot",
    "BoundedResponseCache",
    "ProviderCacheRegistry",
    "CacheMetadata",
    "CacheStats",
    "CachedJsonResult",
    "RetryPolicy",
    "build_http_limits",
    "build_http_timeout",
    "build_provider_cache_key",
    "compute_backoff_delay",
    "create_shared_http_client",
    "parse_retry_after",
    # Exceptions
    "IngestionError",
    "ProviderConnectionError",
    "ProviderTimeoutError",
    "ProviderAuthenticationError",
    "ProviderRateLimitError",
    "ProviderAccessVerificationError",
    "DataExtractionError",
    "ResponseSizeLimitError",
    "SchemaNormalizationError",
]

