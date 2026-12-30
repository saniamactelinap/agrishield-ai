"""FastAPI query schema definitions for water availability and supply assessment endpoints."""

from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

from pydantic import Field, TypeAdapter, field_validator, model_validator

from app.api.schemas.irrigation import IrrigationRecommendationQuery
from app.api.schemas.validators import (
    reject_bool_input,
    require_finite_float,
    strip_non_blank_str,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.water_supply import (
    SupplyDataBasis,
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeliveryConstraint,
    WaterSource,
    WaterSourceType,
    WaterSupplyRecord,
)

_SOURCES_ADAPTER = TypeAdapter(List[WaterSource])
_RECORDS_ADAPTER = TypeAdapter(List[WaterSupplyRecord])
_LIMITS_ADAPTER = TypeAdapter(List[WaterAllocationLimit])


def _map_basis_to_source_type(basis: SupplyDataBasis) -> DataSourceType:
    mapping = {
        SupplyDataBasis.OBSERVED: DataSourceType.OBSERVED,
        SupplyDataBasis.USER_PROVIDED: DataSourceType.ESTIMATED,
        SupplyDataBasis.ESTIMATED: DataSourceType.ESTIMATED,
        SupplyDataBasis.FORECAST: DataSourceType.FORECAST,
        SupplyDataBasis.MODELLED: DataSourceType.MODELLED,
    }
    return mapping[basis]


class WaterSupplyAssessmentQuery(IrrigationRecommendationQuery):
    """Validated query parameters for ``GET /api/water-supply-assessment``."""

    irrigated_area_ha: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Irrigated command area in hectares used to convert mm demand into m³",
    )
    conveyance_efficiency: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Source-to-field conveyance efficiency e_c in (0, 1] (distinct from field application efficiency)",
    )
    max_delivery_rate_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Maximum field-edge infrastructure delivery capacity in m³/day",
    )

    # Practical single-source scalar query parameters
    source_id: Optional[str] = Field(default=None, min_length=1, description="Water source identifier")
    source_name: Optional[str] = Field(default=None, min_length=1, description="Water source display name")
    source_type: Optional[WaterSourceType] = Field(default=None, description="Water source category")
    available_volume_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified stored volume available in m³",
    )
    daily_flow_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Verified daily water flow rate in m³/day",
    )
    total_capacity_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Design storage capacity in m³",
    )
    operating_limit_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily operating/pumping limit in m³/day",
    )
    supply_observed_at: Optional[datetime] = Field(
        default=None,
        description="Timezone-aware UTC timestamp of supply observation/declaration",
    )
    supply_valid_until: Optional[datetime] = Field(
        default=None,
        description="Optional timezone-aware expiration timestamp for supply record",
    )
    supply_data_basis: SupplyDataBasis = Field(
        default=SupplyDataBasis.USER_PROVIDED,
        description="Classification of scalar supply parameters (OBSERVED, USER_PROVIDED, ESTIMATED, etc.)",
    )
    max_total_allocation_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional period allocation cap in m³",
    )
    max_daily_allocation_m3_day: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional daily allocation cap in m³/day",
    )

    # Optional validated nested JSON arrays for multi-source assessments
    sources_json: Optional[str] = Field(
        default=None,
        description="Optional JSON array of WaterSource objects",
    )
    supply_records_json: Optional[str] = Field(
        default=None,
        description="Optional JSON array of WaterSupplyRecord objects",
    )
    allocation_limits_json: Optional[str] = Field(
        default=None,
        description="Optional JSON array of WaterAllocationLimit objects",
    )

    # Transparent sensitivity scenario knobs
    reduced_supply_factor: Optional[float] = Field(
        default=None,
        gt=0.0,
        lt=1.0,
        description="Optional hypothetical supply reduction multiplier in (0, 1)",
    )
    hypothetical_allocation_cap_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional hypothetical period allocation ceiling in m³",
    )
    additional_supply_m3: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional hypothetical supplemental supply volume in m³",
    )

    @field_validator("source_type", mode="before")
    @classmethod
    def normalize_source_type(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("supply_data_basis", mode="before")
    @classmethod
    def normalize_supply_basis(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator(
        "irrigated_area_ha",
        "conveyance_efficiency",
        "max_delivery_rate_m3_day",
        "available_volume_m3",
        "daily_flow_m3_day",
        "total_capacity_m3",
        "operating_limit_m3_day",
        "max_total_allocation_m3",
        "max_daily_allocation_m3_day",
        "reduced_supply_factor",
        "hypothetical_allocation_cap_m3",
        "additional_supply_m3",
        mode="before",
    )
    @classmethod
    def reject_boolean_supply_numbers(cls, value: Any, info) -> Any:
        return reject_bool_input(value, info.field_name)

    @field_validator(
        "irrigated_area_ha",
        "conveyance_efficiency",
        "max_delivery_rate_m3_day",
        "available_volume_m3",
        "daily_flow_m3_day",
        "total_capacity_m3",
        "operating_limit_m3_day",
        "max_total_allocation_m3",
        "max_daily_allocation_m3_day",
        "reduced_supply_factor",
        "hypothetical_allocation_cap_m3",
        "additional_supply_m3",
    )
    @classmethod
    def reject_non_finite_supply_numbers(cls, value: Optional[float], info) -> Optional[float]:
        return require_finite_float(value, info.field_name)

    @field_validator("source_id", "source_name")
    @classmethod
    def validate_source_labels(cls, value: Optional[str], info) -> Optional[str]:
        return strip_non_blank_str(value, info.field_name)

    @field_validator("supply_observed_at", "supply_valid_until")
    @classmethod
    def ensure_tz_aware_supply_dates(cls, value: Optional[datetime], info) -> Optional[datetime]:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError(f"{info.field_name} must be timezone-aware")
        return value

    @model_validator(mode="after")
    def validate_supply_query(self) -> "WaterSupplyAssessmentQuery":
        has_scalar_source = any(
            x is not None
            for x in (
                self.source_id,
                self.source_type,
                self.available_volume_m3,
                self.daily_flow_m3_day,
            )
        )
        if has_scalar_source and self.sources_json is not None:
            raise ValueError("Provide either scalar source query fields or sources_json, not both.")
        if (
            self.total_capacity_m3 is not None
            and self.available_volume_m3 is not None
            and self.available_volume_m3 > self.total_capacity_m3 + 1e-9
        ):
            raise ValueError("available_volume_m3 cannot exceed total_capacity_m3")
        if (
            self.supply_observed_at is not None
            and self.supply_valid_until is not None
            and self.supply_valid_until < self.supply_observed_at
        ):
            raise ValueError("supply_valid_until cannot precede supply_observed_at")

        # Eagerly validate nested JSON payloads if passed
        if self.sources_json is not None:
            _SOURCES_ADAPTER.validate_json(self.sources_json)
        if self.supply_records_json is not None:
            _RECORDS_ADAPTER.validate_json(self.supply_records_json)
        if self.allocation_limits_json is not None:
            _LIMITS_ADAPTER.validate_json(self.allocation_limits_json)
        return self

    def build_supply_inputs(
        self,
    ) -> Tuple[
        List[WaterSource],
        List[WaterSupplyRecord],
        List[WaterAllocationLimit],
        Optional[WaterDeliveryConstraint],
    ]:
        """Materialize validated WaterSource, WaterSupplyRecord, WaterAllocationLimit, and constraint models."""
        now_utc = datetime.now(timezone.utc)
        sources: List[WaterSource] = []
        records: List[WaterSupplyRecord] = []
        limits: List[WaterAllocationLimit] = []

        if self.sources_json is not None:
            sources = _SOURCES_ADAPTER.validate_json(self.sources_json)
        elif any(
            x is not None
            for x in (
                self.source_id,
                self.source_type,
                self.available_volume_m3,
                self.daily_flow_m3_day,
            )
        ):
            src_id = self.source_id or "SRC-QUERY-1"
            src_type = self.source_type or WaterSourceType.OTHER
            src_name = self.source_name or f"{src_type.value} ({src_id})"
            obs_ts = self.supply_observed_at or now_utc
            prov = DataSourceMetadata(
                source_name=f"API supply input ({self.supply_data_basis.value})",
                source_type=_map_basis_to_source_type(self.supply_data_basis),
                retrieved_at=obs_ts,
                source_record_id=src_id,
            )
            has_qty = self.available_volume_m3 is not None or self.daily_flow_m3_day is not None
            avail_status = (
                WaterAvailabilityStatus.AVAILABLE
                if has_qty
                else WaterAvailabilityStatus.UNAVAILABLE
            )
            sources.append(
                WaterSource(
                    source_id=src_id,
                    name=src_name,
                    source_type=src_type,
                    availability_status=avail_status,
                    total_capacity_m3=self.total_capacity_m3,
                    current_available_volume_m3=self.available_volume_m3,
                    daily_flow_rate_m3_day=self.daily_flow_m3_day,
                    data_basis=self.supply_data_basis,
                    provenance=prov,
                )
            )
            if has_qty:
                records.append(
                    WaterSupplyRecord(
                        record_id=f"REC-{src_id}",
                        source_id=src_id,
                        source_type=src_type,
                        availability_status=WaterAvailabilityStatus.AVAILABLE,
                        available_volume_m3=self.available_volume_m3,
                        daily_flow_m3_day=self.daily_flow_m3_day,
                        operating_limit_m3_day=self.operating_limit_m3_day,
                        observed_at=obs_ts,
                        valid_until=self.supply_valid_until,
                        data_basis=self.supply_data_basis,
                        provenance=prov,
                    )
                )

        if self.supply_records_json is not None:
            records = _RECORDS_ADAPTER.validate_json(self.supply_records_json)

        if self.allocation_limits_json is not None:
            limits = _LIMITS_ADAPTER.validate_json(self.allocation_limits_json)
        elif self.max_total_allocation_m3 is not None or self.max_daily_allocation_m3_day is not None:
            limits.append(
                WaterAllocationLimit(
                    limit_id="ALLOC-QUERY-1",
                    source_id=None,
                    max_total_volume_m3=self.max_total_allocation_m3,
                    max_daily_volume_m3_day=self.max_daily_allocation_m3_day,
                )
            )

        constraint: Optional[WaterDeliveryConstraint] = None
        if self.conveyance_efficiency is not None or self.max_delivery_rate_m3_day is not None:
            constraint = WaterDeliveryConstraint(
                conveyance_efficiency=self.conveyance_efficiency,
                max_delivery_rate_m3_day=self.max_delivery_rate_m3_day,
                efficiency_source_reference=(
                    "User-supplied conveyance efficiency"
                    if self.conveyance_efficiency is not None
                    else None
                ),
            )

        return sources, records, limits, constraint
