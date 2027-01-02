"""Centralized API exception mapping, sanitized error serialization, and FastAPI handlers."""

import math
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError as PydanticValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.exceptions import (
    AppError,
    ErrorCode,
    ErrorDetailItem,
    ErrorEnvelope,
    ErrorPayload,
    InternalServerError,
    InvalidRequestError,
    InvalidSupplyDataError,
    UnsupportedCropApplicationError,
    UpstreamProviderError,
    ValidationAppError,
    sanitize_error_details,
)
from app.core.request_context import REQUEST_ID_HEADER, get_logger, resolve_request_id
from app.data.crop_coefficients import UnsupportedCropError
from app.data.crop_rooting import UnsupportedCropRootingError
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderCircuitOpenError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    SchemaNormalizationError,
)
from app.services.water_supply.source_registry import WaterSourceRegistryError


logger = get_logger("agrishield.api.errors")


def map_ingestion_error_to_app_error(exc: IngestionError) -> UpstreamProviderError:
    """Translate domain ``IngestionError`` instances into sanitized ``UpstreamProviderError`` objects."""
    provider = (exc.provider_name or "Upstream").strip() or "Upstream"
    safe_details: Dict[str, Any] = {"provider": provider}

    if isinstance(exc, ProviderTimeoutError):
        return UpstreamProviderError(
            message=f"{provider} data provider request timed out and is temporarily unavailable.",
            code=ErrorCode.PROVIDER_TIMEOUT,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=safe_details,
        )

    if isinstance(exc, ProviderCircuitOpenError):
        headers: Optional[Dict[str, str]] = None
        if exc.retry_after_seconds is not None and math.isfinite(exc.retry_after_seconds):
            retry_after_int = max(1, math.ceil(exc.retry_after_seconds))
            headers = {"Retry-After": str(retry_after_int)}
            safe_details["retry_after_seconds"] = retry_after_int
        safe_details["circuit_state"] = exc.circuit_state
        return UpstreamProviderError(
            message=f"{provider} data provider is temporarily paused due to repeated upstream failures.",
            code=ErrorCode.PROVIDER_UNAVAILABLE,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=safe_details,
            headers=headers,
        )

    if isinstance(exc, ProviderConnectionError):
        return UpstreamProviderError(
            message=f"{provider} data provider is currently unavailable.",
            code=ErrorCode.PROVIDER_UNAVAILABLE,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=safe_details,
        )

    if isinstance(exc, ProviderRateLimitError):
        headers: Optional[Dict[str, str]] = None
        if exc.retry_after_seconds is not None and math.isfinite(exc.retry_after_seconds):
            retry_after_int = max(0, math.ceil(exc.retry_after_seconds))
            headers = {"Retry-After": str(retry_after_int)}
            safe_details["retry_after_seconds"] = retry_after_int
        return UpstreamProviderError(
            message=f"{provider} data provider rate limit exceeded. Please retry later.",
            code=ErrorCode.PROVIDER_RATE_LIMITED,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=safe_details,
            headers=headers,
        )

    if isinstance(exc, (ProviderAuthenticationError, ProviderAccessVerificationError)):
        return UpstreamProviderError(
            message=f"{provider} data provider authentication or configuration failure.",
            code=ErrorCode.PROVIDER_AUTH_FAILED,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=safe_details,
        )

    if isinstance(exc, (DataExtractionError, SchemaNormalizationError)):
        return UpstreamProviderError(
            message=f"Upstream {provider} data provider returned invalid or incompatible data.",
            code=ErrorCode.UPSTREAM_BAD_RESPONSE,
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=safe_details,
        )

    return UpstreamProviderError(
        message=f"Unable to retrieve data from {provider} data provider.",
        code=ErrorCode.UPSTREAM_BAD_RESPONSE,
        status_code=status.HTTP_502_BAD_GATEWAY,
        details=safe_details,
    )


def _format_validation_items(raw_errors: Any) -> List[ErrorDetailItem]:
    items: List[ErrorDetailItem] = []
    if not isinstance(raw_errors, (list, tuple)):
        return items
    for entry in raw_errors:
        if not isinstance(entry, dict):
            continue
        loc = entry.get("loc") or ()
        loc_parts = [str(part) for part in loc if str(part) not in ("query", "body", "path")]
        field_name = ".".join(loc_parts) if loc_parts else "request"
        msg = str(entry.get("msg") or "Invalid value.")
        err_type = str(entry.get("type")) if entry.get("type") is not None else None
        items.append(ErrorDetailItem(field=field_name, message=msg, type=err_type))
    return items


def _infer_code_from_http_status(status_code: int) -> ErrorCode:
    if status_code == status.HTTP_422_UNPROCESSABLE_CONTENT:
        return ErrorCode.VALIDATION_ERROR
    if status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND, status.HTTP_405_METHOD_NOT_ALLOWED):
        return ErrorCode.INVALID_REQUEST
    if status_code == status.HTTP_502_BAD_GATEWAY:
        return ErrorCode.UPSTREAM_BAD_RESPONSE
    if status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return ErrorCode.PROVIDER_UNAVAILABLE
    if status_code == status.HTTP_504_GATEWAY_TIMEOUT:
        return ErrorCode.PROVIDER_TIMEOUT
    if status_code >= 500:
        return ErrorCode.INTERNAL_ERROR
    return ErrorCode.INVALID_REQUEST


