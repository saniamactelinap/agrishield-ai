"""Validated domain schemas for FAO-56 daily ET0 and atmospheric rainfall-minus-ET0 balance."""

from datetime import date as dt_date
from enum import Enum
import math
from typing import Any, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceMetadata
from app.schemas.location import LocationReference


def _validate_finite_non_bool(value: Any) -> Any:
    """Reject boolean and non-finite numeric values before Pydantic field coercion."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Numeric value must not be a boolean.")
    if isinstance(value, (int, float)) and not math.isfinite(float(value)):
        raise ValueError("Numeric value must be finite (not NaN or infinity).")
    return value


class WaterBalanceCalculationStatus(str, Enum):
    """Availability status for daily ET0 or rainfall-minus-ET0 computations."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"


class WaterBalanceDataSource(str, Enum):
    """Supported meteorological stream modes without mixing historical and forecast series."""

    HISTORICAL = "historical"
    FORECAST = "forecast"


class Et0InputCompleteness(BaseModel):
    """Per-day meteorological input availability flags for FAO-56 Penman-Monteith ET0."""

    has_temperature_range: bool = Field(
        ...,
        description="True when both daily Tmin and Tmax (°C) are present",
    )
    has_humidity: bool = Field(
        ...,
        description="True when RHmin/RHmax, RHmean, or Tdew is available",
    )
    has_wind_speed: bool = Field(
        ...,
        description="True when 24h mean wind speed with a known measurement height is available",
    )
    has_solar_radiation: bool = Field(
        ...,
        description="True when measured/modelled solar radiation Rs or sunshine duration n is available",
    )
    has_elevation: bool = Field(
        ...,
        description="True when station/grid elevation in meters is available for atmospheric pressure",
    )
    missing_inputs: List[str] = Field(
        default_factory=list,
        description="Explicit list of missing meteorological inputs preventing ET0 calculation",
    )

    model_config = ConfigDict(extra="forbid")

    @property
    def is_complete(self) -> bool:
        return (
            self.has_temperature_range
            and self.has_humidity
            and self.has_wind_speed
            and self.has_solar_radiation
            and self.has_elevation
            and len(self.missing_inputs) == 0
        )


