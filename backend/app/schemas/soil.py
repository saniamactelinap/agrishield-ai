from datetime import datetime
from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference


class SoilTextureClass(str, Enum):
    """USDA and Indian Agricultural Research Institute soil texture classes."""

    CLAY = "CLAY"
    SILTY_CLAY = "SILTY_CLAY"
    SANDY_CLAY = "SANDY_CLAY"
    CLAY_LOAM = "CLAY_LOAM"
    SILTY_CLAY_LOAM = "SILTY_CLAY_LOAM"
    SANDY_CLAY_LOAM = "SANDY_CLAY_LOAM"
    LOAM = "LOAM"
    SILT_LOAM = "SILT_LOAM"
    SANDY_LOAM = "SANDY_LOAM"
    LOAMY_SAND = "LOAMY_SAND"
    SAND = "SAND"
    BLACK_COTTON = "BLACK_COTTON"  # Vertisol commonly found in Deccan & southern plateau
    RED_SOIL = "RED_SOIL"  # Alfisol widely prevalent in Tamil Nadu
    ALLUVIAL = "ALLUVIAL"  # River delta sediments (Cauvery delta)


class MoistureMeasurementType(str, Enum):
    """Measurement methodology distinguishing volumetric from gravimetric moisture."""

    VOLUMETRIC_PERCENT = "VOLUMETRIC_PERCENT"  # VWC (cm³ water / cm³ soil × 100%)
    GRAVIMETRIC_PERCENT = "GRAVIMETRIC_PERCENT"  # GWC (g water / g dry soil × 100%)


class SoilProfile(BaseModel):
    """Physicochemical soil characteristics and baseline moisture retention thresholds."""

    profile_id: str = Field(..., description="Unique soil profile identifier")
    location: LocationReference = Field(..., description="Geographic administrative location of the surveyed profile")
    texture_class: SoilTextureClass = Field(..., description="Predominant soil texture classification")
    ph: float = Field(
        ...,
        ge=0.0,
        le=14.0,
        description="Soil reaction / acidity-alkalinity index (pH 0 - 14)",
    )
    electrical_conductivity_ds_m: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Salinity index in deciSiemens per meter (dS/m) at 25°C",
    )
    organic_carbon_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Soil organic carbon percentage (SOC %)",
    )
    available_n_kg_ha: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Available mineralizable Nitrogen in kilograms per hectare (kg/ha)",
    )
    available_p_kg_ha: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Available Phosphorus in kilograms per hectare (kg/ha)",
    )
    available_k_kg_ha: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Available Potassium in kilograms per hectare (kg/ha)",
    )
    field_capacity_pct: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Volumetric water content at field capacity (-33 kPa matric potential) in %",
    )
    wilting_point_pct: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Volumetric water content at permanent wilting point (-1500 kPa matric potential) in %",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Laboratory soil test report or national soil health card metadata",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_hydraulic_limits(self) -> "SoilProfile":
        if self.wilting_point_pct >= self.field_capacity_pct:
            raise ValueError(
                f"wilting_point_pct ({self.wilting_point_pct}%) must be strictly lower than field_capacity_pct ({self.field_capacity_pct}%)"
            )
        return self


class SoilMoistureReading(BaseModel):
    """Discrete soil moisture reading from in-situ TDR/capacitance sensors or satellite estimates.
    
    The measurement_type field explicitly identifies whether moisture is reported
    as Volumetric Water Content (VWC) or Gravimetric Water Content (GWC).
    """

    reading_id: str = Field(..., description="Unique reading identifier")
    timestamp: datetime = Field(..., description="Measurement timestamp (UTC/ISO-8601)")
    location: LocationReference = Field(..., description="Measurement location")
    depth_cm: float = Field(
        ...,
        gt=0.0,
        description="Sensor or retrieval depth below soil surface in centimeters (e.g., 10.0, 30.0, 60.0 cm)",
    )
    measurement_type: MoistureMeasurementType = Field(
        ...,
        description="Explicit measurement basis: VOLUMETRIC_PERCENT or GRAVIMETRIC_PERCENT",
    )
    moisture_pct: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Soil moisture percentage (0.0% to 100.0%) corresponding to measurement_type",
    )
    plant_available_water_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Relative fraction of total available water remaining between wilting point and field capacity",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Provenance identifying sensor hardware (OBSERVED) or satellite retrieval like SMAP/Sentinel-1 (ESTIMATED)",
    )

    model_config = ConfigDict(extra="forbid")


class SoilDepthInterval(BaseModel):
    """Standard soil horizon depth interval (e.g., GlobalSoilMap 0-5cm)."""

    label: str = Field(
        ...,
        min_length=1,
        description="Depth interval label such as '0-5cm', '5-15cm', '15-30cm'",
    )
    top_depth_cm: float = Field(
        ...,
        ge=0.0,
        description="Upper depth boundary below surface in centimeters",
    )
    bottom_depth_cm: float = Field(
        ...,
        gt=0.0,
        description="Lower depth boundary below surface in centimeters",
    )
    unit_depth: str = Field(
        default="cm",
        min_length=1,
        description="Depth measurement unit",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_depth_bounds(self) -> "SoilDepthInterval":
        if self.bottom_depth_cm <= self.top_depth_cm:
            raise ValueError(
                f"bottom_depth_cm ({self.bottom_depth_cm}) must exceed top_depth_cm ({self.top_depth_cm})."
            )
        return self


class SoilStatisticSet(BaseModel):
    """Quantile and mean distribution statistics for a modelled soil property layer."""

    mean: Optional[float] = Field(default=None, description="Mean predicted value")
    q0_05: Optional[float] = Field(
        default=None,
        description="5th percentile prediction (lower bound of 90% prediction interval)",
    )
    q0_5: Optional[float] = Field(
        default=None,
        description="50th percentile (median) prediction",
    )
    q0_95: Optional[float] = Field(
        default=None,
        description="95th percentile prediction (upper bound of 90% prediction interval)",
    )
    uncertainty: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Prediction uncertainty metric ((Q0.95 - Q0.05) / Q0.50 ratio for conventional values, or raw provider value)",
    )

    model_config = ConfigDict(extra="forbid")


