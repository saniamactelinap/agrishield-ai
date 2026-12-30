"""Water source registry validating explicitly supplied agricultural water sources."""

from typing import Dict, List, Optional

from app.schemas.water_supply import (
    WaterAvailabilityStatus,
    WaterSource,
    WaterSourceType,
    WaterSupplyRecord,
)


class WaterSourceRegistryError(ValueError):
    """Raised when water source registration or validation fails."""


class WaterSourceRegistry:
    """In-memory registry for explicitly provided water sources (zero fake defaults)."""

    def __init__(self, sources: Optional[List[WaterSource]] = None) -> None:
        self._sources: Dict[str, WaterSource] = {}
        for source in sources or []:
            self.register(source)

    @staticmethod
    def _normalize_id(source_id: str) -> str:
        cleaned = source_id.strip()
        if not cleaned:
            raise WaterSourceRegistryError("Water source identifier must not be blank.")
        return cleaned

    def register(self, source: WaterSource) -> WaterSource:
        """Register and validate a WaterSource without inventing missing availability."""
        key = self._normalize_id(source.source_id)
        if key in self._sources:
            raise WaterSourceRegistryError(f"Duplicate water source identifier: '{key}'.")

        if source.is_theoretical_only and source.availability_status in (
            WaterAvailabilityStatus.AVAILABLE,
            WaterAvailabilityStatus.SUFFICIENT,
        ):
            raise WaterSourceRegistryError(
                f"Source '{key}' is marked is_theoretical_only=True and cannot be declared "
                f"{source.availability_status.value}; theoretical potential is not verified extractable supply."
            )

        if (
            source.availability_status == WaterAvailabilityStatus.AVAILABLE
            and source.current_available_volume_m3 is None
            and source.daily_flow_rate_m3_day is None
        ):
            raise WaterSourceRegistryError(
                f"Source '{key}' cannot have status AVAILABLE without either "
                "current_available_volume_m3 or daily_flow_rate_m3_day."
            )

        self._sources[key] = source
        return source

    def validate_supply_record(self, record: WaterSupplyRecord) -> WaterSupplyRecord:
        """Verify that a WaterSupplyRecord matches a registered WaterSource without contradictions."""
        key = self._normalize_id(record.source_id)
        source = self._sources.get(key)
        if source is None:
            raise WaterSourceRegistryError(
                f"Supply record '{record.record_id}' references unregistered water source '{key}'."
            )
        if record.source_type != source.source_type:
            raise WaterSourceRegistryError(
                f"Supply record '{record.record_id}' source_type ({record.source_type.value}) "
                f"contradicts registered source '{key}' type ({source.source_type.value})."
            )
        if (
            source.total_capacity_m3 is not None
            and record.available_volume_m3 is not None
            and record.available_volume_m3 > source.total_capacity_m3 + 1e-9
        ):
            raise WaterSourceRegistryError(
                f"Supply record '{record.record_id}' available_volume_m3 ({record.available_volume_m3} m³) "
                f"exceeds registered source '{key}' total_capacity_m3 ({source.total_capacity_m3} m³)."
            )
        if source.is_theoretical_only and record.availability_status == WaterAvailabilityStatus.AVAILABLE:
            raise WaterSourceRegistryError(
                f"Supply record '{record.record_id}' cannot mark theoretical-only source '{key}' as AVAILABLE."
            )
        return record

    def get(self, source_id: str) -> Optional[WaterSource]:
        """Lookup a registered WaterSource by ID."""
        if not source_id or not source_id.strip():
            return None
        return self._sources.get(source_id.strip())

    def require(self, source_id: str) -> WaterSource:
        """Return a registered WaterSource or raise WaterSourceRegistryError."""
        source = self.get(source_id)
        if source is None:
            raise WaterSourceRegistryError(f"Water source '{source_id}' is not registered.")
        return source

    def list_sources(
        self,
        *,
        source_type: Optional[WaterSourceType] = None,
    ) -> List[WaterSource]:
        """Return registered water sources sorted by source_id."""
        items = [self._sources[k] for k in sorted(self._sources.keys())]
        if source_type is not None:
            items = [s for s in items if s.source_type == source_type]
        return items
