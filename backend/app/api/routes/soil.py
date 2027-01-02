"""Soil intelligence API routes for AgriShield AI."""

from typing import Annotated, Optional
from fastapi import APIRouter, Depends, Query, status
import httpx

from app.api.schemas.soil import SoilProfileQuery
from app.core.http_pool import (
    get_shared_circuit_breakers,
    get_shared_http_client,
    get_shared_provider_metrics,
    get_shared_response_caches,
)
from app.ingestion.circuit_breaker import ProviderCircuitBreakerRegistry
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.providers.soil import SoilGridsProvider
from app.ingestion.response_cache import ProviderCacheRegistry
from app.schemas.soil import ModelledSoilProfile
from app.services.soil_service import SoilService

router = APIRouter(prefix="/soil", tags=["Soil"])


def get_soil_service(
    http_client: Annotated[Optional[httpx.AsyncClient], Depends(get_shared_http_client)] = None,
    cache_registry: Annotated[Optional[ProviderCacheRegistry], Depends(get_shared_response_caches)] = None,
    metrics_registry: Annotated[Optional[ProviderMetricsRegistry], Depends(get_shared_provider_metrics)] = None,
    circuit_breakers: Annotated[
        Optional[ProviderCircuitBreakerRegistry], Depends(get_shared_circuit_breakers)
    ] = None,
) -> SoilService:
    """FastAPI dependency providing SoilService wired to shared HTTP pool, cache, metrics, and breaker."""
    return SoilService(
        provider=SoilGridsProvider(
            client=http_client,
            response_cache=cache_registry.soilgrids if cache_registry is not None else None,
            metrics_registry=metrics_registry,
            circuit_breaker=circuit_breakers.soilgrids if circuit_breakers is not None else None,
        )
    )


@router.get(
    "/profile",
    response_model=ModelledSoilProfile,
    status_code=status.HTTP_200_OK,
    summary="Retrieve Modelled Soil Property Profile (ISRIC SoilGrids 2.0)",
    description=(
        "Fetches depth-stratified modelled soil properties (pH, organic carbon, "
        "clay/sand/silt fractions, bulk density, CEC, and total nitrogen) from ISRIC "
        "SoilGrids REST API v2.0 at ~250m spatial resolution. Returned values represent "
        "quantified digital soil mapping predictions (DataSourceType.MODELLED) rather than "
        "in-situ laboratory tests or real-time soil moisture sensor readings."
    ),
    responses={
        422: {"description": "Invalid query parameters or out-of-range coordinates"},
        502: {"description": "Upstream soil provider returned malformed or incompatible data"},
        503: {"description": "Upstream soil provider is unreachable, rate-limited, or misconfigured"},
    },
)
async def get_soil_profile(
    query: Annotated[SoilProfileQuery, Query()],
    soil_service: Annotated[SoilService, Depends(get_soil_service)],
) -> ModelledSoilProfile:
    """Return normalized multi-depth modelled soil properties and provenance."""
    return await soil_service.get_soil_profile(
        latitude=query.latitude,
        longitude=query.longitude,
        properties=query.properties,
        depths=query.depths,
        values=query.values,
        state_id=query.state_id,
        state_name=query.state_name,
        district_id=query.district_id,
        district_name=query.district_name,
        block_id=query.block_id,
        block_name=query.block_name,
        village_id=query.village_id,
        village_name=query.village_name,
        lgd_code=query.lgd_code,
    )
