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
    SchemaNormalizationError,
)

__all__ = [
    # Base contracts
    "BaseIngestionProvider",
    "IngestionParameters",
    "IngestionResult",
    "ProviderStatus",
    # Exceptions
    "IngestionError",
    "ProviderConnectionError",
    "ProviderAuthenticationError",
    "ProviderRateLimitError",
    "ProviderAccessVerificationError",
    "DataExtractionError",
    "SchemaNormalizationError",
]

