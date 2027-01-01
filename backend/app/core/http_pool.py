"""FastAPI application lifespan management for the shared ingestion HTTP client pool."""

from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from fastapi import FastAPI, Request
import httpx

from app.core.config import Settings, settings
from app.core.request_context import get_logger
from app.ingestion.http_client import create_shared_http_client


logger = get_logger("agrishield.http_pool")


async def init_http_pool(
    app: FastAPI,
    *,
    app_settings: Optional[Settings] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> httpx.AsyncClient:
    """Initialize and attach a shared pooled ``httpx.AsyncClient`` onto ``app.state``."""
    existing: Optional[httpx.AsyncClient] = getattr(app.state, "http_client", None)
    if existing is not None and not existing.is_closed:
        return existing

    cfg = app_settings or settings
    client = create_shared_http_client(app_settings=cfg, transport=transport)
    app.state.http_client = client
    logger.info(
        "Initialized shared HTTP client pool | max_connections=%s max_keepalive=%s",
        cfg.HTTP_MAX_CONNECTIONS,
        cfg.HTTP_MAX_KEEPALIVE_CONNECTIONS,
    )
    return client


async def close_http_pool(app: FastAPI) -> None:
    """Safely close and clear the shared pooled ``httpx.AsyncClient`` on ``app.state``."""
    client: Optional[httpx.AsyncClient] = getattr(app.state, "http_client", None)
    app.state.http_client = None
    if client is not None and not client.is_closed:
        await client.aclose()
        logger.info("Closed shared HTTP client pool.")


@asynccontextmanager
async def app_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan context managing shared HTTP connection pool startup and cleanup."""
    await init_http_pool(app)
    try:
        yield
    finally:
        await close_http_pool(app)


def get_shared_http_client(request: Request) -> Optional[httpx.AsyncClient]:
    """FastAPI dependency returning the active lifespan ``httpx.AsyncClient``, if available."""
    client: Optional[httpx.AsyncClient] = getattr(request.app.state, "http_client", None)
    if client is not None and not client.is_closed:
        return client
    return None
