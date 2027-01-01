"""Streaming response-size enforcement, Content-Type validation, and safe JSON parsing."""

import codecs
import json
import re
from typing import Any, Dict, Optional, Sequence
import httpx

from app.core.request_context import get_logger
from app.ingestion.exceptions import DataExtractionError, ResponseSizeLimitError


logger = get_logger("agrishield.response_safety")

DEFAULT_MAX_JSON_NESTING_DEPTH = 64
ERROR_SNIPPET_MAX_BYTES = 16384
_MEDIA_TYPE_PATTERN = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$")
_CHARSET_PARAM_PATTERN = re.compile(r";\s*charset\s*=\s*\"?([^\s;\"]+)\"?", re.IGNORECASE)


def extract_charset(content_type: Optional[str]) -> str:
    """Extract declared charset parameter or default to UTF-8."""
    if not content_type:
        return "utf-8"
    match = _CHARSET_PARAM_PATTERN.search(content_type)
    if not match:
        return "utf-8"
    candidate = match.group(1).strip()
    return candidate or "utf-8"


def is_valid_json_media_type(media_type: str) -> bool:
    """Return True for ``application/json``, ``text/json``, or ``application/<subtype>+json``."""
    cleaned = media_type.strip().lower()
    if not _MEDIA_TYPE_PATTERN.match(cleaned):
        return False
    if cleaned in ("application/json", "text/json"):
        return True
    type_part, subtype = cleaned.split("/", 1)
    if type_part == "application" and subtype.endswith("+json"):
        prefix = subtype[: -len("+json")]
        return bool(prefix)
    return False


def validate_json_content_type(
    content_type: Optional[str],
    *,
    provider_name: str,
) -> Optional[str]:
    """Validate Content-Type when present on successful JSON responses.

    Returns the normalized media type (or None if the header was omitted).
    Raises ``DataExtractionError`` for non-JSON media types such as HTML, plain text,
    binary octet streams, or malformed headers.
    """
    if content_type is None:
        return None

    stripped = content_type.strip()
    if not stripped:
        raise DataExtractionError(
            message=f"{provider_name} returned an empty Content-Type header where JSON was expected.",
            provider_name=provider_name,
            details={"content_type": ""},
        )

    media_type = stripped.split(";", 1)[0].strip().lower()
    if not is_valid_json_media_type(media_type):
        raise DataExtractionError(
            message=f"{provider_name} returned unexpected Content-Type '{media_type}'.",
            provider_name=provider_name,
            details={"content_type": media_type},
        )
    return media_type


def parse_content_length(
    header_value: Optional[str],
    *,
    provider_name: str,
) -> Optional[int]:
    """Safely parse a ``Content-Length`` header into a non-negative integer, or None if missing/malformed.

    Malformed headers are logged and ignored so strict streaming byte counting still enforces limits.
    """
    if header_value is None:
        return None
    cleaned = header_value.strip()
    if not cleaned:
        logger.warning("Ignoring blank Content-Length header from %s.", provider_name)
        return None

    # Handle comma-joined duplicate Content-Length headers only when identical
    if "," in cleaned:
        parts = [part.strip() for part in cleaned.split(",")]
        if len(set(parts)) != 1:
            logger.warning(
                "Ignoring conflicting Content-Length header from %s.",
                provider_name,
            )
            return None
        cleaned = parts[0]

    if not cleaned.isascii() or not cleaned.isdigit():
        logger.warning(
            "Ignoring malformed Content-Length header from %s.",
            provider_name,
        )
        return None

    return int(cleaned)


