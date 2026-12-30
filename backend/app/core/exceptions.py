"""Centralized application exception hierarchy and structured error schemas for AgriShield AI."""

from enum import Enum
from typing import Any, Dict, List, Optional

from fastapi import status
from pydantic import BaseModel, ConfigDict, Field


SENSITIVE_DETAIL_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "password",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "refresh_token",
    }
)


class ErrorCode(str, Enum):
    """Canonical machine-readable error codes returned by the AgriShield AI API."""

    INVALID_REQUEST = "INVALID_REQUEST"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNSUPPORTED_CROP = "UNSUPPORTED_CROP"
    INVALID_SUPPLY_DATA = "INVALID_SUPPLY_DATA"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
    DATA_EXPIRED = "DATA_EXPIRED"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_RATE_LIMITED = "PROVIDER_RATE_LIMITED"
    PROVIDER_AUTH_FAILED = "PROVIDER_AUTH_FAILED"
    UPSTREAM_BAD_RESPONSE = "UPSTREAM_BAD_RESPONSE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorDetailItem(BaseModel):
    """Field-level validation issue metadata for API validation error payloads."""

    field: Optional[str] = Field(default=None, description="Parameter or JSON field path")
    message: str = Field(..., description="Safe validation error summary")
    type: Optional[str] = Field(default=None, description="Validation rule or constraint type")

    model_config = ConfigDict(extra="forbid")


class ErrorPayload(BaseModel):
    """Structured error object included under ``error`` in API failure responses."""

    code: ErrorCode = Field(..., description="Machine-readable error classification")
    message: str = Field(..., description="Safe, human-readable error message")
    details: Dict[str, Any] = Field(
        default_factory=dict,
        description="Optional non-sensitive contextual or field-level error metadata",
    )
    request_id: Optional[str] = Field(
        default=None,
        description="Unique correlation ID for request traceability",
    )

    model_config = ConfigDict(extra="forbid")


class ErrorEnvelope(BaseModel):
    """Standard API error envelope preserving ``detail`` for FastAPI backward compatibility."""

    error: ErrorPayload = Field(..., description="Structured application error payload")
    detail: Any = Field(
        default=None,
        description="Backward-compatible FastAPI detail field (string summary or validation list)",
    )

    model_config = ConfigDict(extra="forbid")


def sanitize_error_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Filter potentially sensitive keys and coerce non-JSON-safe values into safe representations."""
    if not details:
        return {}
    cleaned: Dict[str, Any] = {}
    for key, value in details.items():
        if str(key).strip().lower() in SENSITIVE_DETAIL_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            cleaned[str(key)] = value
        elif isinstance(value, list):
            cleaned[str(key)] = [
                item.model_dump(mode="json") if isinstance(item, BaseModel) else item
                for item in value
            ]
        elif isinstance(value, dict):
            cleaned[str(key)] = sanitize_error_details(value)
        elif isinstance(value, BaseModel):
            cleaned[str(key)] = value.model_dump(mode="json")
        else:
            cleaned[str(key)] = str(value)
    return cleaned


class AppError(Exception):
    """Base application-level exception with HTTP mapping and safe external messaging."""

    default_code: ErrorCode = ErrorCode.INTERNAL_ERROR
    default_status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    default_message: str = "An unexpected application error occurred."

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        code: Optional[ErrorCode] = None,
        status_code: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        resolved_message = message or self.default_message
        super().__init__(resolved_message)
        self.message: str = resolved_message
        self.code: ErrorCode = code or self.default_code
        self.status_code: int = status_code or self.default_status_code
        self.details: Dict[str, Any] = sanitize_error_details(details)
        self.headers: Optional[Dict[str, str]] = dict(headers) if headers else None

    def to_payload(self, *, request_id: Optional[str] = None) -> ErrorPayload:
        """Build the structured ErrorPayload representation for HTTP serialization."""
        return ErrorPayload(
            code=self.code,
            message=self.message,
            details=self.details,
            request_id=request_id,
        )


class InvalidRequestError(AppError):
    """Raised when request inputs violate semantic or domain preconditions."""

    default_code = ErrorCode.INVALID_REQUEST
    default_status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    default_message = "The request contains invalid parameters."


class ValidationAppError(InvalidRequestError):
    """Raised when structural or field-level validation fails."""

    default_code = ErrorCode.VALIDATION_ERROR
    default_status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    default_message = "Request validation failed."

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        validation_errors: Optional[List[ErrorDetailItem]] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged_details = dict(details or {})
        if validation_errors:
            merged_details["validation_errors"] = [
                item.model_dump(exclude_none=True) for item in validation_errors
            ]
        super().__init__(message, code=ErrorCode.VALIDATION_ERROR, details=merged_details)


class UnsupportedCropApplicationError(InvalidRequestError):
    """Raised when a requested crop identifier lacks verified parameterization."""

    default_code = ErrorCode.UNSUPPORTED_CROP
    default_status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    default_message = "The requested crop identifier is not supported."


class InvalidSupplyDataError(InvalidRequestError):
    """Raised when water supply records, sources, or allocations are invalid or contradictory."""

    default_code = ErrorCode.INVALID_SUPPLY_DATA
    default_status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    default_message = "Water supply source or allocation input is invalid."


class DataUnavailableError(AppError):
    """Raised when required scientific or environmental input data cannot be obtained."""

    default_code = ErrorCode.DATA_UNAVAILABLE
    default_status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_message = "Required agricultural or environmental data is currently unavailable."


class DataExpiredError(AppError):
    """Raised when supplied or cached observations/declarations exceed their validity window."""

    default_code = ErrorCode.DATA_EXPIRED
    default_status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    default_message = "Supplied input data has expired and cannot be treated as valid."


class UpstreamProviderError(AppError):
    """Raised when an external data provider fails, times out, rate-limits, or returns invalid data."""

    default_code = ErrorCode.PROVIDER_UNAVAILABLE
    default_status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_message = "External data provider is currently unavailable."


class InternalServerError(AppError):
    """Safe wrapper for unexpected internal server failures."""

    default_code = ErrorCode.INTERNAL_ERROR
    default_status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    default_message = "An unexpected internal error occurred."
