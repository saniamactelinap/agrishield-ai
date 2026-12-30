"""Domain schemas for water sources, supply availability, delivery constraints, and reconciliation."""

from datetime import date as dt_date
from datetime import datetime
from enum import Enum
import math
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceMetadata
from app.schemas.irrigation import IrrigationMethod
from app.schemas.location import LocationReference
from app.schemas.water_balance import WaterBalanceDataSource


def _ensure_finite(value: Optional[float], field_name: str) -> Optional[float]:
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite numeric value")
    return value


def _ensure_tz_aware(value: Optional[datetime], field_name: str) -> Optional[datetime]:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{field_name} must be timezone-aware")
    return value


class WaterSourceType(str, Enum):
    """Agricultural water supply source categories."""

    RESERVOIR = "RESERVOIR"
    CANAL = "CANAL"
    GROUNDWATER = "GROUNDWATER"
    RIVER = "RIVER"
    FARM_POND = "FARM_POND"
    RAINWATER_STORAGE = "RAINWATER_STORAGE"
    TANK = "TANK"
    BOREWELL = "BOREWELL"
    OTHER = "OTHER"


class WaterAvailabilityStatus(str, Enum):
    """Availability and verification status for supply records and reconciliation."""

    SUFFICIENT = "SUFFICIENT"
    PARTIALLY_AVAILABLE = "PARTIALLY_AVAILABLE"
    INSUFFICIENT = "INSUFFICIENT"
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    EXPIRED_DATA = "EXPIRED_DATA"


class SupplyDataBasis(str, Enum):
    """Explicit classification of how a supply value was obtained."""

    OBSERVED = "OBSERVED"
    USER_PROVIDED = "USER_PROVIDED"
    ESTIMATED = "ESTIMATED"
    FORECAST = "FORECAST"
    MODELLED = "MODELLED"


class WaterSource(BaseModel):
    """Registered agricultural water source with explicit capacity and provenance metadata."""

    source_id: str = Field(..., min_length=1, description="Unique source identifier")
    name: str = Field(..., min_length=1, description="Human-readable water source name")
    source_type: WaterSourceType = Field(..., description="Water source classification")
    availability_status: WaterAvailabilityStatus = Field(
        ...,
        description="Explicit availability/verification status; existence alone never implies AVAILABLE",
    )
    total_capacity_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Design or maximum storage capacity in m³ (distinct from available volume)",
    )
    current_available_volume_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified currently extractable/usable stored volume in m³",
    )
    daily_flow_rate_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified daily discharge/delivery flow rate in m³/day (distinct from stored volume)",
    )
    is_theoretical_only: bool = Field(
        default=False,
        description="True for unverified potential (e.g., theoretical aquifer recharge) excluded from verified supply",
    )
    location: Optional[LocationReference] = Field(default=None, description="Optional source geographic reference")
    data_basis: SupplyDataBasis = Field(..., description="Observed, user-provided, estimated, forecast, or modelled")
    provenance: DataSourceMetadata = Field(..., description="Full source provenance metadata")
    notes: Optional[str] = Field(default=None, description="Operational notes and restrictions")

    model_config = ConfigDict(extra="forbid")

    @field_validator("total_capacity_m3", "current_available_volume_m3", "daily_flow_rate_m3_day")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_source_consistency(self) -> "WaterSource":
        if not self.source_id.strip():
            raise ValueError("source_id must not be blank")
        if (
            self.total_capacity_m3 is not None
            and self.current_available_volume_m3 is not None
            and self.current_available_volume_m3 > self.total_capacity_m3 + 1e-9
        ):
            raise ValueError(
                f"current_available_volume_m3 ({self.current_available_volume_m3} m³) cannot exceed "
                f"total_capacity_m3 ({self.total_capacity_m3} m³)."
            )
        return self


