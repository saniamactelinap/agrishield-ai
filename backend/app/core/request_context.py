"""Async-safe request ID propagation, ASGI middleware, and log correlation utilities."""

from contextvars import ContextVar, Token
import logging
import re
from typing import Optional
import uuid

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send


REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REQUEST_ID_CTX: ContextVar[Optional[str]] = ContextVar("agrishield_request_id", default=None)


def get_request_id() -> Optional[str]:
    """Return the active request ID from async-local ContextVar storage, if any."""
    return _REQUEST_ID_CTX.get()


def set_request_id(request_id: Optional[str]) -> Token[Optional[str]]:
    """Bind a request ID to the current async execution context and return its reset token."""
    return _REQUEST_ID_CTX.set(request_id)


def reset_request_id(token: Token[Optional[str]]) -> None:
    """Restore the previous request ID context state using the ContextVar token."""
    _REQUEST_ID_CTX.reset(token)


def generate_request_id() -> str:
    """Generate a new unique UUID4 correlation identifier."""
    return uuid.uuid4().hex


def sanitize_incoming_request_id(raw_value: Optional[str]) -> str:
    """Validate and accept a safe caller X-Request-ID, or generate a new one."""
    if raw_value is None:
        return generate_request_id()
    candidate = raw_value.strip()
    if not candidate or not _SAFE_REQUEST_ID_PATTERN.fullmatch(candidate):
        return generate_request_id()
    return candidate


def resolve_request_id(request: Optional[HTTPConnection] = None) -> Optional[str]:
    """Resolve active request ID from ContextVar or request.state (safe for outer error handlers)."""
    ctx_id = get_request_id()
    if ctx_id:
        return ctx_id
    if request is not None:
        state_id = getattr(request.state, "request_id", None)
        if isinstance(state_id, str) and state_id:
            return state_id
    return None


class RequestIdLogFilter(logging.Filter):
    """Logging filter that enriches every log record with ``request_id`` safely."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id") or not getattr(record, "request_id", None):
            record.request_id = get_request_id() or "-"
        return True


def configure_request_logging(logger_name: str = "agrishield", level: int = logging.INFO) -> logging.Logger:
    """Ensure the application logger attaches ``RequestIdLogFilter`` and structured formatting."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)

    if not any(isinstance(flt, RequestIdLogFilter) for flt in logger.filters):
        logger.addFilter(RequestIdLogFilter())

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(RequestIdLogFilter())
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)s | %(name)s | request_id=%(request_id)s | %(message)s"
            )
        )
        logger.addHandler(handler)
    else:
        for handler in logger.handlers:
            if not any(isinstance(flt, RequestIdLogFilter) for flt in handler.filters):
                handler.addFilter(RequestIdLogFilter())

    return logger


def get_logger(name: str = "agrishield") -> logging.Logger:
    """Return a correlation-aware logger under the ``agrishield`` namespace."""
    configure_request_logging("agrishield")
    logger = logging.getLogger(name)
    if not any(isinstance(flt, RequestIdLogFilter) for flt in logger.filters):
        logger.addFilter(RequestIdLogFilter())
    return logger


class RequestIdMiddleware:
    """Pure ASGI middleware providing isolated per-request IDs and X-Request-ID response headers."""

    def __init__(self, app: ASGIApp, header_name: str = REQUEST_ID_HEADER) -> None:
        self.app = app
        self.header_name = header_name
        self._header_bytes = header_name.lower().encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming_value: Optional[str] = None
        for key_bytes, val_bytes in scope.get("headers", ()):
            if key_bytes.lower() == self._header_bytes:
                incoming_value = val_bytes.decode("latin-1", errors="ignore")
                break

        request_id = sanitize_incoming_request_id(incoming_value)
        scope.setdefault("state", {})["request_id"] = request_id
        token = set_request_id(request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = [
                    (k, v)
                    for (k, v) in message.get("headers", [])
                    if k.lower() != self._header_bytes
                ]
                raw_headers.append((self._header_bytes, request_id.encode("latin-1")))
                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            reset_request_id(token)
