"""API request and response schemas for the weather endpoints."""

from datetime import datetime
import math
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ingestion.base import IngestionResult
from app.ingestion.providers.weather import ForecastGranularity
from app.schemas.weather import WeatherForecastSeries


class WeatherForecastQuery(BaseModel):
    """Validated query parameters for retrieving agricultural weather forecasts."""

    latitude: float = Field(
        ...,
        ge=-90.0,
        le=90.0,
        description="Target latitude in decimal degrees (WGS 84, -90.0 to 90.0)",
    )
    longitude: float = Field(
        ...,
        ge=-180.0,
        le=180.0,
        description="Target longitude in decimal degrees (WGS 84, -180.0 to 180.0)",
    )
    granularity: ForecastGranularity = Field(
        default=ForecastGranularity.DAILY,
        description="Forecast temporal granularity: 'daily' or 'hourly'",
    )
    forecast_days: int = Field(
        default=7,
        ge=1,
        le=16,
        description="Forecast horizon in days (1 to 16)",
    )

    # Optional administrative location metadata supported by LocationReference
    state_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional state identifier",
    )
    state_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional state display name",
    )
    district_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional district identifier",
    )
    district_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional district display name",
    )
    block_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional block or taluk identifier",
    )
    block_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional block display name",
    )
    village_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional village identifier",
    )
    village_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional village display name",
    )
    lgd_code: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional Indian Local Government Directory (LGD) code",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("latitude", "longitude")
    @classmethod
    def validate_finite_coordinates(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Coordinate value must be finite.")
        return value


class WeatherForecastResponse(WeatherForecastSeries):
    """Weather forecast API response extending WeatherForecastSeries with request metadata."""

    granularity: ForecastGranularity = Field(
        ...,
        description="Forecast temporal granularity used for this series",
    )
    fetched_at: datetime = Field(
        ...,
        description="UTC timestamp when upstream forecast retrieval ran",
    )
    duration_ms: float = Field(
        ...,
        ge=0.0,
        description="End-to-end provider fetch and normalization duration in milliseconds",
    )

    @classmethod
    def from_ingestion_result(
        cls,
        result: IngestionResult[WeatherForecastSeries],
        granularity: ForecastGranularity,
    ) -> "WeatherForecastResponse":
        """Construct an API response directly from a WeatherService IngestionResult."""
        series = result.data
        return cls(
            series_id=series.series_id,
            generated_at=series.generated_at,
            location=series.location,
            points=series.points,
            source=series.source,
            granularity=granularity,
            fetched_at=result.fetched_at,
            duration_ms=result.duration_ms,
        )