class WaterSupplyRecord(BaseModel):
    """Time-stamped observation or explicit declaration of water supply for a source."""

    record_id: str = Field(..., min_length=1, description="Unique supply record identifier")
    source_id: str = Field(..., min_length=1, description="Referenced WaterSource identifier")
    source_type: WaterSourceType = Field(..., description="Water source category")
    availability_status: WaterAvailabilityStatus = Field(
        ...,
        description="Record availability status (AVAILABLE, UNAVAILABLE, EXPIRED_DATA, etc.)",
    )
    available_volume_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified stored volume usable over the validity window in m³",
    )
    daily_flow_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified continuous or scheduled flow rate in m³/day",
    )
    operating_limit_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional pump/intake/gate maximum daily withdrawal limit in m³/day",
    )
    observed_at: datetime = Field(..., description="UTC timestamp of measurement or declaration")
    valid_from: Optional[datetime] = Field(default=None, description="Inclusive UTC validity start timestamp")
    valid_until: Optional[datetime] = Field(default=None, description="Inclusive UTC validity expiration timestamp")
    data_basis: SupplyDataBasis = Field(..., description="Observed, user-provided, estimated, forecast, or modelled")
    confidence_note: Optional[str] = Field(default=None, description="Uncertainty or confidence description")
    provenance: DataSourceMetadata = Field(..., description="Source provenance metadata")

    model_config = ConfigDict(extra="forbid")

    @field_validator("available_volume_m3", "daily_flow_m3_day", "operating_limit_m3_day")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @field_validator("observed_at", "valid_from", "valid_until")
    @classmethod
    def check_tz(cls, value: Optional[datetime], info) -> Optional[datetime]:
        return _ensure_tz_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_record_windows(self) -> "WaterSupplyRecord":
        if (
            self.valid_from is not None
            and self.valid_until is not None
            and self.valid_until < self.valid_from
        ):
            raise ValueError("valid_until cannot precede valid_from")
        if self.operating_limit_m3_day is not None and self.daily_flow_m3_day is not None:
            if self.operating_limit_m3_day == 0.0 and self.daily_flow_m3_day > 0.0:
                pass  # Zero operating limit validly throttles flow to 0 m³/day
        return self


class WaterAllocationLimit(BaseModel):
    """Legal, rotational, or infrastructure cap limiting extractable water."""

    limit_id: str = Field(..., min_length=1, description="Allocation rule identifier")
    source_id: Optional[str] = Field(
        default=None,
        description="Specific source_id constrained, or None if cap applies globally across sources",
    )
    max_total_volume_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Maximum permitted withdrawal over the assessment period in m³",
    )
    max_daily_volume_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Maximum permitted daily withdrawal rate in m³/day",
    )
    effective_start_date: Optional[dt_date] = Field(default=None, description="Inclusive start date of limit")
    effective_end_date: Optional[dt_date] = Field(default=None, description="Inclusive end date of limit")
    authority_reference: str = Field(
        default="User-supplied allocation constraint",
        min_length=1,
        description="Canal board / water user association / user-declared rule reference",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("max_total_volume_m3", "max_daily_volume_m3_day")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)

    @model_validator(mode="after")
    def validate_dates_and_bounds(self) -> "WaterAllocationLimit":
        if (
            self.effective_start_date is not None
            and self.effective_end_date is not None
            and self.effective_end_date < self.effective_start_date
        ):
            raise ValueError("effective_end_date cannot precede effective_start_date")
        if self.max_total_volume_m3 is None and self.max_daily_volume_m3_day is None:
            raise ValueError("WaterAllocationLimit requires max_total_volume_m3 or max_daily_volume_m3_day")
        return self


class WaterDeliveryConstraint(BaseModel):
    """Conveyance efficiency and physical delivery limits between source and field."""

    conveyance_efficiency: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Conveyance efficiency fraction e_c in (0, 1] from source headworks to field edge; distinct from field application efficiency",
    )
    max_delivery_rate_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Physical canal/pipe maximum delivery capacity at field edge in m³/day",
    )
    efficiency_source_reference: Optional[str] = Field(
        default=None,
        description="Source or justification for conveyance_efficiency",
    )
    notes: List[str] = Field(default_factory=list, description="Delivery limitation notes")

    model_config = ConfigDict(extra="forbid")

    @field_validator("conveyance_efficiency", "max_delivery_rate_m3_day")
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)


