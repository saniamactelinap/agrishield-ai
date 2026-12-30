"""FastAPI query schema definitions for root-zone soil water balance endpoints."""

from typing import Any, Optional

from pydantic import Field, field_validator, model_validator

from app.api.schemas.crop_water import CropWaterQuery
from app.api.schemas.validators import (
    reject_bool_input,
    require_finite_float,
    strip_non_blank_str,
)
from app.schemas.soil_water import InitialScenarioPreset
from app.services.soil_water.root_zone import MAX_VALID_ROOTING_DEPTH_M


class SoilWaterBalanceQuery(CropWaterQuery):
    """Validated query parameters for ``GET /api/soil-water-balance``."""

    initial_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Explicit user-supplied initial root-zone depletion Dr,0 in mm (0 = field capacity)",
    )
    measured_vwc_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Measured volumetric soil moisture content (m³/m³) converted relative to field capacity",
    )
    measured_source_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional sensor or laboratory provenance name accompanying measured_vwc_m3_m3",
    )
    initial_scenario: Optional[InitialScenarioPreset] = Field(
        default=None,
        description="Explicit non-observational scenario assumption preset (e.g., field_capacity, half_taw, at_raw_threshold)",
    )
    override_rooting_depth_m: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=MAX_VALID_ROOTING_DEPTH_M,
        description="Optional validated user override for effective rooting depth Zr in meters",
    )
    override_field_capacity_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Optional user-supplied volumetric field capacity override in m³/m³ (requires override_wilting_point_m3_m3)",
    )
    override_wilting_point_m3_m3: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Optional user-supplied volumetric wilting point override in m³/m³ (requires override_field_capacity_m3_m3)",
    )

    @field_validator(
        "initial_depletion_mm",
        "measured_vwc_m3_m3",
        "override_rooting_depth_m",
        "override_field_capacity_m3_m3",
        "override_wilting_point_m3_m3",
        mode="before",
    )
    @classmethod
    def reject_booleans(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator(
        "initial_depletion_mm",
        "measured_vwc_m3_m3",
        "override_rooting_depth_m",
        "override_field_capacity_m3_m3",
        "override_wilting_point_m3_m3",
    )
    @classmethod
    def reject_non_finite(cls, value: Optional[float], info) -> Optional[float]:
        return require_finite_float(value, info.field_name)

    @field_validator("measured_source_name")
    @classmethod
    def validate_measured_source_name(cls, value: Optional[str], info) -> Optional[str]:
        return strip_non_blank_str(value, info.field_name)

    @model_validator(mode="after")
    def validate_initial_and_overrides(self) -> "SoilWaterBalanceQuery":
        provided_initial = sum(
            x is not None
            for x in (self.initial_depletion_mm, self.measured_vwc_m3_m3, self.initial_scenario)
        )
        if provided_initial == 0:
            raise ValueError(
                "An explicit initial soil-water condition is required "
                "(provide initial_depletion_mm, measured_vwc_m3_m3, or initial_scenario); "
                "field capacity is never silently assumed."
            )
        if provided_initial > 1:
            raise ValueError(
                "Provide only one initial condition: initial_depletion_mm, "
                "measured_vwc_m3_m3, or initial_scenario."
            )
        if self.measured_source_name is not None and self.measured_vwc_m3_m3 is None:
            raise ValueError("measured_source_name requires measured_vwc_m3_m3 to be provided")

        has_fc = self.override_field_capacity_m3_m3 is not None
        has_wp = self.override_wilting_point_m3_m3 is not None
        if has_fc != has_wp:
            raise ValueError(
                "override_field_capacity_m3_m3 and override_wilting_point_m3_m3 must be supplied together"
            )
        if (
            self.override_field_capacity_m3_m3 is not None
            and self.override_wilting_point_m3_m3 is not None
            and self.override_field_capacity_m3_m3 <= self.override_wilting_point_m3_m3
        ):
            raise ValueError(
                "override_field_capacity_m3_m3 must be strictly greater than override_wilting_point_m3_m3"
            )
        return self
