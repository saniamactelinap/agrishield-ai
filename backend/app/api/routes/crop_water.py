"""Crop coefficient (Kc) and crop evapotranspiration (ETc) API routes for AgriShield AI."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.routes.weather import _map_ingestion_error_to_http
from app.api.schemas.crop_water import CropWaterQuery
from app.data.crop_coefficients import UnsupportedCropError
from app.ingestion.exceptions import IngestionError
from app.schemas.crop_coefficient import PeriodCropWaterSummary
from app.services.crop_water_service import CropWaterService

router = APIRouter(prefix="/crop-water", tags=["Crop Water"])


def get_crop_water_service() -> CropWaterService:
    """FastAPI dependency providing the application CropWaterService."""
    return CropWaterService()


@router.get(
    "",
    response_model=PeriodCropWaterSummary,
    status_code=status.HTTP_200_OK,
    summary="Calculate Daily FAO-56 Crop Coefficient (Kc) and Crop Evapotranspiration (ETc)",
    description=(
        "Evaluates daily single crop coefficients (Kc) from sourced FAO-56 Table 11 & Table 12 "
        "profiles using Chapter 6 linear interpolation (Equation 66) and computes daily crop "
        "evapotranspiration (ETc = Kc * ET0) against ERA5 historical reanalysis or Open-Meteo "
        "forecast ET0 without mixing historical and forecast provenance. "
        "When planting_date is omitted, returns an explicit MISSING_CALENDAR status rather than "
        "guessing growth stages. Does not apply effective rainfall or root-zone water balance."
    ),
    responses={
        422: {"description": "Invalid coordinates, date window, unsupported crop, or calendar error"},
        502: {"description": "Upstream weather provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather provider is unreachable, rate-limited, or misconfigured"},
    },
)
async def get_crop_water(
    query: Annotated[CropWaterQuery, Query()],
    crop_water_service: Annotated[CropWaterService, Depends(get_crop_water_service)],
) -> PeriodCropWaterSummary:
    """Return daily FAO-56 Kc, ETc, completeness indicators, and full provenance."""
    try:
        return await crop_water_service.get_crop_water(
            latitude=query.latitude,
            longitude=query.longitude,
            crop_id=query.crop_id,
            start_date=query.start_date,
            end_date=query.end_date,
            planting_date=query.planting_date,
            expected_harvest_date=query.expected_harvest_date,
            data_source_mode=query.data_source,
            elevation_m=query.elevation_m,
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
    except (UnsupportedCropError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