def _build_json_error_response(
    *,
    request: Request,
    status_code: int,
    payload: ErrorPayload,
    detail_compat: Any,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    req_id = payload.request_id or resolve_request_id(request)
    final_payload = payload.model_copy(update={"request_id": req_id})
    envelope = ErrorEnvelope(error=final_payload, detail=detail_compat)

    response_headers = dict(headers) if headers else {}
    if req_id:
        response_headers[REQUEST_ID_HEADER] = req_id

    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json"),
        headers=response_headers or None,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register global FastAPI exception handlers preserving backward compatibility."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        req_id = resolve_request_id(request)
        logger.warning(
            "Application error | code=%s status=%s path=%s message=%s",
            exc.code.value,
            exc.status_code,
            request.url.path,
            exc.message,
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=exc.status_code,
            payload=exc.to_payload(request_id=req_id),
            detail_compat=exc.message,
            headers=exc.headers,
        )

    @app.exception_handler(IngestionError)
    async def handle_ingestion_error(request: Request, exc: IngestionError) -> JSONResponse:
        req_id = resolve_request_id(request)
        mapped = map_ingestion_error_to_app_error(exc)
        logger.warning(
            "Upstream ingestion failure | provider=%s code=%s status=%s path=%s detail=%s",
            exc.provider_name or "unknown",
            mapped.code.value,
            mapped.status_code,
            request.url.path,
            exc.message,
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=mapped.status_code,
            payload=mapped.to_payload(request_id=req_id),
            detail_compat=mapped.message,
            headers=mapped.headers,
        )

    @app.exception_handler(UnsupportedCropError)
    @app.exception_handler(UnsupportedCropRootingError)
    async def handle_unsupported_crop_error(request: Request, exc: Exception) -> JSONResponse:
        req_id = resolve_request_id(request)
        crop_id = getattr(exc, "crop_id", None)
        app_exc = UnsupportedCropApplicationError(
            str(exc),
            details={"crop_id": crop_id} if crop_id else {},
        )
        logger.info(
            "Unsupported crop requested | crop_id=%s path=%s",
            crop_id,
            request.url.path,
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=app_exc.status_code,
            payload=app_exc.to_payload(request_id=req_id),
            detail_compat=app_exc.message,
        )

    @app.exception_handler(WaterSourceRegistryError)
    async def handle_supply_registry_error(
        request: Request, exc: WaterSourceRegistryError
    ) -> JSONResponse:
        req_id = resolve_request_id(request)
        app_exc = InvalidSupplyDataError(str(exc))
        logger.info(
            "Invalid water supply data | path=%s message=%s",
            request.url.path,
            app_exc.message,
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=app_exc.status_code,
            payload=app_exc.to_payload(request_id=req_id),
            detail_compat=app_exc.message,
        )

    @app.exception_handler(PydanticValidationError)
    async def handle_internal_pydantic_error(
        request: Request, exc: PydanticValidationError
    ) -> JSONResponse:
        # Avoid leaking internal model definitions via the ValueError (422) handler.
        return await handle_unexpected_exception(request, exc)

    @app.exception_handler(ValueError)
    async def handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
        req_id = resolve_request_id(request)
        app_exc = InvalidRequestError(str(exc))
        logger.info(
            "Domain parameter error | path=%s message=%s",
            request.url.path,
            app_exc.message,
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=app_exc.status_code,
            payload=app_exc.to_payload(request_id=req_id),
            detail_compat=app_exc.message,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        req_id = resolve_request_id(request)
        raw_errors = exc.errors()
        items = _format_validation_items(raw_errors)
        app_exc = ValidationAppError(
            message="Request validation failed.",
            validation_errors=items,
        )
        safe_detail = jsonable_encoder(
            raw_errors,
            custom_encoder={Exception: lambda err: str(err)},
        )
        logger.info(
            "Request validation failed | path=%s issue_count=%d",
            request.url.path,
            len(items),
            extra={"request_id": req_id or "-"},
        )
        return _build_json_error_response(
            request=request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            payload=app_exc.to_payload(request_id=req_id),
            detail_compat=safe_detail,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        req_id = resolve_request_id(request)
        detail_value = exc.detail
        if isinstance(detail_value, str):
            safe_msg = detail_value
            extra_details: Dict[str, Any] = {}
        elif isinstance(detail_value, dict):
            safe_msg = str(detail_value.get("message") or "HTTP request error.")
            extra_details = sanitize_error_details(detail_value)
        else:
            safe_msg = "HTTP request error."
            extra_details = {"detail_items": jsonable_encoder(detail_value)}

        inferred_code = _infer_code_from_http_status(exc.status_code)
        payload = ErrorPayload(
            code=inferred_code,
            message=safe_msg,
            details=extra_details,
            request_id=req_id,
        )
        return _build_json_error_response(
            request=request,
            status_code=exc.status_code,
            payload=payload,
            detail_compat=detail_value,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        req_id = resolve_request_id(request)
        logger.exception(
            "Unhandled server exception | path=%s exc_type=%s",
            request.url.path,
            type(exc).__name__,
            extra={"request_id": req_id or "-"},
        )
        internal_exc = InternalServerError()
        return _build_json_error_response(
            request=request,
            status_code=internal_exc.status_code,
            payload=internal_exc.to_payload(request_id=req_id),
            detail_compat=internal_exc.message,
        )
