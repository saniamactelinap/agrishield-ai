"""Domain schemas for root-zone irrigation triggers, requirements, schedules, and scenarios."""

from datetime import date as dt_date
from datetime import datetime
from enum import Enum
import math
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.location import LocationReference
from app.schemas.soil_water import (
    CropRootingProfile,
    InitialSoilWaterCondition,
    SoilHydraulicProperties,
)
from app.schemas.water_balance import WaterBalanceDataSource


def _ensure_finite(value: Optional[float], field_name: str) -> Optional[float]:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite numeric value")
    return value


class IrrigationMethod(str, Enum):
    """Supported irrigation application methods (FAO Training Manual No. 4)."""

    SURFACE = "SURFACE"
    SPRINKLER = "SPRINKLER"
    DRIP = "DRIP"


# Descriptive FAO Irrigation Water Management Training Manual No. 4 (Brouwer et al., 1989)
# indicative field application efficiencies — exposed as reference notes only, never as forced defaults.
DOCUMENTED_METHOD_EFFICIENCY_REFERENCES: Dict[IrrigationMethod, Dict[str, object]] = {
    IrrigationMethod.SURFACE: {
        "indicative_efficiency": 0.60,
        "reference": "FAO Irrigation Water Management Training Manual No. 4 (Brouwer et al., 1989), Annex I (typical 60%)",
    },
    IrrigationMethod.SPRINKLER: {
        "indicative_efficiency": 0.75,
        "reference": "FAO Irrigation Water Management Training Manual No. 4 (Brouwer et al., 1989), Annex I (typical 75%)",
    },
    IrrigationMethod.DRIP: {
        "indicative_efficiency": 0.90,
        "reference": "FAO Irrigation Water Management Training Manual No. 4 (Brouwer et al., 1989), Annex I (typical 90%)",
    },
}


class IrrigationTriggerStatus(str, Enum):
    """Root-zone depletion trigger classification against RAW."""

    NO_IRRIGATION_TRIGGER = "NO_IRRIGATION_TRIGGER"
    IRRIGATION_TRIGGERED = "IRRIGATION_TRIGGERED"
    UNAVAILABLE = "UNAVAILABLE"