class WaterDemand(BaseModel):
    """Agricultural irrigation demand bridged cleanly from mm depth to m³ volume."""

    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    start_date: dt_date = Field(..., description="Demand period start date")
    end_date: dt_date = Field(..., description="Demand period end date")
    irrigated_area_ha: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Irrigated command area in hectares required to convert mm depth to m³ (1 mm = 10 m³/ha)",
    )
    irrigation_method: Optional[IrrigationMethod] = Field(default=None, description="Field application method")
    field_application_efficiency: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Field application efficiency fraction e_a in (0, 1]",
    )
    net_irrigation_mm: Optional[float] = Field(default=None, ge=0.0, description="Net root-zone requirement (mm)")
    field_gross_irrigation_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gross requirement at field edge = net / e_a (mm)",
    )
    net_irrigation_m3: Optional[float] = Field(default=None, ge=0.0, description="Net requirement volume (m³)")
    field_gross_irrigation_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gross field requirement volume (m³)",
    )
    conveyance_efficiency: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Conveyance efficiency fraction e_c in (0, 1], distinct from field application efficiency",
    )
    conveyance_loss_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Conveyance loss between source and field edge (m³)",
    )
    source_withdrawal_required_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Total water required at source = field_gross_irrigation_m3 / conveyance_efficiency (m³)",
    )
    status_reason: Optional[str] = Field(default=None, description="Reason if demand volume is unavailable")

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "irrigated_area_ha",
        "field_application_efficiency",
        "net_irrigation_mm",
        "field_gross_irrigation_mm",
        "net_irrigation_m3",
        "field_gross_irrigation_m3",
        "conveyance_efficiency",
        "conveyance_loss_m3",
        "source_withdrawal_required_m3",
    )
    @classmethod
    def check_finite_floats(cls, value: Optional[float], info) -> Optional[float]:
        return _ensure_finite(value, info.field_name)


class WaterDeficit(BaseModel):
    """Demand vs. verified supply deficit metrics (zero division safe)."""

    status: WaterAvailabilityStatus = Field(..., description="Reconciliation sufficiency status")
    required_supply_m3: Optional[float] = Field(default=None, ge=0.0, description="Required source withdrawal (m³)")
    available_supply_m3: Optional[float] = Field(default=None, ge=0.0, description="Verified extractable supply (m³)")
    delivered_supply_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Supply actually usable against demand = min(required, available) in m³",
    )
    water_deficit_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Unmet withdrawal gap = max(0, required - available) in m³",
    )
    unmet_demand_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Unmet demand percentage = deficit / required * 100 (0.0 when required == 0)",
    )
    supply_coverage_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Percentage of required supply satisfied by verified supply",
    )
    remaining_supply_after_demand_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Remaining verified supply after satisfying demand = max(0, available - required) in m³",
    )
    status_reason: str = Field(..., min_length=1, description="Explicit rationale for reconciliation status")

    model_config = ConfigDict(extra="forbid")


class DailyWaterSupplyPoint(BaseModel):
    """Single day in the water supply allocation timeline."""

    date: dt_date = Field(..., description="Calendar date")
    net_demand_mm: Optional[float] = Field(default=None, ge=0.0, description="Field net demand on date (mm)")
    field_gross_demand_mm: Optional[float] = Field(default=None, ge=0.0, description="Field gross demand on date (mm)")
    required_withdrawal_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Required withdrawal at water source on date (m³)",
    )
    available_supply_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Supply eligible for withdrawal on date respecting flow/allocation/remaining volume (m³)",
    )
    allocated_supply_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Modelled supply allocated on date without double-counting finite storage (m³)",
    )
    shortage_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily shortfall = max(0, required - allocated) in m³",
    )
    remaining_stored_volume_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Remaining cumulative stored source volume after day's allocation (m³)",
    )
    status: WaterAvailabilityStatus = Field(..., description="Daily supply satisfaction status")
    status_reason: Optional[str] = Field(default=None, description="Explanation when day has shortage or unavailable inputs")
    quality_flags: List[str] = Field(default_factory=list, description="Constraint and data-quality flags")

    model_config = ConfigDict(extra="forbid")


