"""API request and response schemas for the weather endpoints."""

from datetime import date, datetime, timezone
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api.schemas.validators import (
    reject_bool_input,
    require_finite_float,
    strip_non_blank_str,
)
from app.core.config import settings
from app.ingestion.base import IngestionResult
from app.ingestion.providers.weather import (
    Era5Dataset,
    Era5Granularity,
    ForecastGranularity,
)
from app.ingestion.providers.weather.era5 import ERA5_MIN_START_DATE
from app.schemas.weather import WeatherForecastSeries


class _WeatherLocationQueryBase(BaseModel):
    """Shared coordinate and optional administrative metadata fields for weather queries."""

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

    @field_validator("latitude", "longitude", "lgd_code", mode="before")
    @classmethod
    def reject_boolean_numbers(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator("latitude", "longitude")
    @classmethod
    def validate_finite_coordinates(cls, value: float, info) -> float:
        result = require_finite_float(value, info.field_name)
        assert result is not None
        return result

    @field_validator(
        "state_id",
        "state_name",
        "district_id",
        "district_name",
        "block_id",
        "block_name",
        "village_id",
        "village_name",
    )
    @classmethod
    def validate_optional_admin_labels(cls, value: Optional[str], info) -> Optional[str]:
        return strip_non_blank_str(value, info.field_name)


class WeatherForecastQuery(_WeatherLocationQueryBase):
    """Validated query parameters for retrieving agricultural weather forecasts."""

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

    @field_validator("forecast_days", mode="before")
    @classmethod
    def reject_boolean_forecast_days(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)


class HistoricalWeatherQuery(_WeatherLocationQueryBase):
    """Validated query parameters for retrieving historical ERA5 weather reanalysis."""

    start_date: date = Field(
        ...,
        description="Inclusive historical start date in YYYY-MM-DD format (from 1940-01-01 onward)",
    )
    end_date: date = Field(
        ...,
        description="Inclusive historical end date in YYYY-MM-DD format (not in the future)",
    )
    granularity: Era5Granularity = Field(
        default=Era5Granularity.DAILY,
        description="Historical temporal granularity: 'daily' or 'hourly'",
    )
    dataset: Era5Dataset = Field(
        default=Era5Dataset.ERA5,
        description="Historical reanalysis dataset identifier (initially 'era5')",
    )

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def enforce_date_only_input(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            raise ValueError(
                "Expected a calendar date (YYYY-MM-DD), not a datetime object."
            )
        if isinstance(value, (int, float, bool)):
            raise ValueError(
                "Expected an ISO-8601 date string (YYYY-MM-DD) or date object."
            )
        return value

    @model_validator(mode="after")
    def validate_historical_date_window(self) -> "HistoricalWeatherQuery":
        if self.start_date < ERA5_MIN_START_DATE:
            raise ValueError(
                f"start_date ({self.start_date}) precedes ERA5 availability ({ERA5_MIN_START_DATE})."
            )
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})."
            )
        today_utc = datetime.now(timezone.utc).date()
        if self.end_date > today_utc:
            raise ValueError(
                f"end_date ({self.end_date}) cannot be in the future for historical reanalysis."
            )
        total_days = (self.end_date - self.start_date).days + 1
        if total_days > settings.ERA5_MAX_RANGE_DAYS:
            raise ValueError(
                f"Requested date range spans {total_days} days, exceeding maximum supported ERA5 range of {settings.ERA5_MAX_RANGE_DAYS} days."
            )
        return self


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
