"""Weather forecast and historical reanalysis API routes for AgriShield AI."""

from typing import Annotated, Optional
from fastapi import APIRouter, Depends, Query, status
import httpx

from app.api.schemas.weather import (
    HistoricalWeatherQuery,
    WeatherForecastQuery,
    WeatherForecastResponse,
)
from app.core.http_pool import (
    get_shared_circuit_breakers,
    get_shared_http_client,
    get_shared_provider_metrics,
    get_shared_response_caches,
)
from app.ingestion.circuit_breaker import ProviderCircuitBreakerRegistry
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    OpenMeteoForecastProvider,
)
from app.ingestion.response_cache import ProviderCacheRegistry
from app.schemas.weather import HistoricalWeatherSeries
from app.services.weather_service import WeatherService

router = APIRouter(prefix="/weather", tags=["Weather"])


def get_weather_service(
    http_client: Annotated[Optional[httpx.AsyncClient], Depends(get_shared_http_client)] = None,
    cache_registry: Annotated[Optional[ProviderCacheRegistry], Depends(get_shared_response_caches)] = None,
    metrics_registry: Annotated[Optional[ProviderMetricsRegistry], Depends(get_shared_provider_metrics)] = None,
    circuit_breakers: Annotated[
        Optional[ProviderCircuitBreakerRegistry], Depends(get_shared_circuit_breakers)
    ] = None,
) -> WeatherService:
    """FastAPI dependency providing WeatherService wired to shared HTTP pool, caches, metrics, and breakers."""
    return WeatherService(
        provider=OpenMeteoForecastProvider(
            client=http_client,
            response_cache=cache_registry.forecast if cache_registry is not None else None,
            metrics_registry=metrics_registry,
            circuit_breaker=circuit_breakers.forecast if circuit_breakers is not None else None,
        ),
        historical_provider=Era5HistoricalWeatherProvider(
            client=http_client,
            response_cache=cache_registry.era5 if cache_registry is not None else None,
            metrics_registry=metrics_registry,
            circuit_breaker=circuit_breakers.era5 if circuit_breakers is not None else None,
        ),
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
