"""Read-only operational diagnostics API routes for external agricultural data providers."""

from datetime import datetime, timezone
from typing import Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, status

from app.api.schemas.diagnostics import (
    ProviderDiagnosticReport,
    ProvidersDiagnosticsResponse,
)
from app.core.http_pool import (
    get_shared_circuit_breakers,
    get_shared_provider_metrics,
    get_shared_response_caches,
)
from app.ingestion.circuit_breaker import ProviderCircuitBreakerRegistry
from app.ingestion.observability import ProviderHealthStatus, ProviderMetricsRegistry
from app.ingestion.response_cache import CacheStats, ProviderCacheRegistry

router = APIRouter(prefix="/diagnostics", tags=["Diagnostics"])


def _derive_overall_status(reports: List[ProviderDiagnosticReport]) -> ProviderHealthStatus:
    statuses = [r.health_status for r in reports]
    observed = [s for s in statuses if s != ProviderHealthStatus.UNKNOWN]
    if not observed:
        return ProviderHealthStatus.UNKNOWN
    if all(s == ProviderHealthStatus.UNAVAILABLE for s in observed):
        return ProviderHealthStatus.UNAVAILABLE
    if any(s in (ProviderHealthStatus.DEGRADED, ProviderHealthStatus.UNAVAILABLE) for s in observed):
        return ProviderHealthStatus.DEGRADED
    return ProviderHealthStatus.HEALTHY


@router.get(
    "/providers",
    response_model=ProvidersDiagnosticsResponse,
    status_code=status.HTTP_200_OK,
    summary="Read-Only Provider Observability & Operational Health Diagnostics",
    description=(
        "Returns observed operational health, recent success/failure counts, bounded latency "
        "summaries, retry/rate-limit telemetry, response-size rejection counts, ERA5 chunk/completeness "
        "metrics, and in-process cache statistics. Executes zero external upstream HTTP requests."
    ),
)
async def get_provider_diagnostics(
    metrics_registry: Annotated[
        Optional[ProviderMetricsRegistry], Depends(get_shared_provider_metrics)
    ] = None,
    cache_registry: Annotated[
        Optional[ProviderCacheRegistry], Depends(get_shared_response_caches)
    ] = None,
    circuit_breakers: Annotated[
        Optional[ProviderCircuitBreakerRegistry], Depends(get_shared_circuit_breakers)
    ] = None,
) -> ProvidersDiagnosticsResponse:
    """Return read-only provider telemetry without issuing external probe calls."""
    registry = metrics_registry or ProviderMetricsRegistry()
    cache_stats: Dict[str, CacheStats] = (
        await cache_registry.stats() if cache_registry is not None else {}
    )
    breaker_snaps = (
        circuit_breakers.snapshots()
        if circuit_breakers is not None
        else ProviderCircuitBreakerRegistry().snapshots()
    )
    snapshots = registry.snapshot_all(
        cache_stats_by_provider=cache_stats,
        circuit_breakers_by_provider=breaker_snaps,
    )
    reports = [ProviderDiagnosticReport.from_snapshot(snap) for snap in snapshots]
    generated_at = datetime.now(timezone.utc)

    return ProvidersDiagnosticsResponse(
        generated_at=generated_at,
        overall_status=_derive_overall_status(reports),
        providers=reports,
    )
