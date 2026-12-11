"""FastAPI query schema definitions for crop coefficient and ETc endpoints."""

from datetime import date as dt_date
from typing import Optional

from pydantic import Field, field_validator, model_validator

from app.api.schemas.water_balance import WaterBalanceQuery


class CropWaterQuery(WaterBalanceQuery):
    """Validated query parameters for ``GET /api/crop-water``."""

    crop_id: str = Field(
        ...,
        min_length=1,
        description="Crop identifier in the AgriShield FAO-56 coefficient registry (e.g., 'rice', 'maize')",
    )
    planting_date: Optional[dt_date] = Field(
        default=None,
        description="Crop sowing or transplanting date (YYYY-MM-DD); when omitted, response indicates MISSING_CALENDAR",
    )
    expected_harvest_date: Optional[dt_date] = Field(
        default=None,
        description="Optional explicit harvest boundary date (YYYY-MM-DD); no Kc extrapolation beyond this date",
    )

    @field_validator("crop_id")
    @classmethod
    def normalize_crop_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("crop_id must not be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_crop_calendar_query(self) -> "CropWaterQuery":
        if self.expected_harvest_date is not None and self.planting_date is None:
            raise ValueError("expected_harvest_date requires planting_date to be provided")
        if self.planting_date is not None and self.planting_date > self.end_date:
            raise ValueError(
                f"planting_date ({self.planting_date}) cannot be later than requested calculation "
                f"end_date ({self.end_date})"
            )
        if (
            self.planting_date is not None
            and self.expected_harvest_date is not None
            and self.expected_harvest_date < self.planting_date
        ):
            raise ValueError(
                f"expected_harvest_date ({self.expected_harvest_date}) cannot be earlier than "
                f"planting_date ({self.planting_date})"
            )
        return self