class WaterSupplyScenario(BaseModel):
    """Named supply/allocation/conveyance sensitivity scenario."""

    scenario_id: str = Field(..., min_length=1, description="Unique scenario key")
    scenario_name: str = Field(..., min_length=1, description="Human-readable scenario title")
    scenario_description: str = Field(..., min_length=1, description="Detailed scenario description")
    assumptions: List[str] = Field(default_factory=list, description="Explicit assumptions underlying this scenario")
    is_hypothetical: bool = Field(
        default=False,
        description="True when parameters are hypothetical sensitivity assumptions rather than confirmed measurements",
    )
    total_demand_withdrawal_m3: Optional[float] = Field(default=None, ge=0.0, description="Required source withdrawal (m³)")
    available_supply_m3: Optional[float] = Field(default=None, ge=0.0, description="Scenario available supply (m³)")
    allocated_supply_m3: Optional[float] = Field(default=None, ge=0.0, description="Supply matched to demand (m³)")
    unmet_demand_m3: Optional[float] = Field(default=None, ge=0.0, description="Scenario water deficit (m³)")
    supply_coverage_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0, description="Coverage %")
    remaining_water_m3: Optional[float] = Field(default=None, ge=0.0, description="Unconsumed available supply (m³)")
    status: WaterAvailabilityStatus = Field(..., description="Scenario availability status")
    limitations: List[str] = Field(default_factory=list, description="Scenario limitations")

    model_config = ConfigDict(extra="forbid")


class WaterSupplyAssessment(BaseModel):
    """Complete water availability, reconciliation, schedule, and scenario assessment response."""

    location: LocationReference = Field(..., description="Geographic target location")
    crop_id: str = Field(..., min_length=1, description="Crop identifier")
    crop_name: Optional[str] = Field(default=None, description="Crop display name")
    planting_date: Optional[dt_date] = Field(default=None, description="Crop planting date")
    start_date: dt_date = Field(..., description="Assessment start date")
    end_date: dt_date = Field(..., description="Assessment end date")
    data_source_mode: WaterBalanceDataSource = Field(..., description="Weather stream mode: historical or forecast")

    demand: WaterDemand = Field(..., description="Step 12 field irrigation demand bridged to source withdrawal")
    sources: List[WaterSource] = Field(default_factory=list, description="Registered water sources evaluated")
    supply_records: List[WaterSupplyRecord] = Field(default_factory=list, description="Evaluated supply records")
    allocation_limits: List[WaterAllocationLimit] = Field(default_factory=list, description="Applied allocation constraints")
    delivery_constraint: Optional[WaterDeliveryConstraint] = Field(default=None, description="Conveyance/delivery constraints")

    verified_available_supply_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Total verified, non-expired, constraint-capped supply over the period (m³); None if unavailable",
    )
    deficit: WaterDeficit = Field(..., description="Demand-to-supply reconciliation result")
    daily_schedule: List[DailyWaterSupplyPoint] = Field(default_factory=list, description="Daily supply timeline")
    shortage_dates: List[dt_date] = Field(default_factory=list, description="Dates experiencing a supply shortfall")
    first_shortage_date: Optional[dt_date] = Field(
        default=None,
        description="First date where supply constraints prevented satisfying daily demand",
    )
    scenarios: List[WaterSupplyScenario] = Field(default_factory=list, description="Transparent supply sensitivity scenarios")

    completeness_pct: float = Field(..., ge=0.0, le=100.0, description="Timeline completeness percentage")
    completeness_flag: str = Field(..., min_length=1, description="Summary completeness flag")
    decision_support_notice: str = Field(
        default=(
            "Modelled water-supply decision support only; AgriShield AI does not control physical "
            "pumps, canal gates, or irrigation infrastructure, and never assumes unverified source availability."
        ),
        description="Operational boundary and decision-support disclaimer",
    )
    soil_source: Optional[DataSourceMetadata] = Field(default=None, description="Underlying soil provenance")
    weather_source: DataSourceMetadata = Field(..., description="Underlying weather provenance")
    kc_source: Optional[DataSourceMetadata] = Field(default=None, description="Underlying crop-coefficient provenance")
    warnings: List[str] = Field(default_factory=list, description="Data gaps, expiry warnings, and uncertainty notes")
    scientific_assumptions: List[str] = Field(default_factory=list, description="Explicit scientific assumptions")
    calculated_at: datetime = Field(..., description="Actual UTC calculation timestamp")

    model_config = ConfigDict(extra="forbid")
