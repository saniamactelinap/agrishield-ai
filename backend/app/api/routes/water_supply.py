"""Water availability, demand-supply reconciliation, and constraint API routes for AgriShield AI."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.routes.weather import _map_ingestion_error_to_http
from app.api.schemas.water_supply import WaterSupplyAssessmentQuery
from app.data.crop_coefficients import UnsupportedCropError
from app.data.crop_rooting import UnsupportedCropRootingError
from app.ingestion.exceptions import IngestionError
from app.schemas.water_supply import WaterSupplyAssessment
from app.services.water_supply.source_registry import WaterSourceRegistryError
from app.services.water_supply_service import WaterSupplyService

router = APIRouter(prefix="/water-supply-assessment", tags=["Water Supply Constraints"])


def get_water_supply_service() -> WaterSupplyService:
    """FastAPI dependency providing the application WaterSupplyService."""
    return WaterSupplyService()


@router.get(
    "",
    response_model=WaterSupplyAssessment,
    status_code=status.HTTP_200_OK,
    summary="Assess Water Availability, Delivery Constraints, and Irrigation Supply Deficits",
    description=(
        "Reconciles Step 12 field irrigation demand (mm converted via irrigated_area_ha) against "
        "explicitly supplied water sources, operating/allocation limits, and conveyance efficiency "
        "(separated strictly from field application efficiency). Returns UNAVAILABLE or EXPIRED_DATA "
        "whenever supply data or efficiency inputs are missing or expired, and never claims pump "
        "control or physical supply feasibility without valid data."
    ),
    responses={
        422: {"description": "Invalid parameters, contradictory sources/records, unsupported crop, or bad constraints"},
        502: {"description": "Upstream weather or soil provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather or soil provider unreachable, rate-limited, or misconfigured"},
    },
)
async def get_water_supply_assessment(
    query: Annotated[WaterSupplyAssessmentQuery, Query()],
    water_supply_service: Annotated[WaterSupplyService, Depends(get_water_supply_service)],
) -> WaterSupplyAssessment:
    """Return irrigation demand, verified water supply, deficit analysis, schedule, and scenarios."""
    try:
        sources, records, limits, constraint = query.build_supply_inputs()
        return await water_supply_service.assess_water_supply(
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
            safety_margin_mm=query.safety_margin_mm,
            irrigated_area_ha=query.irrigated_area_ha,
            sources=sources,
            supply_records=records,
            allocation_limits=limits,
            delivery_constraint=constraint,
            reduced_supply_factor=query.reduced_supply_factor,
            hypothetical_allocation_cap_m3=query.hypothetical_allocation_cap_m3,
            additional_supply_m3=query.additional_supply_m3,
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
    except (
        UnsupportedCropError,
        UnsupportedCropRootingError,
        WaterSourceRegistryError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