class IrrigationCalculationStatus(str, Enum):
    """Availability status of an irrigation calculation."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"


class IrrigationEfficiencySource(str, Enum):
    """Origin of the application efficiency fraction used for gross requirement."""

    USER_PROVIDED = "USER_PROVIDED"
    DOCUMENTED_REFERENCE = "DOCUMENTED_REFERENCE"
    UNAVAILABLE = "UNAVAILABLE"


class IrrigationEfficiency(BaseModel):
    """Validated field application efficiency record (distinct from conveyance efficiency)."""

    method: Optional[IrrigationMethod] = Field(
        default=None,
        description="Irrigation application method, when specified",
    )
    efficiency_fraction: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Field application efficiency fraction in (0, 1]; None when unavailable",
    )
    source_type: IrrigationEfficiencySource = Field(
        ...,
        description="Whether efficiency was user-provided, referenced, or unavailable",
    )
    source_reference: Optional[str] = Field(
        default=None,
        description="Citation or note explaining origin/range of efficiency_fraction",
    )
    provenance: Optional[DataSourceMetadata] = Field(
        default=None,
        description="Provenance metadata for the supplied or referenced efficiency",
    )
    quality_flags: List[str] = Field(default_factory=list, description="Quality/caveat flags")
    status: IrrigationCalculationStatus = Field(..., description="Availability status")
    status_reason: Optional[str] = Field(default=None, description="Reason when unavailable")

    model_config = ConfigDict(extra="forbid")

    @field_validator("efficiency_fraction")
    @classmethod
    def check_finite(cls, value: Optional[float]) -> Optional[float]:
        return _ensure_finite(value, "efficiency_fraction")

    @model_validator(mode="after")
    def validate_efficiency_consistency(self) -> "IrrigationEfficiency":
        if self.status == IrrigationCalculationStatus.VALID:
            if self.efficiency_fraction is None:
                raise ValueError("VALID IrrigationEfficiency requires efficiency_fraction")
            if self.source_type == IrrigationEfficiencySource.UNAVAILABLE:
                raise ValueError("VALID IrrigationEfficiency cannot have source_type=UNAVAILABLE")
        else:
            if self.efficiency_fraction is not None:
                raise ValueError("UNAVAILABLE IrrigationEfficiency must have efficiency_fraction=None")
            if not self.status_reason:
                raise ValueError("UNAVAILABLE IrrigationEfficiency must provide status_reason")
        return self


class IrrigationTriggerAssessment(BaseModel):
    """Trigger evaluation comparing current root-zone depletion Dr against RAW (and optional safety margin)."""

    date: dt_date = Field(..., description="Evaluation date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Evaluated root-zone depletion Dr (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Readily Available Water threshold (mm)")
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Total Available Water capacity (mm)")
    safety_margin_mm: float = Field(
        default=0.0,
        ge=0.0,
        description="Optional conservative margin subtracted from RAW trigger threshold (mm)",
    )
    effective_threshold_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Effective depletion trigger threshold = max(0, RAW - safety_margin_mm) in mm",
    )
    status: IrrigationTriggerStatus = Field(..., description="Trigger classification")
    threshold_margin_mm: Optional[float] = Field(
        default=None,
        description="Depletion minus effective threshold (positive => exceeded threshold) in mm",
    )
    reason: str = Field(..., min_length=1, description="Human-readable decision-support explanation")
    quality_flags: List[str] = Field(default_factory=list, description="Trigger caveats and notes")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "depletion_mm",
        "raw_mm",
        "taw_mm",
        "safety_margin_mm",
        "effective_threshold_mm",
        "threshold_margin_mm",
    )
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)


class IrrigationRequirement(BaseModel):
    """Calculated net and gross irrigation replenishment depths to reach target_depletion_mm."""

    date: dt_date = Field(..., description="Reference calculation date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    net_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Net replenishment depth required at root zone = max(0, Dr_current - Dr_target) in mm",
    )
    gross_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gross field application depth = net / application_efficiency (mm); None if efficiency missing",
    )
    application_loss_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Field application losses = gross - net (mm); None if efficiency missing",
    )
    current_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Current depletion Dr (mm)")
    target_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Target depletion Dr_target (mm)")
    target_source: Optional[str] = Field(default=None, description="Provenance/policy of target_depletion_mm")
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Total Available Water (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Readily Available Water (mm)")
    efficiency: Optional[IrrigationEfficiency] = Field(default=None, description="Application efficiency record")
    status: IrrigationCalculationStatus = Field(..., description="Net requirement availability status")
    gross_status: IrrigationCalculationStatus = Field(..., description="Gross requirement availability status")
    status_reason: Optional[str] = Field(default=None, description="Reason when net requirement is unavailable")
    gross_unavailable_reason: Optional[str] = Field(
        default=None,
        description="Reason when gross requirement is unavailable (e.g., missing application efficiency)",
    )
    provenance: DataSourceMetadata = Field(..., description="Provenance metadata of requirement estimate")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "net_irrigation_mm",
        "gross_irrigation_mm",
        "application_loss_mm",
        "current_depletion_mm",
        "target_depletion_mm",
        "taw_mm",
        "raw_mm",
    )
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)


class DailyIrrigationSchedulePoint(BaseModel):
    """Single day of simulated soil-water evolution and irrigation trigger evaluation."""

    date: dt_date = Field(..., description="Calendar date")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    rooting_depth_m: Optional[float] = Field(default=None, gt=0.0, description="Effective rooting depth Zr (m)")
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Total Available Water (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Readily Available Water (mm)")
    rainfall_mm: Optional[float] = Field(default=None, ge=0.0, description="Weather precipitation on date (mm)")
    rainfall_source_type: DataSourceType = Field(
        ...,
        description="Explicit distinction between REANALYSIS / OBSERVED vs FORECAST rainfall",
    )
    effective_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Modelled effective rainfall retained in root zone (mm)",
    )
    potential_etc_mm: Optional[float] = Field(default=None, ge=0.0, description="Calculated single-Kc ETc (mm)")
    starting_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Depletion entering day i (mm)")
    pre_irrigation_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Depletion before any simulated same-day irrigation event (mm)",
    )
    trigger_status: IrrigationTriggerStatus = Field(..., description="Irrigation trigger state on day i")
    irrigation_event_planned: bool = Field(
        default=False,
        description="True when a simulated irrigation event was scheduled on day i",
    )
    simulated_net_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Simulated net irrigation depth applied in scenario (mm)",
    )
    simulated_gross_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Simulated gross field application depth (mm), None if efficiency unavailable",
    )
    simulated_application_loss_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Simulated field application losses (mm), None if efficiency unavailable",
    )
    ending_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Post-irrigation root-zone depletion at end of day i (mm)",
    )
    remaining_available_water_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Remaining available water above wilting point at end of day i (mm)",
    )
    status: IrrigationCalculationStatus = Field(..., description="Day calculation status")
    status_reason: Optional[str] = Field(default=None, description="Explicit reason when day calculation unavailable")
    quality_flags: List[str] = Field(default_factory=list, description="Provenance & simulation flags")

    model_config = ConfigDict(extra="forbid")


class IrrigationSchedule(BaseModel):
    """Period irrigation simulation schedule preserving completeness and water totals."""

    start_date: dt_date = Field(..., description="Schedule start date")
    end_date: dt_date = Field(..., description="Schedule end date")
    potential_irrigation_dates: List[dt_date] = Field(
        default_factory=list,
        description="Dates where simulated trigger condition fired",
    )
    trigger_threshold_description: str = Field(..., min_length=1, description="Trigger threshold definition")
    target_depletion_mm: Optional[float] = Field(default=None, ge=0.0, description="Configured replenishment target (mm)")
    target_depletion_source: Optional[str] = Field(default=None, description="Origin of replenishment target policy")
    daily_records: List[DailyIrrigationSchedulePoint] = Field(default_factory=list, description="Daily simulation points")
    total_net_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative simulated net irrigation over valid days (mm)",
    )
    total_gross_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative simulated gross irrigation (mm); None when efficiency unavailable",
    )
    total_application_loss_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Cumulative field application losses (mm); None when efficiency unavailable",
    )
    total_rainfall_mm: Optional[float] = Field(default=None, ge=0.0, description="Total period rainfall (mm)")
    total_effective_rainfall_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Total modelled effective rainfall retained (mm)",
    )
    total_etc_mm: Optional[float] = Field(default=None, ge=0.0, description="Cumulative crop ETc (mm)")
    valid_days: int = Field(..., ge=0, description="Days successfully scheduled")
    missing_days: int = Field(..., ge=0, description="Days unavailable due to missing inputs")
    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Schedule completeness percentage")
    completeness_flag: str = Field(..., min_length=1, description="Completeness summary flag")
    warnings: List[str] = Field(default_factory=list, description="Explicit caveats and incomplete-data notices")
    scientific_assumptions: List[str] = Field(default_factory=list, description="Explicit scheduling assumptions")

    model_config = ConfigDict(extra="forbid")


class IrrigationScenario(BaseModel):
    """Named irrigation management / rainfall / efficiency comparison scenario."""

    scenario_id: str = Field(..., min_length=1, description="Unique scenario key")
    scenario_name: str = Field(..., min_length=1, description="Readable scenario title")
    scenario_description: str = Field(..., min_length=1, description="Detailed scenario description")
    assumptions: List[str] = Field(default_factory=list, description="Explicit management assumptions")
    rainfall_assumption: str = Field(..., min_length=1, description="Observed vs forecast vs zero-rain assumption")
    forecast_uncertainty_note: Optional[str] = Field(
        default=None,
        description="Uncertainty warning when forecast rainfall is utilized",
    )
    efficiency: Optional[IrrigationEfficiency] = Field(default=None, description="Scenario application efficiency")
    schedule: IrrigationSchedule = Field(..., description="Simulated schedule under this scenario")
    net_irrigation_mm: Optional[float] = Field(default=None, ge=0.0, description="Scenario total net irrigation (mm)")
    gross_irrigation_mm: Optional[float] = Field(default=None, ge=0.0, description="Scenario total gross irrigation (mm)")
    water_saved_net_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Net water saved relative to baseline (positive only when baseline exceeds scenario)",
    )
    water_saved_gross_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gross water saved relative to baseline, when both efficiencies available",
    )
    difference_from_baseline_net_mm: Optional[float] = Field(
        default=None,
        description="Scenario net minus baseline net (negative = water savings, positive = additional need)",
    )
    difference_from_baseline_gross_mm: Optional[float] = Field(
        default=None,
        description="Scenario gross minus baseline gross, when both available",
    )
    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Scenario completeness percentage")
    limitations: List[str] = Field(default_factory=list, description="Known scientific and operational limitations")

    model_config = ConfigDict(extra="forbid")


class IrrigationRecommendationResponse(BaseModel):
    """Complete decision-support payload returned by IrrigationService and GET /api/irrigation-recommendation."""

    location: LocationReference = Field(..., description="Target geographic location")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    crop_name: Optional[str] = Field(default=None, description="Crop display name")
    planting_date: Optional[dt_date] = Field(default=None, description="Planting date")
    start_date: dt_date = Field(..., description="Evaluation period start date")
    end_date: dt_date = Field(..., description="Evaluation period end date")
    data_source_mode: WaterBalanceDataSource = Field(..., description="Meteorological stream mode: historical or forecast")
    initial_condition: Optional[InitialSoilWaterCondition] = Field(default=None, description="Initial moisture provenance")
    hydraulic_properties: Optional[SoilHydraulicProperties] = Field(default=None, description="Root-zone hydraulic properties")
    rooting_profile: Optional[CropRootingProfile] = Field(default=None, description="Crop rooting profile")
    current_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Root-zone depletion at end of period before scheduled replenishment (or start state)",
    )
    taw_mm: Optional[float] = Field(default=None, gt=0.0, description="Current Total Available Water (mm)")
    raw_mm: Optional[float] = Field(default=None, gt=0.0, description="Current Readily Available Water (mm)")
    trigger_assessment: IrrigationTriggerAssessment = Field(..., description="Primary RAW trigger assessment")
    immediate_requirement: IrrigationRequirement = Field(..., description="Net/gross requirement summary")
    efficiency: IrrigationEfficiency = Field(..., description="Application efficiency record")
    schedule: IrrigationSchedule = Field(..., description="Simulated daily irrigation schedule")
    scenarios: List[IrrigationScenario] = Field(default_factory=list, description="Comparative scenarios")
    decision_support_notice: str = Field(
        default=(
            "Modelled irrigation decision support only, not guaranteed agronomic advice; "
            "verify actual field soil moisture, physical water availability, and delivery capacity."
        ),
        description="Scientific disclaimer separating modelled support from field execution",
    )
    soil_source: Optional[DataSourceMetadata] = Field(default=None, description="Soil input provenance")
    weather_source: DataSourceMetadata = Field(..., description="Weather ET0/rainfall provenance")
    kc_source: Optional[DataSourceMetadata] = Field(default=None, description="Crop coefficient dataset provenance")
    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Overall calculation completeness percentage")
    completeness_flag: str = Field(..., min_length=1, description="Completeness summary flag")
    status_reason: Optional[str] = Field(default=None, description="Reason when unavailable or incomplete")
    warnings: List[str] = Field(default_factory=list, description="Uncertainties and data-quality warnings")
    scientific_assumptions: List[str] = Field(default_factory=list, description="Explicit scientific assumptions")
    calculated_at: datetime = Field(..., description="Actual UTC calculation timestamp")

    model_config = ConfigDict(extra="forbid")
