"""FastAPI query schema definitions for irrigation recommendation endpoints."""

from typing import Any, Optional

from pydantic import Field, field_validator, model_validator

from app.api.schemas.soil_water import SoilWaterBalanceQuery
from app.api.schemas.validators import reject_bool_input, require_finite_float
from app.schemas.irrigation import IrrigationMethod


class IrrigationRecommendationQuery(SoilWaterBalanceQuery):
    """Validated query parameters for ``GET /api/irrigation-recommendation``."""

    irrigation_method: Optional[IrrigationMethod] = Field(
        default=None,
        description="Irrigation application method: SURFACE, SPRINKLER, or DRIP",
    )
    application_efficiency: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Explicit field application efficiency fraction in (0, 1]; gross requirement is unavailable if omitted",
    )
    use_documented_method_efficiency: bool = Field(
        default=False,
        description="When True and irrigation_method is supplied without explicit efficiency, apply FAO Training Manual No. 4 indicative value as a documented reference",
    )
    target_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Explicit target root-zone depletion after replenishment (mm); defaults to daily RAW threshold",
    )
    conservative_target_depletion_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional conservative target depletion (mm) evaluated in Scenario B comparison",
    )
    safety_margin_mm: float = Field(
        default=0.0,
        ge=0.0,
        description="Optional conservative margin subtracted from RAW trigger threshold (mm)",
    )
    include_forecast_comparison: bool = Field(
        default=True,
        description="Include zero-rainfall contingency scenario alongside weather-informed schedule",
    )

    @field_validator("irrigation_method", mode="before")
    @classmethod
    def normalize_irrigation_method(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator(
        "application_efficiency",
        "target_depletion_mm",
        "conservative_target_depletion_mm",
        "safety_margin_mm",
        mode="before",
    )
    @classmethod
    def reject_boolean_values(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator(
        "application_efficiency",
        "target_depletion_mm",
        "conservative_target_depletion_mm",
        "safety_margin_mm",
    )
    @classmethod
    def reject_non_finite_values(cls, value: Optional[float], info) -> Optional[float]:
        return require_finite_float(value, info.field_name)

    @model_validator(mode="after")
    def validate_irrigation_query(self) -> "IrrigationRecommendationQuery":
        if self.use_documented_method_efficiency and self.irrigation_method is None:
            raise ValueError(
                "use_documented_method_efficiency requires irrigation_method to be specified"
            )
        return self