class DailyEt0Result(BaseModel):
    """Daily reference-grass evapotranspiration (ET0) result from FAO-56 Penman-Monteith.

    Distinct from crop evapotranspiration (ETc), which requires crop-specific Kc coefficients.
    """

    date: dt_date = Field(..., description="Calendar date (UTC) of the daily ET0 calculation")
    et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Reference evapotranspiration ET0 in mm/day (None when inputs are incomplete)",
    )
    calculation_method: str = Field(
        default="FAO-56 Penman-Monteith daily (Eq. 6)",
        min_length=1,
        description="Standardized ET0 computation equation",
    )
    humidity_method: Optional[str] = Field(
        default=None,
        description="Specific FAO-56 vapour pressure equation used (e.g., Eq. 17, Eq. 19)",
    )
    wind_height_m: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Known wind measurement height in meters adjusted to 2 m via Eq. 47",
    )
    status: WaterBalanceCalculationStatus = Field(
        ...,
        description="VALID when all FAO-56 inputs are complete; UNAVAILABLE otherwise",
    )
    input_completeness: Et0InputCompleteness = Field(
        ...,
        description="Detailed meteorological input completeness breakdown",
    )
    data_quality_notes: List[str] = Field(
        default_factory=list,
        description="Diagnostic notes explaining missing inputs or calculation caveats",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Upstream weather provider provenance metadata",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("et0_mm", "wind_height_m", mode="before")
    @classmethod
    def check_finite_numeric(cls, value: Any) -> Any:
        return _validate_finite_non_bool(value)

    @model_validator(mode="after")
    def validate_status_consistency(self) -> "DailyEt0Result":
        if self.status == WaterBalanceCalculationStatus.VALID:
            if self.et0_mm is None:
                raise ValueError("et0_mm cannot be None when status is VALID.")
            if not self.input_completeness.is_complete:
                raise ValueError(
                    "input_completeness must be complete when ET0 status is VALID."
                )
        else:
            if self.et0_mm is not None:
                raise ValueError("et0_mm must be None when status is UNAVAILABLE (do not substitute zero).")
            if not self.input_completeness.missing_inputs and not self.data_quality_notes:
                raise ValueError(
                    "UNAVAILABLE ET0 result must document missing_inputs or data_quality_notes."
                )
        return self


class DailyRainfallBalance(BaseModel):
    """Daily atmospheric rainfall-minus-reference-ET0 balance indicator.

    Represents P - ET0 only, NOT a complete root-zone soil moisture budget.
    Negative values indicate atmospheric evaporative demand exceeded rainfall;
    positive values indicate rainfall exceeded reference ET0.
    """

    date: dt_date = Field(..., description="Calendar date (UTC)")
    rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily precipitation depth in mm (None when missing; never defaulted to zero)",
    )
    et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily FAO-56 reference ET0 in mm/day (None when unavailable)",
    )
    rainfall_minus_et0_mm: Optional[float] = Field(
        default=None,
        description="Daily atmospheric water balance (rainfall_mm - et0_mm) in mm/day",
    )
    status: WaterBalanceCalculationStatus = Field(
        ...,
        description="VALID if both rainfall and ET0 are valid; UNAVAILABLE otherwise",
    )
    status_reason: Optional[str] = Field(
        default=None,
        description="Reason code or explanation when status is UNAVAILABLE",
    )
    et0_details: Optional[DailyEt0Result] = Field(
        default=None,
        description="Optional full daily FAO-56 ET0 calculation details and quality flags",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("rainfall_mm", "et0_mm", "rainfall_minus_et0_mm", mode="before")
    @classmethod
    def check_finite_numeric(cls, value: Any) -> Any:
        return _validate_finite_non_bool(value)

    @model_validator(mode="after")
    def validate_balance_consistency(self) -> "DailyRainfallBalance":
        if self.status == WaterBalanceCalculationStatus.VALID:
            if (
                self.rainfall_mm is None
                or self.et0_mm is None
                or self.rainfall_minus_et0_mm is None
            ):
                raise ValueError(
                    "rainfall_mm, et0_mm, and rainfall_minus_et0_mm must all be populated when status is VALID."
                )
            expected = self.rainfall_mm - self.et0_mm
            if abs(self.rainfall_minus_et0_mm - expected) > 1e-4:
                raise ValueError(
                    f"rainfall_minus_et0_mm ({self.rainfall_minus_et0_mm}) must equal "
                    f"rainfall_mm - et0_mm ({expected:.6f})."
                )
        else:
            if self.rainfall_minus_et0_mm is not None:
                raise ValueError(
                    "rainfall_minus_et0_mm must be None when daily status is UNAVAILABLE."
                )
        return self


class PeriodWaterBalance(BaseModel):
    """Aggregated atmospheric rainfall-minus-reference-ET0 balance across a date window.

    Explicitly tracks missing days and completeness percentage so incomplete periods
    are never misconstrued as full-period water balances.
    """

    assessment_id: str = Field(..., min_length=1, description="Unique balance run identifier")
    location: LocationReference = Field(..., description="Target geographic location")
    data_source_mode: WaterBalanceDataSource = Field(
        ...,
        description="Indicates whether inputs came purely from 'historical' reanalysis or 'forecast' predictions",
    )
    start_date: dt_date = Field(..., description="Inclusive start date (UTC)")
    end_date: dt_date = Field(..., description="Inclusive end date (UTC)")
    total_days: int = Field(..., ge=1, description="Total calendar days in [start_date, end_date]")
    valid_days: int = Field(..., ge=0, description="Number of days with both valid rainfall and valid ET0")
    missing_days: int = Field(..., ge=0, description="Number of calendar days missing or lacking complete inputs")
    completeness_pct: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Percentage of period calendar days with valid daily balance calculations (0 - 100%)",
    )
    is_complete: bool = Field(
        ...,
        description="True only when valid_days == total_days and missing_days == 0",
    )
    total_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Sum of rainfall_mm across valid days (None if valid_days == 0)",
    )
    total_et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Sum of reference et0_mm across valid days (None if valid_days == 0)",
    )
    cumulative_balance_mm: Optional[float] = Field(
        default=None,
        description="Sum of valid daily (rainfall - ET0) values in mm over valid days (None if valid_days == 0)",
    )
    calculation_method: str = Field(
        default="FAO-56 Penman-Monteith daily (Eq. 6); Atmospheric rainfall-minus-ET0 balance",
        min_length=1,
        description="Methodology summary clarifying atmospheric P - ET0 indicator scope",
    )
    daily_records: List[DailyRainfallBalance] = Field(
        ...,
        min_length=1,
        description="Chronological list of daily records spanning the period",
    )
    data_quality_notes: List[str] = Field(
        default_factory=list,
        description="Completeness warnings and meteorological quality notes",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Underlying weather data provenance (historical REANALYSIS or FORECAST)",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "completeness_pct",
        "total_rainfall_mm",
        "total_et0_mm",
        "cumulative_balance_mm",
        mode="before",
    )
    @classmethod
    def check_finite_numeric(cls, value: Any) -> Any:
        return _validate_finite_non_bool(value)

    @model_validator(mode="after")
    def validate_period_consistency(self) -> "PeriodWaterBalance":
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})."
            )
        expected_total_days = (self.end_date - self.start_date).days + 1
        if self.total_days != expected_total_days:
            raise ValueError(
                f"total_days ({self.total_days}) must match inclusive range length ({expected_total_days})."
            )
        if self.valid_days + self.missing_days != self.total_days:
            raise ValueError(
                f"valid_days ({self.valid_days}) + missing_days ({self.missing_days}) must equal total_days ({self.total_days})."
            )
        if self.is_complete != (self.valid_days == self.total_days):
            raise ValueError("is_complete flag must match whether valid_days equals total_days.")
        if self.valid_days == 0:
            if (
                self.total_rainfall_mm is not None
                or self.total_et0_mm is not None
                or self.cumulative_balance_mm is not None
            ):
                raise ValueError(
                    "Aggregate totals must be None when valid_days == 0 (never fabricate zeros for missing data)."
                )
        else:
            if (
                self.total_rainfall_mm is None
                or self.total_et0_mm is None
                or self.cumulative_balance_mm is None
            ):
                raise ValueError(
                    "Aggregate totals must be populated when valid_days > 0."
                )
        return self