async def read_bounded_stream_bytes(
    response: httpx.Response,
    *,
    max_bytes: int,
    provider_name: str,
) -> bytes:
    """Stream response chunks up to ``max_bytes``, rejecting oversized payloads before full buffering."""
    declared_length = parse_content_length(
        response.headers.get("content-length"),
        provider_name=provider_name,
    )
    if declared_length is not None and declared_length > max_bytes:
        raise ResponseSizeLimitError(
            message=(
                f"{provider_name} response exceeded maximum allowed size of {max_bytes} bytes "
                f"(Content-Length: {declared_length} bytes)."
            ),
            provider_name=provider_name,
            max_bytes=max_bytes,
            observed_bytes=declared_length,
        )

    buffer = bytearray()
    total_bytes = 0
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        next_total = total_bytes + len(chunk)
        if next_total > max_bytes:
            raise ResponseSizeLimitError(
                message=(
                    f"{provider_name} streamed response exceeded maximum allowed size of "
                    f"{max_bytes} bytes."
                ),
                provider_name=provider_name,
                max_bytes=max_bytes,
                observed_bytes=next_total,
            )
        buffer.extend(chunk)
        total_bytes = next_total

    return bytes(buffer)


async def read_bounded_error_bytes(
    response: httpx.Response,
    *,
    max_bytes: int,
) -> bytes:
    """Read a small bounded error-body prefix without failing on oversized upstream error pages."""
    limit = min(max_bytes, ERROR_SNIPPET_MAX_BYTES)
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = limit - len(buffer)
        if remaining <= 0:
            break
        buffer.extend(chunk[:remaining])
        if len(buffer) >= limit:
            break
    return bytes(buffer)


def extract_error_reason_from_bytes(
    raw_bytes: bytes,
    *,
    status_code: int,
    content_type: Optional[str] = None,
    json_keys: Sequence[str] = ("reason", "detail", "message"),
) -> str:
    """Extract a sanitized, truncated error message from bounded error body bytes."""
    charset = extract_charset(content_type)
    try:
        codecs.lookup(charset)
    except LookupError:
        charset = "utf-8"

    text = raw_bytes.decode(charset, errors="replace").strip()
    if text:
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                for key in json_keys:
                    value = payload.get(key)
                    if value is not None and str(value).strip():
                        return str(value)[:256]
        except (ValueError, RecursionError):
            pass
        return text[:256]
    return f"HTTP {status_code}"


def _enforce_json_nesting_depth(
    text: str,
    *,
    max_depth: int,
    provider_name: str,
) -> None:
    depth = 0
    in_string = False
    escaped = False

    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in ("{", "["):
            depth += 1
            if depth > max_depth:
                raise DataExtractionError(
                    message=f"{provider_name} JSON payload exceeded maximum nesting depth of {max_depth}.",
                    provider_name=provider_name,
                    details={"max_depth": max_depth},
                )
        elif ch in ("}", "]"):
            if depth > 0:
                depth -= 1


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON numeric constant '{token}' is not permitted.")


def parse_safe_json_object(
    raw_bytes: bytes,
    *,
    provider_name: str,
    content_type: Optional[str] = None,
    max_nesting_depth: int = DEFAULT_MAX_JSON_NESTING_DEPTH,
) -> Dict[str, Any]:
    """Decode bytes cleanly and parse a bounded-depth JSON object rejecting non-finite constants."""
    charset = extract_charset(content_type)
    try:
        codecs.lookup(charset)
        text = raw_bytes.decode(charset)
    except (LookupError, UnicodeDecodeError) as exc:
        raise DataExtractionError(
            message=f"{provider_name} returned invalid or undecodable JSON text.",
            provider_name=provider_name,
        ) from exc

    _enforce_json_nesting_depth(
        text,
        max_depth=max_nesting_depth,
        provider_name=provider_name,
    )

    try:
        payload = json.loads(text, parse_constant=_reject_non_finite_json_constant)
    except (ValueError, RecursionError) as exc:
        raise DataExtractionError(
            message=f"{provider_name} returned invalid JSON.",
            provider_name=provider_name,
        ) from exc

    if not isinstance(payload, dict):
        raise DataExtractionError(
            message=f"{provider_name} response JSON must be an object.",
            provider_name=provider_name,
        )

    return payload
