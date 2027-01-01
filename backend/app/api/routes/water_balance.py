"""Atmospheric water balance (FAO-56 ET0 and P - ET0) API routes for AgriShield AI."""

from typing import Annotated
from fastapi import APIRouter, Depends, Query, status

from app.api.routes.weather import get_weather_service
from app.api.schemas.water_balance import WaterBalanceQuery
from app.schemas.water_balance import PeriodWaterBalance
from app.services.water_balance_service import WaterBalanceService
from app.services.weather_service import WeatherService

router = APIRouter(prefix="/water-balance", tags=["Water Balance"])


def get_water_balance_service(
    weather_service: Annotated[WeatherService, Depends(get_weather_service)],
) -> WaterBalanceService:
    """FastAPI dependency providing WaterBalanceService backed by pooled WeatherService."""
    return WaterBalanceService(weather_service=weather_service)


@router.get(
    "",
    response_model=PeriodWaterBalance,
    status_code=status.HTTP_200_OK,
    summary="Calculate Daily FAO-56 ET0 and Atmospheric Rainfall Balance",
    description=(
        "Computes daily grass-reference evapotranspiration (ET0) via the FAO-56 "
        "Penman-Monteith equation, daily rainfall-minus-ET0 balance, cumulative period "
        "totals, and data-completeness indicators from either ERA5 historical reanalysis "
        "or Open-Meteo forecasts (without mixing historical and forecast records). "
        "Note: Rainfall minus ET0 is an atmospheric climatic balance indicator only, "
        "not crop evapotranspiration (ETc) or root-zone soil moisture storage."
    ),
    responses={
        422: {"description": "Invalid coordinates, date window, or data_source mode"},
        502: {"description": "Upstream weather provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather provider is unreachable, rate-limited, or misconfigured"},
    },
)
async def get_water_balance(
    query: Annotated[WaterBalanceQuery, Query()],
    water_balance_service: Annotated[
        WaterBalanceService, Depends(get_water_balance_service)
    ],
) -> PeriodWaterBalance:
    """Return daily FAO-56 ET0, rainfall balance, period summary, and provenance."""
    return await water_balance_service.get_water_balance(
        latitude=query.latitude,
        longitude=query.longitude,
        start_date=query.start_date,
        end_date=query.end_date,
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
