"""Weather forecast and historical reanalysis API routes for AgriShield AI."""

import math
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.schemas.weather import (
    HistoricalWeatherQuery,
    WeatherForecastQuery,
    WeatherForecastResponse,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.schemas.weather import HistoricalWeatherSeries
from app.services.weather_service import WeatherService

router = APIRouter(prefix="/weather", tags=["Weather"])


def get_weather_service() -> WeatherService:
    """FastAPI dependency providing the application WeatherService."""
    return WeatherService()


def _map_ingestion_error_to_http(exc: IngestionError) -> HTTPException:
    """Translate domain ingestion exceptions into safe HTTPException responses."""
    if isinstance(exc, ProviderConnectionError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider is currently unavailable.",
        )
    if isinstance(exc, ProviderRateLimitError):
        headers = None
        if exc.retry_after_seconds is not None:
            headers = {"Retry-After": str(math.ceil(exc.retry_after_seconds))}
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider rate limit exceeded. Please retry later.",
            headers=headers,
        )
    if isinstance(exc, (ProviderAuthenticationError, ProviderAccessVerificationError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider authentication or configuration failure.",
        )
    if isinstance(exc, (DataExtractionError, SchemaNormalizationError)):
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream weather provider returned invalid or incompatible data.",
        )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Unable to retrieve weather data from upstream provider.",
    )


@router.get(
    "/forecast",
    response_model=WeatherForecastResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve Agricultural Weather Forecast",
    description=(
        "Fetches hourly or daily weather forecasts from the configured Open-Meteo "
        "provider, normalized to UTC with explicit forecast provenance metadata."
    ),
    responses={
        422: {"description": "Invalid query parameters or out-of-range coordinates"},
        502: {"description": "Upstream weather provider returned malformed or incompatible data"},
        503: {"description": "Upstream weather provider is unreachable, rate-limited, or misconfigured"},
    },
)
async def get_weather_forecast(
    query: Annotated[WeatherForecastQuery, Query()],
    weather_service: Annotated[WeatherService, Depends(get_weather_service)],
) -> WeatherForecastResponse:
    """Return normalized weather forecast points and provenance for a location."""
    try:
        result = await weather_service.get_forecast(
            latitude=query.latitude,
            longitude=query.longitude,
            granularity=query.granularity,
            forecast_days=query.forecast_days,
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

    return WeatherForecastResponse.from_ingestion_result(
        result=result,
        granularity=query.granularity,
    )


@router.get(
    "/historical",
    response_model=HistoricalWeatherSeries,
    status_code=status.HTTP_200_OK,
    summary="Retrieve Historical Weather Reanalysis (ERA5)",
    description=(
        "Fetches hourly or daily ERA5 historical atmospheric reanalysis data from the "
        "Open-Meteo Archive API, normalized to UTC with REANALYSIS provenance metadata. "
        "Note: ERA5 typically has an upstream publication lag of several days behind real time; "
        "incomplete or unavailable trailing periods are not fabricated."
    ),
    responses={
        422: {"description": "Invalid query parameters, coordinates, or historical date window"},
        502: {"description": "Upstream archive provider returned malformed or incompatible data"},
        503: {"description": "Upstream archive provider is unreachable, rate-limited, or misconfigured"},
    },
)
async def get_historical_weather(
    query: Annotated[HistoricalWeatherQuery, Query()],
    weather_service: Annotated[WeatherService, Depends(get_weather_service)],
) -> HistoricalWeatherSeries:
    """Return normalized historical ERA5 weather reanalysis points for a date range."""
    try:
        return await weather_service.get_historical_weather(
            latitude=query.latitude,
            longitude=query.longitude,
            start_date=query.start_date,
            end_date=query.end_date,
            granularity=query.granularity,
            dataset=query.dataset,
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
