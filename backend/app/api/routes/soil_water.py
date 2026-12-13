"""Root-zone soil water balance and stress threshold API routes for AgriShield AI."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.routes.weather import _map_ingestion_error_to_http
from app.api.schemas.soil_water import SoilWaterBalanceQuery
from app.data.crop_coefficients import UnsupportedCropError
from app.data.crop_rooting import UnsupportedCropRootingError
from app.ingestion.exceptions import IngestionError
from app.schemas.soil_water import PeriodSoilWaterSummary
from app.services.soil_water_service import SoilWaterService

router = APIRouter(prefix="/soil-water-balance", tags=["Root-Zone Soil Water"])


def get_soil_water_service() -> SoilWaterService:
    """FastAPI dependency providing the application SoilWaterService."""
    return SoilWaterService()


@router.get(
    "",
    response_model=PeriodSoilWaterSummary,
    status_code=status.HTTP_200_OK,
    summary="Calculate Root-Zone Soil Water Balance and Stress Thresholds",
    description=(
        "Integrates SoilGrids 2.0 horizon properties via Saxton & Rawls (2006) pedotransfer "
        "functions, FAO-56 Table 22 crop rooting depths and Eq. 83 depletion fractions, daily ETc, "
        "rainfall, storage-bounded effective rainfall (P_eff = P - RO - DP), and sequential daily "
        "root-zone depletion (Dr). Requires an explicit initial moisture state (never silently assumes "
        "field capacity) and clearly distinguishes modelled estimates from direct measurements."
    ),
    responses={
        422: {"description": "Invalid parameters, unsupported crop, missing initial state, or bad override"},
        502: {"description": "Upstream weather or soil provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather or soil provider unreachable, rate-limited, or misconfigured"},
    },
)
async def get_soil_water_balance(
    query: Annotated[SoilWaterBalanceQuery, Query()],
    soil_water_service: Annotated[SoilWaterService, Depends(get_soil_water_service)],
) -> PeriodSoilWaterSummary:
    """Return daily root-zone soil water accounting, TAW/RAW, stress threshold status, and provenance."""
    try:
        return await soil_water_service.get_soil_water_balance(
            latitude=query.latitude,
            longitude=query.longitude,
            crop_id=query.crop_id,
            start_date=query.start_date,
            end_date=query.end_date,
            planting_date=query.planting_date,
            expected_harvest_date=query.expected_harvest_date,
            data_source_mode=query.data_source,
            elevation_m=query.elevation_m,
            initial_depletion_mm=query.initial_depletion_mm,
            measured_vwc_m3_m3=query.measured_vwc_m3_m3,
            measured_source_name=query.measured_source_name,
            initial_scenario=query.initial_scenario,
            override_rooting_depth_m=query.override_rooting_depth_m,
            override_field_capacity_m3_m3=query.override_field_capacity_m3_m3,
            override_wilting_point_m3_m3=query.override_wilting_point_m3_m3,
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
    except (UnsupportedCropError, UnsupportedCropRootingError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
