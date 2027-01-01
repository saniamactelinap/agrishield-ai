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
    SchemaNormalizationError,
)
from app.ingestion.http_client import (
    SharedHttpClient,
    build_http_limits,
    build_http_timeout,
    create_shared_http_client,
)

__all__ = [
    # Base contracts
    "BaseIngestionProvider",
    "IngestionParameters",
    "IngestionResult",
    "ProviderStatus",
    # Shared HTTP infrastructure
    "SharedHttpClient",
    "build_http_limits",
    "build_http_timeout",
    "create_shared_http_client",
    # Exceptions
    "IngestionError",
    "ProviderConnectionError",
    "ProviderTimeoutError",
    "ProviderAuthenticationError",
    "ProviderRateLimitError",
    "ProviderAccessVerificationError",
    "DataExtractionError",
    "SchemaNormalizationError",
]

