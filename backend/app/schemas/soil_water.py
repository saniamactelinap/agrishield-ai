"""Domain schemas for root-zone soil hydraulic capacity, water accounting, and stress thresholds."""

from datetime import date as dt_date
from datetime import datetime
from enum import Enum
import math
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceMetadata
from app.schemas.location import LocationReference
from app.schemas.water_balance import WaterBalanceDataSource


def _ensure_finite(value: Optional[float], field_name: str) -> Optional[float]:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite numeric value")
    return value


class SoilWaterCalculationStatus(str, Enum):
    """Availability status of a daily or hydraulic root-zone calculation."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"


class SoilWaterStressStatus(str, Enum):
    """Modelled root-zone depletion threshold status relative to RAW."""

    NO_STRESS_THRESHOLD_CROSSED = "NO_STRESS_THRESHOLD_CROSSED"
    THRESHOLD_CROSSED = "THRESHOLD_CROSSED"
    UNAVAILABLE = "UNAVAILABLE"


class InitialConditionSourceType(str, Enum):
    """Explicit classification of how initial root-zone depletion (Dr,0) was established."""

    USER_INITIAL_DEPLETION = "USER_INITIAL_DEPLETION"
    MEASURED_SOIL_MOISTURE = "MEASURED_SOIL_MOISTURE"
    SCENARIO_ASSUMPTION = "SCENARIO_ASSUMPTION"
    UNAVAILABLE = "UNAVAILABLE"


class InitialScenarioPreset(str, Enum):
    """Documented explicit initial moisture scenario presets (non-observational assumptions)."""

    FIELD_CAPACITY = "field_capacity"
    HALF_TAW = "half_taw"
    AT_RAW_THRESHOLD = "at_raw_threshold"


class SoilHydraulicProperties(BaseModel):
    """Volumetric soil water retention properties for a depth interval or root zone."""

    depth_interval_label: str = Field(..., min_length=1, description="Horizon or integrated depth label (e.g., '0-50cm')")
    top_depth_cm: float = Field(..., ge=0.0, description="Upper depth boundary in cm")
    bottom_depth_cm: float = Field(..., gt=0.0, description="Lower depth boundary in cm")
    field_capacity_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Volumetric field capacity (-33 kPa) in m³/m³",
    )
    wilting_point_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Volumetric permanent wilting point (-1500 kPa) in m³/m³",
    )
    available_water_capacity_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Available water capacity (theta_FC - theta_WP) in m³/m³",
    )
    saturation_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Estimated saturation water content (porosity) in m³/m³",
    )
    bulk_density_kg_dm3: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Fine-earth bulk density used or estimated (kg/dm³)",
    )
    estimation_method: str = Field(..., min_length=1, description="Pedotransfer or user-override method identifier")
    source_publication: str = Field(..., min_length=1, description="Scientific publication or data origin reference")
    soil_input_provenance: DataSourceMetadata = Field(
        ...,
        description="Provenance metadata of underlying soil texture/carbon inputs or user override",
    )
    quality_flags: List[str] = Field(default_factory=list, description="Domain and conversion quality flags")
    uncertainty_fc_se_m3_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Published standard error of FC estimate (m³/m³), when supported",
    )
    uncertainty_wp_se_m3_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Published standard error of WP estimate (m³/m³), when supported",
    )
    uncertainty_awc_se_m3_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Propagated standard error of AWC estimate (m³/m³), when supported",
    )
    is_user_override: bool = Field(default=False, description="True when hydraulic values came from explicit user override")
    status: SoilWaterCalculationStatus = Field(..., description="Validity status of hydraulic estimation")
    status_reason: Optional[str] = Field(default=None, description="Explicit reason when unavailable")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "top_depth_cm",
        "bottom_depth_cm",
        "field_capacity_m3_m3",
        "wilting_point_m3_m3",
        "available_water_capacity_m3_m3",
        "saturation_m3_m3",
        "bulk_density_kg_dm3",
        "uncertainty_fc_se_m3_m3",
        "uncertainty_wp_se_m3_m3",
        "uncertainty_awc_se_m3_m3",
    )
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_hydraulics(self) -> "SoilHydraulicProperties":
        if self.bottom_depth_cm <= self.top_depth_cm:
            raise ValueError("bottom_depth_cm must exceed top_depth_cm")
        if self.status == SoilWaterCalculationStatus.VALID:
            if (
                self.field_capacity_m3_m3 is None
                or self.wilting_point_m3_m3 is None
                or self.available_water_capacity_m3_m3 is None
            ):
                raise ValueError("VALID SoilHydraulicProperties requires FC, WP, and AWC")
            if self.field_capacity_m3_m3 <= self.wilting_point_m3_m3:
                raise ValueError("field_capacity_m3_m3 must strictly exceed wilting_point_m3_m3")
            expected_awc = self.field_capacity_m3_m3 - self.wilting_point_m3_m3
            if abs(self.available_water_capacity_m3_m3 - expected_awc) > 1e-6:
                raise ValueError("available_water_capacity_m3_m3 must equal field_capacity_m3_m3 - wilting_point_m3_m3")
        else:
            if not self.status_reason:
                raise ValueError("UNAVAILABLE SoilHydraulicProperties requires status_reason")
        return self


class CropRootingProfile(BaseModel):
    """Sourced FAO-56 crop rooting depth and no-stress depletion fraction profile."""

    crop_id: str = Field(..., min_length=1, description="Canonical crop identifier")
    crop_name: str = Field(..., min_length=1, description="Crop display name")
    applicable_crop_type: str = Field(..., min_length=1, description="Crop management/cultivar scope documented by source")
    min_rooting_depth_m: float = Field(
        ...,
        gt=0.0,
        le=1.0,
        description="Initial effective germination/planting rooting depth in meters",
    )
    max_rooting_depth_m: float = Field(
        ...,
        gt=0.0,
        le=5.0,
        description="Selected conservative FAO-56 Table 22 maximum effective rooting depth (m)",
    )
    max_rooting_depth_upper_m: float = Field(
        ...,
        gt=0.0,
        le=5.0,
        description="Upper range of FAO-56 Table 22 maximum effective rooting depth (m)",
    )
    base_depletion_fraction_p: float = Field(
        ...,
        gt=0.0,
        le=0.9,
        description="FAO-56 Table 22 soil water depletion fraction p at baseline ETc = 5 mm/day",
    )
    dataset_version: str = Field(..., min_length=1, description="Dataset version identifier")
    source_publication: str = Field(..., min_length=1, description="Authoritative scientific reference")
    growth_stage_assumptions: List[str] = Field(
        default_factory=list,
        description="Explicit assumptions governing stage-dependent root elongation",
    )
    limitations: List[str] = Field(default_factory=list, description="Applicability boundaries and caveats")
    source: DataSourceMetadata = Field(..., description="Provenance metadata for the rooting profile")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "min_rooting_depth_m",
        "max_rooting_depth_m",
        "max_rooting_depth_upper_m",
        "base_depletion_fraction_p",
    )
    @classmethod
    def check_finite_floats(cls, value: float, info) -> float:
        res = _ensure_finite(value, info.field_name)
        assert res is not None
        return res

    @model_validator(mode="after")
    def validate_rooting_bounds(self) -> "CropRootingProfile":
        if self.max_rooting_depth_m < self.min_rooting_depth_m:
            raise ValueError("max_rooting_depth_m cannot be less than min_rooting_depth_m")
        if self.max_rooting_depth_upper_m < self.max_rooting_depth_m:
            raise ValueError("max_rooting_depth_upper_m cannot be less than max_rooting_depth_m")
        return self


class InitialSoilWaterCondition(BaseModel):
    """Explicit record describing how starting root-zone depletion was initialized."""

    source_type: InitialConditionSourceType = Field(..., description="Origin class of initial soil moisture state")
    initial_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Resolved initial root-zone depletion Dr,0 in mm (0 = field capacity)",
    )
    measured_vwc_m3_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Supplied volumetric water content measurement (m³/m³), if MEASURED_SOIL_MOISTURE",
    )
    scenario_preset: Optional[InitialScenarioPreset] = Field(
        default=None,
        description="Explicit non-observational scenario assumption preset, if SCENARIO_ASSUMPTION",
    )
    description: str = Field(..., min_length=1, description="Clear scientific description of initial state provenance")
    provenance: DataSourceMetadata = Field(..., description="Provenance metadata distinguishing observation vs assumption")

    model_config = ConfigDict(extra="forbid")


class RootZoneWaterState(BaseModel):
    """Single-day capacity and depletion snapshot relative to TAW and RAW."""

    date: dt_date = Field(..., description="Evaluation date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    rooting_depth_m: Optional[float] = Field(default=None, gt=0.0, description="Effective rooting depth Zr on date (m)")
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Total Available Water (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Readily Available Water (mm)")
    depletion_fraction_p: Optional[float] = Field(default=None, gt=0.0, le=0.9, description="Effective depletion fraction p")
    root_zone_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="End-of-day root-zone depletion Dr (mm)")
    remaining_available_water_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Remaining available water above wilting point (TAW - Dr) in mm",
    )
    depletion_fraction_of_taw: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Normalized depletion fraction (Dr / TAW)",
    )
    stress_threshold_status: SoilWaterStressStatus = Field(..., description="Modelled water-stress threshold status")
    initial_condition_source: InitialConditionSourceType = Field(..., description="Source classification of Dr,0")
    status: SoilWaterCalculationStatus = Field(..., description="Calculation availability status")
    status_reason: Optional[str] = Field(default=None, description="Reason when unavailable")

    model_config = ConfigDict(extra="forbid")


class DailySoilWaterBalance(BaseModel):
    """Daily root-zone soil water balance fluxes and end-of-day state."""

    date: dt_date = Field(..., description="Calendar date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    rooting_depth_m: Optional[float] = Field(default=None, gt=0.0, description="Effective rooting depth Zr (m)")
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Total Available Water (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Readily Available Water (mm)")
    depletion_fraction_p: Optional[float] = Field(default=None, gt=0.0, le=0.9, description="Effective depletion fraction p")
    rainfall_mm: Optional[float] = Field(default=None, ge=0.0, description="Total daily precipitation (mm)")
    effective_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Net precipitation retained in root zone (P - RO - DP when modelled) in mm",
    )
    runoff_mm: Optional[float] = Field(default=None, ge=0.0, description="Surface runoff flux RO (mm)")
    runoff_modelled: bool = Field(
        default=False,
        description="True only when surface runoff is explicitly observed/modelled rather than simplified as zero",
    )
    deep_percolation_mm: Optional[float] = Field(default=None, ge=0.0, description="Drainage loss below root zone DP (mm)")
    capillary_rise_mm: Optional[float] = Field(default=None, ge=0.0, description="Capillary rise upward flux CR (mm)")
    capillary_rise_modelled: bool = Field(
        default=False,
        description="True only when groundwater capillary rise is supported by observations",
    )
    potential_etc_mm: Optional[float] = Field(default=None, ge=0.0, description="Single-Kc crop evapotranspiration ETc (mm)")
    effective_etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Realized root-zone ET removal constrained by TAW moisture availability (mm)",
    )
    unmet_atmospheric_etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Potential ETc deficit exceeding TAW wilting limit (accounted explicitly rather than clipped)",
    )
    net_water_input_mm: Optional[float] = Field(
        default=None,
        description="Net infiltrated input minus total moisture losses affecting Dr (mm)",
    )
    starting_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Start-of-day depletion Dr,i-1 (mm)")
    ending_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="End-of-day depletion Dr,i (mm)")
    remaining_available_water_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Remaining available water at end of day (TAW - Dr,i) in mm",
    )
    stress_threshold_status: SoilWaterStressStatus = Field(..., description="Modelled stress threshold status on day i")
    status: SoilWaterCalculationStatus = Field(..., description="Daily accounting validity status")
    status_reason: Optional[str] = Field(default=None, description="Explicit reason when daily balance is unavailable")
    quality_flags: List[str] = Field(default_factory=list, description="Flux/accounting flags and simplifications")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "rooting_depth_m",
        "taw_mm",
        "raw_mm",
        "depletion_fraction_p",
        "rainfall_mm",
        "effective_rainfall_mm",
        "runoff_mm",
        "deep_percolation_mm",
        "capillary_rise_mm",
        "potential_etc_mm",
        "effective_etc_mm",
        "unmet_atmospheric_etc_mm",
        "net_water_input_mm",
        "starting_depletion_mm",
        "ending_depletion_mm",
        "remaining_available_water_mm",
    )
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)


class PeriodSoilWaterSummary(BaseModel):
    """Period summary of root-zone soil hydraulic capacity, water accounting, and threshold crossings."""

    location: LocationReference = Field(..., description="Geographic target location")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    crop_name: Optional[str] = Field(default=None, description="Resolved crop display name, if supported")
    planting_date: Optional[dt_date] = Field(default=None, description="Crop planting date")
    start_date: dt_date = Field(..., description="Inclusive accounting start date")
    end_date: dt_date = Field(..., description="Inclusive accounting end date")
    data_source_mode: WaterBalanceDataSource = Field(..., description="Weather stream mode: historical or forecast")
    valid_days: int = Field(..., ge=0, description="Days with valid soil-water accounting")
    missing_days: int = Field(..., ge=0, description="Days where soil-water accounting could not be evaluated")
    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Accounting completeness percentage")
    completeness_flag: str = Field(..., min_length=1, description="Summary completeness/unavailability flag")
    status_reason: Optional[str] = Field(default=None, description="Detailed explanation when incomplete or unavailable")

    initial_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Initial root-zone depletion Dr,0 (mm)")
    final_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Final end-of-period depletion (mm)")
    initial_condition: Optional[InitialSoilWaterCondition] = Field(
        default=None,
        description="Explicit initial condition provenance and assumptions",
    )
    cumulative_rainfall_mm: Optional[float] = Field(default=None, ge=0.0, description="Total rainfall over valid days (mm)")
    cumulative_effective_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Total net effective rainfall retained in root zone (mm)",
    )
    cumulative_runoff_mm: Optional[float] = Field(default=None, ge=0.0, description="Cumulative runoff flux RO (mm)")
    cumulative_deep_percolation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative deep percolation DP below root zone (mm)",
    )
    cumulative_etc_mm: Optional[float] = Field(default=None, ge=0.0, description="Cumulative potential single-Kc ETc (mm)")
    cumulative_effective_etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative moisture-constrained ET removal (mm)",
    )
    cumulative_unmet_etc_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative atmospheric ETc demand unfulfilled past wilting limit (mm)",
    )
    final_taw_mm: Optional[float] = Field(default=None, gt=0.0, description="End-of-period Total Available Water (mm)")
    final_raw_mm: Optional[float] = Field(default=None, gt=0.0, description="End-of-period Readily Available Water (mm)")
    final_remaining_available_water_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="End-of-period remaining available water (TAW - Dr) in mm",
    )
    stress_threshold_crossing_days: int = Field(
        default=0,
        ge=0,
        description="Count of valid days where Dr > RAW (modelled potential stress threshold crossed)",
    )
    potential_stress_crossed_dates: List[dt_date] = Field(
        default_factory=list,
        description="Dates on which modelled root-zone depletion exceeded RAW",
    )
    hydraulic_properties: Optional[SoilHydraulicProperties] = Field(
        default=None,
        description="Integrated root-zone hydraulic properties",
    )
    horizon_hydraulics: List[SoilHydraulicProperties] = Field(
        default_factory=list,
        description="Per-horizon pedotransfer hydraulic estimates used in integration",
    )
    rooting_profile: Optional[CropRootingProfile] = Field(
        default=None,
        description="Resolved crop rooting depth & depletion fraction profile",
    )
    daily_records: List[DailySoilWaterBalance] = Field(default_factory=list, description="Daily water accounting records")
    soil_source: Optional[DataSourceMetadata] = Field(default=None, description="Underlying soil provenance (MODELLED or user override)")
    weather_source: DataSourceMetadata = Field(..., description="Meteorological ET0/rainfall provenance")
    kc_source: Optional[DataSourceMetadata] = Field(default=None, description="Crop coefficient dataset provenance")
    scientific_methods: List[str] = Field(default_factory=list, description="Citations and equations applied")
    warnings: List[str] = Field(default_factory=list, description="Model simplifications, depth caveats, and uncertainty notes")
    calculated_at: datetime = Field(..., description="Timezone-aware UTC calculation timestamp")

    model_config = ConfigDict(extra="forbid")
