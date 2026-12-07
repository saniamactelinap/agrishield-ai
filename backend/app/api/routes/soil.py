"""Soil intelligence API routes for AgriShield AI."""

import math
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.schemas.soil import SoilProfileQuery
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.schemas.soil import ModelledSoilProfile
from app.services.soil_service import SoilService

router = APIRouter(prefix="/soil", tags=["Soil"])


def get_soil_service() -> SoilService:
    """FastAPI dependency providing the application SoilService."""
    return SoilService()


def _map_ingestion_error_to_http(exc: IngestionError) -> HTTPException:
    """Translate domain ingestion exceptions into safe HTTPException responses."""
    if isinstance(exc, ProviderConnectionError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Soil data provider is currently unavailable.",
        )
    if isinstance(exc, ProviderRateLimitError):
        headers = None
        if exc.retry_after_seconds is not None:
            headers = {"Retry-After": str(math.ceil(exc.retry_after_seconds))}
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Soil data provider rate limit exceeded. Please retry later.",
            headers=headers,
        )
    if isinstance(exc, (ProviderAuthenticationError, ProviderAccessVerificationError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Soil data provider authentication or configuration failure.",
        )
    if isinstance(exc, (DataExtractionError, SchemaNormalizationError)):
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream soil provider returned invalid or incompatible data.",
        )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Unable to retrieve soil data from upstream provider.",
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
    try:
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
    except IngestionError as exc:
        raise _map_ingestion_error_to_http(exc) from exc
