"""Weather forecast API routes for AgriShield AI."""

import math
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.schemas.weather import WeatherForecastQuery, WeatherForecastResponse
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.services.weather_service import WeatherService

router = APIRouter(prefix="/weather", tags=["Weather"])


def get_weather_service() -> WeatherService:
    """FastAPI dependency providing the application WeatherService."""
    return WeatherService()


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
    except ProviderConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider is currently unavailable.",
        ) from exc
    except ProviderRateLimitError as exc:
        headers = None
        if exc.retry_after_seconds is not None:
            headers = {"Retry-After": str(math.ceil(exc.retry_after_seconds))}
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider rate limit exceeded. Please retry later.",
            headers=headers,
        ) from exc
    except (ProviderAuthenticationError, ProviderAccessVerificationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Weather data provider authentication or configuration failure.",
        ) from exc
    except (DataExtractionError, SchemaNormalizationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream weather provider returned invalid or incompatible data.",
        ) from exc
    except IngestionError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to retrieve weather forecast data from upstream provider.",
        ) from exc

    return WeatherForecastResponse.from_ingestion_result(
        result=result,
        granularity=query.granularity,
    )
