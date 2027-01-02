"""FastAPI application lifespan management for the shared ingestion HTTP client pool."""

from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from fastapi import FastAPI, Request
import httpx

from app.core.config import Settings, settings
from app.core.request_context import get_logger
from app.ingestion.circuit_breaker import ProviderCircuitBreakerRegistry
from app.ingestion.http_client import create_shared_http_client
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.response_cache import ProviderCacheRegistry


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
    init_response_cache_registry(app, app_settings=cfg)
    init_provider_metrics_registry(app)
    init_circuit_breaker_registry(app, app_settings=cfg)
    logger.info(
        "Initialized shared HTTP client pool | max_connections=%s max_keepalive=%s",
        cfg.HTTP_MAX_CONNECTIONS,
        cfg.HTTP_MAX_KEEPALIVE_CONNECTIONS,
    )
    return client


def init_circuit_breaker_registry(
    app: FastAPI,
    *,
    app_settings: Optional[Settings] = None,
) -> ProviderCircuitBreakerRegistry:
    """Initialize and attach a per-provider ProviderCircuitBreakerRegistry onto ``app.state``."""
    existing: Optional[ProviderCircuitBreakerRegistry] = getattr(
        app.state, "circuit_breakers", None
    )
    if existing is not None:
        return existing

    cfg = app_settings or settings
    registry = ProviderCircuitBreakerRegistry(app_settings=cfg)
    app.state.circuit_breakers = registry
    logger.info(
        "Initialized provider circuit breaker registry | enabled=%s threshold=%s cooldown_s=%s",
        cfg.PROVIDER_CIRCUIT_BREAKER_ENABLED,
        cfg.PROVIDER_CIRCUIT_FAILURE_THRESHOLD,
        cfg.PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS,
    )
    return registry


def init_provider_metrics_registry(app: FastAPI) -> ProviderMetricsRegistry:
    """Initialize and attach a bounded ProviderMetricsRegistry onto ``app.state``."""
    existing: Optional[ProviderMetricsRegistry] = getattr(app.state, "provider_metrics", None)
    if existing is not None:
        return existing

    registry = ProviderMetricsRegistry()
    app.state.provider_metrics = registry
    logger.info("Initialized bounded provider metrics registry.")
    return registry


def init_response_cache_registry(
    app: FastAPI,
    *,
    app_settings: Optional[Settings] = None,
) -> ProviderCacheRegistry:
    """Initialize and attach a bounded ProviderCacheRegistry onto ``app.state``."""
    existing: Optional[ProviderCacheRegistry] = getattr(app.state, "response_caches", None)
    if existing is not None:
        return existing

    cfg = app_settings or settings
    registry = ProviderCacheRegistry(app_settings=cfg)
    app.state.response_caches = registry
    logger.info(
        "Initialized bounded provider cache registry | max_entries=%s",
        cfg.PROVIDER_CACHE_MAX_ENTRIES,
    )
    return registry


async def close_http_pool(app: FastAPI) -> None:
    """Safely close and clear the shared pooled ``httpx.AsyncClient``, caches, metrics, and breakers."""
    breakers: Optional[ProviderCircuitBreakerRegistry] = getattr(
        app.state, "circuit_breakers", None
    )
    app.state.circuit_breakers = None
    if breakers is not None:
        breakers.reset_all()

    metrics: Optional[ProviderMetricsRegistry] = getattr(app.state, "provider_metrics", None)
    app.state.provider_metrics = None
    if metrics is not None:
        metrics.reset()

    caches: Optional[ProviderCacheRegistry] = getattr(app.state, "response_caches", None)
    app.state.response_caches = None
    if caches is not None:
        await caches.clear_all()
        logger.info("Cleared shared provider response caches.")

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


def get_shared_response_caches(request: Request) -> Optional[ProviderCacheRegistry]:
    """FastAPI dependency returning the active lifespan ``ProviderCacheRegistry``, if available."""
    return getattr(request.app.state, "response_caches", None)


def get_shared_provider_metrics(request: Request) -> Optional[ProviderMetricsRegistry]:
    """FastAPI dependency returning the active lifespan ``ProviderMetricsRegistry``, if available."""
    return getattr(request.app.state, "provider_metrics", None)


def get_shared_circuit_breakers(request: Request) -> Optional[ProviderCircuitBreakerRegistry]:
    """FastAPI dependency returning the active lifespan ``ProviderCircuitBreakerRegistry``, if available."""
    return getattr(request.app.state, "circuit_breakers", None)