class SoilPropertyDepthObservation(BaseModel):
    """Single soil property prediction at one depth interval, retaining both converted and raw mapped units."""

    depth: SoilDepthInterval = Field(..., description="Target depth horizon interval")
    values: SoilStatisticSet = Field(
        ...,
        description="Statistical predictions converted to conventional soil science units",
    )
    raw_values: SoilStatisticSet = Field(
        ...,
        description="Original unscaled statistical values returned by the upstream provider",
    )
    mapped_unit: str = Field(
        ...,
        min_length=1,
        description="Original integer/mapped storage unit from upstream provider (e.g., 'pH*10', 'cg/cm³')",
    )
    unit: str = Field(
        ...,
        min_length=1,
        description="Normalized conventional output unit (e.g., '-', '%', 'g/kg', 'kg/dm³', 'cmol(c)/kg')",
    )
    conversion_factor: float = Field(
        ...,
        gt=0.0,
        description="Divisor used to convert raw mapped values into conventional units (d_factor)",
    )
    uncertainty_unit: Optional[str] = Field(
        default=None,
        description="Optional uncertainty metric unit reported by provider",
    )

    model_config = ConfigDict(extra="forbid")


class SoilPropertyLayer(BaseModel):
    """Complete depth profile for one modelled soil property."""

    property_code: str = Field(
        ...,
        min_length=1,
        description="Canonical upstream property identifier (e.g., 'phh2o', 'soc', 'clay', 'bdod')",
    )
    property_name: str = Field(
        ...,
        min_length=1,
        description="Human-readable agricultural property name",
    )
    mapped_unit: str = Field(
        ...,
        min_length=1,
        description="Original mapped unit reported by provider",
    )
    unit: str = Field(
        ...,
        min_length=1,
        description="Conventional target unit after applying conversion_factor",
    )
    conversion_factor: float = Field(
        ...,
        gt=0.0,
        description="Provider divisor (d_factor) mapping raw integers to conventional units",
    )
    depths: List[SoilPropertyDepthObservation] = Field(
        ...,
        min_length=1,
        description="Depth-ordered property predictions",
    )

    model_config = ConfigDict(extra="forbid")


class SoilDepthProfileSummary(BaseModel):
    """Per-depth conventional mean summary across core agricultural soil properties.

    Missing or masked upstream predictions remain explicitly None and are never substituted with zero.
    """

    depth: SoilDepthInterval = Field(..., description="Depth horizon interval")
    ph_h2o: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=14.0,
        description="Mean soil pH in water (-)",
    )
    organic_carbon_g_kg: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Mean soil organic carbon concentration (g/kg)",
    )
    clay_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Mean clay fraction (<0.002 mm) in g/100g (%)",
    )
    sand_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Mean sand fraction (>0.05 mm) in g/100g (%)",
    )
    silt_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Mean silt fraction (0.002-0.05 mm) in g/100g (%)",
    )
    bulk_density_kg_dm3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Mean fine-earth bulk density in kg/dm³ (g/cm³)",
    )
    cec_cmol_kg: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Mean cation exchange capacity at pH 7 in cmol(c)/kg",
    )
    total_nitrogen_g_kg: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Mean total nitrogen content in g/kg",
    )

    model_config = ConfigDict(extra="forbid")


class ModelledSoilProfile(BaseModel):
    """Multi-depth gridded soil property predictions (e.g., ISRIC SoilGrids 2.0).

    Explicitly separated from direct field laboratory SoilProfile reports and
    real-time SoilMoistureReading measurements via DataSourceType.MODELLED provenance.
    """

    profile_id: str = Field(..., description="Unique modelled soil profile identifier")
    dataset: str = Field(
        default="SoilGrids 2.0",
        min_length=1,
        description="Gridded soil product name",
    )
    model_version: str = Field(
        default="2.0",
        min_length=1,
        description="Upstream digital soil mapping model/release version",
    )
    location: LocationReference = Field(
        ...,
        description="Requested AgriShield geographic location reference",
    )
    provider_coordinates: Optional[GeoCoordinate] = Field(
        default=None,
        description="Actual GeoJSON coordinate returned by upstream provider",
    )
    query_time_s: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Upstream provider execution duration in seconds when reported",
    )
    masked_pixel: bool = Field(
        default=False,
        description="True when all queried property values are null (e.g., urban or inland water mask)",
    )
    layers: List[SoilPropertyLayer] = Field(
        ...,
        min_length=1,
        description="Property-indexed depth layers preserving full statistics and original units",
    )
    depth_summaries: List[SoilDepthProfileSummary] = Field(
        default_factory=list,
        description="Depth-indexed conventional mean summaries across retrieved properties",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Provenance metadata identifying modelled spatial source (DataSourceType.MODELLED)",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def enforce_modelled_provenance(self) -> "ModelledSoilProfile":
        if self.source.source_type != DataSourceType.MODELLED:
            raise ValueError(
                f"ModelledSoilProfile requires DataSourceType.MODELLED provenance, got {self.source.source_type}."
            )
        return self

