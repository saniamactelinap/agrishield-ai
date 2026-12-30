"""Soil intelligence API routes for AgriShield AI."""

from typing import Annotated
from fastapi import APIRouter, Depends, Query, status

from app.api.schemas.soil import SoilProfileQuery
from app.schemas.soil import ModelledSoilProfile
from app.services.soil_service import SoilService

router = APIRouter(prefix="/soil", tags=["Soil"])


def get_soil_service() -> SoilService:
    """FastAPI dependency providing the application SoilService."""
    return SoilService()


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
