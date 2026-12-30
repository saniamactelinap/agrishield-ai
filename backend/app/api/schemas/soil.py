"""API request schemas for AgriShield AI soil intelligence endpoints."""

from typing import Any, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.schemas.validators import (
    reject_bool_input,
    require_finite_float,
    strip_non_blank_str,
)
from app.ingestion.providers.soil import (
    SoilDepthCode,
    SoilPropertyCode,
    SoilStatValue,
)


class SoilProfileQuery(BaseModel):
    """Validated query parameters for retrieving modelled soil profiles."""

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
    properties: Optional[List[SoilPropertyCode]] = Field(
        default=None,
        min_length=1,
        description="Optional subset of SoilGrids properties to query (defaults to all 8 supported agricultural properties)",
    )
    depths: Optional[List[SoilDepthCode]] = Field(
        default=None,
        min_length=1,
        description="Optional subset of SoilGrids depth intervals (defaults to 0-5cm, 5-15cm, 15-30cm)",
    )
    values: Optional[List[SoilStatValue]] = Field(
        default=None,
        min_length=1,
        description="Optional subset of SoilGrids statistical summary metrics (defaults to mean, Q0.05, Q0.5, Q0.95, uncertainty)",
    )

    # Optional administrative location metadata supported by LocationReference
    state_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional state identifier",
    )
    state_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional state display name",
    )
    district_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional district identifier",
    )
    district_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional district display name",
    )
    block_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional block or taluk identifier",
    )
    block_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional block display name",
    )
    village_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional village identifier",
    )
    village_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional village display name",
    )
    lgd_code: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional Indian Local Government Directory (LGD) code",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("latitude", "longitude", "lgd_code", mode="before")
    @classmethod
    def reject_boolean_numbers(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator("latitude", "longitude")
    @classmethod
    def validate_finite_coordinates(cls, value: float, info) -> float:
        result = require_finite_float(value, info.field_name)
        assert result is not None
        return result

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
