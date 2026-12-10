"""Domain schemas for FAO-56 crop coefficients (Kc) and crop evapotranspiration (ETc)."""

from datetime import date as dt_date
from datetime import datetime
from enum import Enum
import math
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceMetadata
from app.schemas.location import LocationReference
from app.schemas.water_balance import WaterBalanceDataSource


class Fao56GrowthStage(str, Enum):
    """Four standard FAO-56 crop coefficient curve growth stages."""

    INITIAL = "INITIAL"
    DEVELOPMENT = "DEVELOPMENT"
    MID_SEASON = "MID_SEASON"
    LATE_SEASON = "LATE_SEASON"


class KcDeterminationMethod(str, Enum):
    """Method used to determine a daily single crop coefficient (Kc)."""

    FAO56_STAGE_CONSTANT = "FAO56_STAGE_CONSTANT"
    FAO56_LINEAR_INTERPOLATION = "FAO56_LINEAR_INTERPOLATION"
    UNAVAILABLE = "UNAVAILABLE"


class CalendarDateSource(str, Enum):
    """Provenance classification for crop growth calendar dates."""

    USER_PROVIDED = "USER_PROVIDED"
    OBSERVED = "OBSERVED"
    ESTIMATED = "ESTIMATED"


class CropWaterCalculationStatus(str, Enum):
    """Status of a daily or seasonal crop water calculation."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"


def _ensure_finite(value: Optional[float], field_name: str) -> Optional[float]:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite numeric value")
    return value


class CropCoefficientProfile(BaseModel):
    """Sourced FAO-56 single crop coefficient profile for an agricultural crop."""

    crop_id: str = Field(..., min_length=1, description="Canonical lowercase crop identifier (e.g., 'rice')")
    crop_name: str = Field(..., min_length=1, description="Human-readable crop name")
    crop_variety: Optional[str] = Field(
        default=None,
        description="Specific cultivar or variety classification when documented",
    )
    reference_surface: str = Field(
        default="FAO-56 grass reference (clipped grass, height 0.12 m)",
        description="Reference evapotranspiration surface associated with these Kc values",
    )

    kc_ini: float = Field(..., gt=0.0, le=2.0, description="Initial stage single crop coefficient (dimensionless)")
    kc_mid: float = Field(..., gt=0.0, le=2.0, description="Mid-season single crop coefficient (dimensionless)")
    kc_end: float = Field(..., gt=0.0, le=2.0, description="End of late-season single crop coefficient (dimensionless)")

    initial_stage_days: int = Field(..., gt=0, description="Initial growth stage duration in days (L_ini)")
    development_stage_days: int = Field(..., gt=0, description="Crop development stage duration in days (L_dev)")
    mid_season_stage_days: int = Field(..., gt=0, description="Mid-season growth stage duration in days (L_mid)")
    late_season_stage_days: int = Field(..., gt=0, description="Late-season growth stage duration in days (L_late)")

    max_plant_height_m: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=15.0,
        description="Mean maximum crop height in meters from FAO-56 Table 12",
    )

    dataset_version: str = Field(..., min_length=1, description="Version identifier of the coefficient registry dataset")
    reference_source: str = Field(..., min_length=1, description="Primary authoritative publication reference")
    source_publication_id: str = Field(
        ...,
        min_length=1,
        description="Structured citation identifier (e.g., 'FAO-IDP-56-T11-T12')",
    )
    climatic_applicability: str = Field(
        ...,
        min_length=1,
        description="Documented reference climate conditions for these coefficients",
    )
    geographic_applicability: str = Field(
        ...,
        min_length=1,
        description="Geographic or regional scope documented by the source",
    )
    assumptions: List[str] = Field(
        default_factory=list,
        description="Agronomic and management assumptions underlying the tabulated profile",
    )
    limitations: List[str] = Field(
        default_factory=list,
        description="Known scientific limitations and non-transferability notes",
    )
    source: DataSourceMetadata = Field(..., description="Provenance metadata for the coefficient profile")

    model_config = ConfigDict(extra="forbid")

    @field_validator("kc_ini", "kc_mid", "kc_end", "max_plant_height_m")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_profile_consistency(self) -> "CropCoefficientProfile":
        if not self.crop_id.strip():
            raise ValueError("crop_id must not be blank")
        if self.kc_mid < self.kc_ini and self.crop_id != "rice":
            # For standard upland annual crops, canopy growth increases mid-season Kc above initial bare/wet soil.
            raise ValueError("kc_mid cannot be lower than kc_ini for standard crop coefficient curves")
        return self

    @property
    def total_cycle_days(self) -> int:
        """Total growing season length across all four FAO-56 stages."""
        return (
            self.initial_stage_days
            + self.development_stage_days
            + self.mid_season_stage_days
            + self.late_season_stage_days
        )


class CropGrowthCalendar(BaseModel):
    """Crop calendar metadata linking a planting date to FAO-56 stage dates."""

    crop_id: str = Field(..., min_length=1, description="Referenced crop identifier")
    planting_date: Optional[dt_date] = Field(
        default=None,
        description="Sowing or transplanting date; None if unknown",
    )
    expected_harvest_date: Optional[dt_date] = Field(
        default=None,
        description="Expected end-of-season harvest date, when known or derived from stage durations",
    )
    current_stage: Optional[Fao56GrowthStage] = Field(
        default=None,
        description="Active FAO-56 growth stage on the reference date",
    )
    stage_start_date: Optional[dt_date] = Field(
        default=None,
        description="Inclusive start date of the active or evaluated growth stage",
    )
    stage_end_date: Optional[dt_date] = Field(
        default=None,
        description="Inclusive end date of the active or evaluated growth stage",
    )
    calendar_source: Optional[str] = Field(
        default=None,
        description="Origin description for the calendar dates (e.g., user query or field record)",
    )
    date_source_type: CalendarDateSource = Field(
        default=CalendarDateSource.USER_PROVIDED,
        description="Whether calendar dates are user-provided, observed, or estimated",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_calendar_dates(self) -> "CropGrowthCalendar":
        if (
            self.planting_date is not None
            and self.expected_harvest_date is not None
            and self.expected_harvest_date < self.planting_date
        ):
            raise ValueError(
                f"expected_harvest_date ({self.expected_harvest_date}) cannot be before planting_date ({self.planting_date})"
            )
        if (
            self.stage_start_date is not None
            and self.stage_end_date is not None
            and self.stage_end_date < self.stage_start_date
        ):
            raise ValueError(
                f"stage_end_date ({self.stage_end_date}) cannot be before stage_start_date ({self.stage_start_date})"
            )
        if (
            self.planting_date is not None
            and self.stage_start_date is not None
            and self.stage_start_date < self.planting_date
        ):
            raise ValueError("stage_start_date cannot precede planting_date")
        if (
            self.expected_harvest_date is not None
            and self.stage_end_date is not None
            and self.stage_end_date > self.expected_harvest_date
        ):
            raise ValueError("stage_end_date cannot exceed expected_harvest_date")
        return self


class DailyCropCoefficient(BaseModel):
    """Single-day FAO-56 crop coefficient determination and provenance."""

    date: dt_date = Field(..., description="Calendar date of Kc evaluation")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    growth_stage: Optional[Fao56GrowthStage] = Field(
        default=None,
        description="FAO-56 growth stage for the date, or None when outside/unavailable",
    )
    day_of_season: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-indexed day number since planting date, if within active crop cycle",
    )
    kc_value: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=2.0,
        description="Determined daily single crop coefficient (dimensionless), or None if unavailable",
    )
    coefficient_source: Optional[str] = Field(
        default=None,
        description="Publication and dataset citation for the coefficient value",
    )
    determination_method: KcDeterminationMethod = Field(
        ...,
        description="Constant stage lookup vs FAO-56 Equation 66 linear interpolation",
    )
    is_interpolated: bool = Field(
        default=False,
        description="True when Kc was linearly interpolated during development or late-season stages",
    )
    status: CropWaterCalculationStatus = Field(..., description="Validity status of daily Kc determination")
    status_reason: Optional[str] = Field(
        default=None,
        description="Explicit reason when daily Kc is unavailable",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("kc_value")
    @classmethod
    def check_finite_kc(cls, value: Optional[float]) -> Optional[float]:
        return _ensure_finite(value, "kc_value")

    @model_validator(mode="after")
    def validate_status_consistency(self) -> "DailyCropCoefficient":
        if self.status == CropWaterCalculationStatus.VALID:
            if self.kc_value is None or self.growth_stage is None:
                raise ValueError("VALID daily Kc record must include kc_value and growth_stage")
            if self.determination_method == KcDeterminationMethod.UNAVAILABLE:
                raise ValueError("VALID daily Kc record cannot have determination_method=UNAVAILABLE")
        else:
            if self.kc_value is not None:
                raise ValueError("UNAVAILABLE daily Kc record must have kc_value=None")
            if not self.status_reason:
                raise ValueError("UNAVAILABLE daily Kc record must specify status_reason")
        return self


class DailyCropEvapotranspiration(BaseModel):
    """Single-day crop evapotranspiration (ETc = Kc * ET0) calculation result."""

    date: dt_date = Field(..., description="Calendar date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    growth_stage: Optional[Fao56GrowthStage] = Field(
        default=None,
        description="FAO-56 growth stage on this date, if valid",
    )
    et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="FAO-56 daily reference evapotranspiration in mm/day, or None if unavailable",
    )
    kc_value: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=2.0,
        description="Applied daily single crop coefficient (dimensionless), or None if unavailable",
    )
    etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Calculated daily crop evapotranspiration (ETc = Kc * ET0) in mm/day, or None if unavailable",
    )
    rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily precipitation from aligned weather balance in mm/day (informational; effective rainfall not subtracted)",
    )
    status: CropWaterCalculationStatus = Field(..., description="Daily ETc calculation status")
    status_reason: Optional[str] = Field(
        default=None,
        description="Explicit reason when ETc could not be calculated",
    )
    kc_details: Optional[DailyCropCoefficient] = Field(
        default=None,
        description="Detailed daily Kc calculation record and interpolation metadata",
    )
    weather_source: DataSourceMetadata = Field(
        ...,
        description="Provenance metadata of the meteorological ET0 source",
    )
    kc_source: Optional[DataSourceMetadata] = Field(
        default=None,
        description="Provenance metadata of the crop coefficient profile used",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("et0_mm", "kc_value", "etc_mm", "rainfall_mm")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_etc_consistency(self) -> "DailyCropEvapotranspiration":
        if self.status == CropWaterCalculationStatus.VALID:
            if self.et0_mm is None or self.kc_value is None or self.etc_mm is None or self.growth_stage is None:
                raise ValueError(
                    "VALID daily ETc record requires et0_mm, kc_value, etc_mm, and growth_stage"
                )
        else:
            if self.etc_mm is not None:
                raise ValueError("UNAVAILABLE daily ETc record must have etc_mm=None")
            if not self.status_reason:
                raise ValueError("UNAVAILABLE daily ETc record must specify status_reason")
        return self


class PeriodCropWaterSummary(BaseModel):
    """Aggregated crop coefficient and ETc water-demand summary across a date range."""

    location: LocationReference = Field(..., description="Geographic location for weather & ET0")
    crop_id: str = Field(..., min_length=1, description="Requested crop identifier")
    crop_name: Optional[str] = Field(default=None, description="Resolved crop display name, if supported")
    crop_variety: Optional[str] = Field(default=None, description="Resolved crop variety, if documented")
    planting_date: Optional[dt_date] = Field(default=None, description="Crop planting date used for stage mapping")
    expected_harvest_date: Optional[dt_date] = Field(
        default=None,
        description="Derived or supplied expected harvest date for the crop profile",
    )
    start_date: dt_date = Field(..., description="Inclusive summary start date")
    end_date: dt_date = Field(..., description="Inclusive summary end date")
    data_source_mode: WaterBalanceDataSource = Field(
        ...,
        description="Meteorological mode used for ET0: HISTORICAL (ERA5) or FORECAST (Open-Meteo)",
    )
    calculation_method: str = Field(
        default="FAO-56 Single Crop Coefficient (ETc = Kc * ET0)",
        description="Methodology identifier",
    )
    crop_profile: Optional[CropCoefficientProfile] = Field(
        default=None,
        description="Resolved crop coefficient profile, or None if crop is unsupported",
    )
    crop_calendar: Optional[CropGrowthCalendar] = Field(
        default=None,
        description="Resolved crop calendar metadata for the requested period",
    )
    daily_records: List[DailyCropEvapotranspiration] = Field(
        default_factory=list,
        description="Chronological daily ETc records",
    )
    total_et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Sum of valid daily ET0 over valid ETc days in mm, or None if zero valid days",
    )
    total_etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Sum of valid daily ETc over valid days in mm, or None if zero valid days",
    )
    total_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Sum of valid daily rainfall over days with valid precipitation data in mm",
    )
    valid_days: int = Field(..., ge=0, description="Number of days with valid ETc calculation")
    unavailable_days: int = Field(..., ge=0, description="Number of days where ETc could not be calculated")
    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Percentage of requested days with valid ETc")
    completeness_flag: str = Field(
        ...,
        min_length=1,
        description="Explicit status flag summarizing completeness or unavailability reason (e.g., COMPLETE, PARTIAL, UNAVAILABLE)",
    )
    status_reason: Optional[str] = Field(
        default=None,
        description="Detailed explanation when the period summary is incomplete or unavailable",
    )
    weather_source: DataSourceMetadata = Field(
        ...,
        description="Meteorological ET0 data provenance metadata (HISTORICAL reanalysis or FORECAST)",
    )
    kc_source: Optional[DataSourceMetadata] = Field(
        default=None,
        description="Crop coefficient dataset provenance metadata, if resolved",
    )
    calculated_at: datetime = Field(..., description="UTC timestamp when crop water summary was computed")

    model_config = ConfigDict(extra="forbid")

    @field_validator("total_et0_mm", "total_etc_mm", "total_rainfall_mm", "completeness_pct")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_period(self) -> "PeriodCropWaterSummary":
        if self.end_date < self.start_date:
            raise ValueError(f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})")
        if self.calculated_at.tzinfo is None or self.calculated_at.utcoffset() is None:
            raise ValueError("calculated_at must be timezone-aware")
        if self.valid_days == 0 and self.total_etc_mm is not None:
            raise ValueError("total_etc_mm must be None when valid_days is 0")
        return self
