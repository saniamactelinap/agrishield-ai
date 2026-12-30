"""Reusable data-quality, availability, and freshness metadata schemas for AgriShield AI."""

from datetime import datetime
from enum import Enum
import math
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import DataSourceType


class DataAvailabilityStatus(str, Enum):
    """Availability status distinguishing complete, partial, expired, and missing inputs."""

    AVAILABLE = "AVAILABLE"
    PARTIAL = "PARTIAL"
    EXPIRED = "EXPIRED"
    UNAVAILABLE = "UNAVAILABLE"


class DataFreshnessStatus(str, Enum):
    """Temporal freshness classification relative to evaluation time or validity expiration."""

    FRESH = "FRESH"
    AGING = "AGING"
    STALE = "STALE"
    EXPIRED = "EXPIRED"
    STATIC_REFERENCE = "STATIC_REFERENCE"
    UNKNOWN = "UNKNOWN"


class DataQualityMetadata(BaseModel):
    """Structured quality, provenance, freshness, and limitation indicator block.

    Preserves explicit boundaries between physical observations, atmospheric
    reanalysis, forecasts, modelled soil properties, derived calculations,
    user-provided inputs, and unavailable data.
    """

    availability: DataAvailabilityStatus = Field(
        ...,
        description="Whether required data is complete, partial, expired, or unavailable",
    )
    freshness: DataFreshnessStatus = Field(
        ...,
        description="Temporal currency of the dataset relative to evaluation time",
    )
    source_classification: DataSourceType = Field(
        ...,
        description="Explicit provenance classification (OBSERVED, FORECAST, REANALYSIS, MODELLED, DERIVED, USER_PROVIDED, UNAVAILABLE)",
    )
    source_name: str = Field(
        ...,
        min_length=1,
        description="Name of the upstream provider, dataset, sensor, or user source",
    )
    retrieved_at: Optional[datetime] = Field(
        default=None,
        description="Timezone-aware UTC timestamp when data was retrieved or observed",
    )
    valid_until: Optional[datetime] = Field(
        default=None,
        description="Optional timezone-aware expiration timestamp for validity-bounded records",
    )
    age_seconds: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Non-negative age in seconds relative to evaluation timestamp",
    )
    is_verified: bool = Field(
        default=False,
        description="True only for verified, non-expired observational/documented inputs; never True for unverified, modelled, forecast, or unavailable data",
    )
    completeness_ratio: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Fraction of expected data fields/points present in [0.0, 1.0]",
    )
    missing_indicators: List[str] = Field(
        default_factory=list,
        description="Explicit names of missing or unavailable required inputs/variables",
    )
    quality_warnings: List[str] = Field(
        default_factory=list,
        description="Non-fatal data-quality warnings (e.g., partial gaps, stale timestamps)",
    )
    limitations: List[str] = Field(
        default_factory=list,
        description="Scientific, spatial, or temporal limitations of this dataset",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("retrieved_at", "valid_until")
    @classmethod
    def require_tz_aware_timestamps(cls, value: Optional[datetime], info) -> Optional[datetime]:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError(f"{info.field_name} must be timezone-aware")
        return value

    @field_validator("age_seconds", "completeness_ratio")
    @classmethod
    def require_finite_numbers(cls, value: Optional[float], info) -> Optional[float]:
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{info.field_name} must be a finite numeric value")
        return value

    @model_validator(mode="after")
    def validate_scientific_integrity_invariants(self) -> "DataQualityMetadata":
        if not self.source_name.strip():
            raise ValueError("source_name must not be blank")

        if self.availability == DataAvailabilityStatus.UNAVAILABLE and self.is_verified:
            raise ValueError("UNAVAILABLE data cannot be marked is_verified=True")

        if self.freshness == DataFreshnessStatus.EXPIRED and self.is_verified:
            raise ValueError("EXPIRED data cannot be marked is_verified=True")

        non_verifiable_classifications = {
            DataSourceType.FORECAST,
            DataSourceType.MODELLED,
            DataSourceType.ESTIMATED,
            DataSourceType.USER_PROVIDED,
            DataSourceType.UNAVAILABLE,
        }
        if self.is_verified and self.source_classification in non_verifiable_classifications:
            raise ValueError(
                f"Data classified as {self.source_classification.value} cannot be marked is_verified=True."
            )

        if self.availability == DataAvailabilityStatus.EXPIRED and self.freshness != DataFreshnessStatus.EXPIRED:
            raise ValueError("EXPIRED availability requires freshness to be EXPIRED")

        return self
