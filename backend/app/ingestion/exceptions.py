"""Domain-specific exceptions for AgriShield AI data ingestion."""

from typing import Any, Dict, List, Optional


class IngestionError(Exception):
    """Base exception for all ingestion-related errors."""

    def __init__(
        self,
        message: str,
        provider_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider_name = provider_name
        self.details = details or {}

    def __str__(self) -> str:
        prefix = f"[{self.provider_name}] " if self.provider_name else ""
        return f"{prefix}{self.message}"


class ProviderConnectionError(IngestionError):
    """Raised when an external data provider or telemetry endpoint is unreachable or times out."""


class ProviderCircuitOpenError(ProviderConnectionError):
    """Raised when a provider circuit breaker is OPEN and temporarily blocks upstream requests."""

    def __init__(
        self,
        message: str,
        provider_name: Optional[str] = None,
        retry_after_seconds: Optional[float] = None,
        circuit_state: str = "OPEN",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged = dict(details or {})
        merged.setdefault("circuit_state", circuit_state)
        if retry_after_seconds is not None:
            merged.setdefault("retry_after_seconds", round(max(0.0, retry_after_seconds), 3))
        super().__init__(message, provider_name=provider_name, details=merged)
        self.retry_after_seconds = retry_after_seconds
        self.circuit_state = circuit_state


class ProviderTimeoutError(ProviderConnectionError):
    """Raised when an external data provider request exceeds configured connect/read/write timeout."""


class ProviderAuthenticationError(IngestionError):
    """Raised when authentication credentials (API key, OAuth token, client cert) are missing or invalid."""


class ProviderRateLimitError(IngestionError):
    """Raised when provider rate limits or quota thresholds are exceeded."""

    def __init__(
        self,
        message: str,
        provider_name: Optional[str] = None,
        retry_after_seconds: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, provider_name, details)
        self.retry_after_seconds = retry_after_seconds


class ProviderAccessVerificationError(IngestionError):
    """Raised when pre-flight connectivity or authorization check fails for an external provider."""


class DataExtractionError(IngestionError):
    """Raised when raw data retrieval succeeds but payload extraction or parsing fails."""


class ResponseSizeLimitError(DataExtractionError):
    """Raised when an upstream response exceeds the configured HTTP_MAX_RESPONSE_BYTES limit."""

    def __init__(
        self,
        message: str,
        provider_name: Optional[str] = None,
        max_bytes: Optional[int] = None,
        observed_bytes: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged_details = dict(details or {})
        if max_bytes is not None:
            merged_details.setdefault("max_bytes", max_bytes)
        if observed_bytes is not None:
            merged_details.setdefault("observed_bytes", observed_bytes)
        super().__init__(message, provider_name=provider_name, details=merged_details)
        self.max_bytes = max_bytes
        self.observed_bytes = observed_bytes


class SchemaNormalizationError(IngestionError):
    """Raised when raw extracted data cannot be normalized or validated into the target Pydantic schema."""

    def __init__(
        self,
        message: str,
        provider_name: Optional[str] = None,
        raw_payload: Optional[Any] = None,
        validation_errors: Optional[List[Dict[str, Any]]] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, provider_name, details)
        self.raw_payload = raw_payload
        self.validation_errors = validation_errors or []

