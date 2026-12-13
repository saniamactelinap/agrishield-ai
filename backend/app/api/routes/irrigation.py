"""Irrigation requirement, scheduling, and scenario API routes for AgriShield AI."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.routes.weather import _map_ingestion_error_to_http
from app.api.schemas.irrigation import IrrigationRecommendationQuery
from app.data.crop_coefficients import UnsupportedCropError
from app.data.crop_rooting import UnsupportedCropRootingError
from app.ingestion.exceptions import IngestionError
from app.schemas.irrigation import IrrigationRecommendationResponse
from app.services.irrigation_service import IrrigationService

router = APIRouter(prefix="/irrigation-recommendation", tags=["Irrigation Decision Support"])


def get_irrigation_service() -> IrrigationService:
    """FastAPI dependency providing the application IrrigationService."""
    return IrrigationService()


@router.get(
    "",
    response_model=IrrigationRecommendationResponse,
    status_code=status.HTTP_200_OK,
    summary="Estimate Irrigation Requirements, Trigger Status, and Scenarios",
    description=(
        "Evaluates root-zone irrigation trigger status (Dr vs. RAW), calculates net replenishment "
        "depth relative to a configured target depletion (defaulting to RAW, never silently refilling "
        "to field capacity), computes gross field application when application efficiency is supplied "
        "(leaving gross unavailable when missing), simulates daily scheduling over SoilGrids/weather "
        "water accounting, and builds transparent comparison scenarios."
    ),
    responses={
        422: {"description": "Invalid parameters, unsupported crop, missing initial condition, or invalid target/efficiency"},
        502: {"description": "Upstream weather or soil provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather or soil provider unreachable, rate-limited, or misconfigured"},
    },
)
async def get_irrigation_recommendation(
    query: Annotated[IrrigationRecommendationQuery, Query()],
    irrigation_service: Annotated[IrrigationService, Depends(get_irrigation_service)],
) -> IrrigationRecommendationResponse:
    """Return modelled root-zone irrigation trigger, requirements, schedule, and scenarios."""
    try:
        return await irrigation_service.get_irrigation_recommendation(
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
            irrigation_method=query.irrigation_method,
            application_efficiency=query.application_efficiency,
            use_documented_method_efficiency=query.use_documented_method_efficiency,
            target_depletion_mm=query.target_depletion_mm,
            conservative_target_depletion_mm=query.conservative_target_depletion_mm,
            safety_margin_mm=query.safety_margin_mm,
            include_forecast_comparison=query.include_forecast_comparison,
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
