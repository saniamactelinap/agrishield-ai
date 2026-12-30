"""API request schemas for AgriShield AI FAO-56 water balance endpoints."""

from datetime import date as dt_date, datetime, timedelta, timezone
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api.schemas.validators import (
    reject_bool_input,
    require_finite_float,
    strip_non_blank_str,
)
from app.ingestion.providers.weather.era5 import ERA5_MIN_START_DATE
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.water_balance.et0 import MAX_ELEVATION_M, MIN_ELEVATION_M
from app.services.water_balance_service import OPEN_METEO_MAX_FORECAST_HORIZON_DAYS


MAX_WATER_BALANCE_WINDOW_DAYS: int = 366


class WaterBalanceQuery(BaseModel):
    """Validated query parameters for daily FAO-56 ET0 and P - ET0 balance requests."""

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
    start_date: dt_date = Field(
        ...,
        description="Inclusive period start date in YYYY-MM-DD format",
    )
    end_date: dt_date = Field(
        ...,
        description="Inclusive period end date in YYYY-MM-DD format",
    )
    data_source: WaterBalanceDataSource = Field(
        default=WaterBalanceDataSource.HISTORICAL,
        description="Weather stream source mode: 'historical' (ERA5) or 'forecast' (Open-Meteo)",
    )
    elevation_m: Optional[float] = Field(
        default=None,
        ge=MIN_ELEVATION_M,
        le=MAX_ELEVATION_M,
        description="Optional site elevation override in meters above sea level (-450 to 9000 m)",
    )

    # Optional administrative location metadata supported by LocationReference
    state_id: Optional[str] = Field(default=None, min_length=1, description="Optional state identifier")
    state_name: Optional[str] = Field(default=None, min_length=1, description="Optional state display name")
    district_id: Optional[str] = Field(default=None, min_length=1, description="Optional district identifier")
    district_name: Optional[str] = Field(default=None, min_length=1, description="Optional district display name")
    block_id: Optional[str] = Field(default=None, min_length=1, description="Optional block or taluk identifier")
    block_name: Optional[str] = Field(default=None, min_length=1, description="Optional block display name")
    village_id: Optional[str] = Field(default=None, min_length=1, description="Optional village identifier")
    village_name: Optional[str] = Field(default=None, min_length=1, description="Optional village display name")
    lgd_code: Optional[int] = Field(default=None, gt=0, description="Optional Indian LGD code")

    model_config = ConfigDict(extra="forbid")

    @field_validator("latitude", "longitude", "elevation_m", "lgd_code", mode="before")
    @classmethod
    def reject_boolean_numbers(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator("latitude", "longitude", "elevation_m")
    @classmethod
    def validate_finite_numbers(cls, value: Optional[float], info) -> Optional[float]:
        return require_finite_float(value, info.field_name)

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

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def enforce_date_only_input(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            raise ValueError("Expected a calendar date (YYYY-MM-DD), not a datetime object.")
        if isinstance(value, (int, float, bool)):
            raise ValueError("Expected an ISO-8601 date string (YYYY-MM-DD) or date object.")
        return value

    @model_validator(mode="after")
    def validate_date_window_for_source(self) -> "WaterBalanceQuery":
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})."
            )

        span_days = (self.end_date - self.start_date).days + 1
        if span_days > MAX_WATER_BALANCE_WINDOW_DAYS:
            raise ValueError(
                f"Requested date range ({span_days} days) exceeds maximum supported "
                f"{MAX_WATER_BALANCE_WINDOW_DAYS}-day window."
            )

        today_utc = datetime.now(timezone.utc).date()
        if self.data_source == WaterBalanceDataSource.HISTORICAL:
            if self.start_date < ERA5_MIN_START_DATE:
                raise ValueError(
                    f"start_date ({self.start_date}) precedes historical ERA5 availability ({ERA5_MIN_START_DATE})."
                )
            if self.end_date > today_utc:
                raise ValueError(
                    f"end_date ({self.end_date}) cannot be in the future when data_source is 'historical'."
                )
        elif self.data_source == WaterBalanceDataSource.FORECAST:
            if self.start_date < today_utc:
                raise ValueError(
                    f"start_date ({self.start_date}) cannot precede current UTC date ({today_utc}) "
                    "when data_source is 'forecast'."
                )
            max_forecast_end = today_utc + timedelta(days=OPEN_METEO_MAX_FORECAST_HORIZON_DAYS - 1)
            if self.end_date > max_forecast_end:
                raise ValueError(
                    f"end_date ({self.end_date}) exceeds the {OPEN_METEO_MAX_FORECAST_HORIZON_DAYS}-day "
                    f"forecast horizon ending {max_forecast_end}."
                )

        return self
