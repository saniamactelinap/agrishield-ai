from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.water_supply import (
    SupplyDataBasis,
    WaterAvailabilityStatus,
    WaterSource,
    WaterSourceType,
    WaterSupplyRecord,
)
from app.services.water_supply.source_registry import (
    WaterSourceRegistry,
    WaterSourceRegistryError,
)


def _prov(name: str = "Station Log") -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name=name,
        source_type=DataSourceType.OBSERVED,
        retrieved_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )


def test_registry_register_list_and_lookup_all_source_categories():
    pond = WaterSource(
        source_id="POND-01",
        name="Farm Pond 1",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=1000.0,
        current_available_volume_m3=650.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    canal = WaterSource(
        source_id="CANAL-01",
        name="Grand Anicut Branch",
        source_type=WaterSourceType.CANAL,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        daily_flow_rate_m3_day=120.0,
        data_basis=SupplyDataBasis.USER_PROVIDED,
        provenance=_prov("WUA Roster"),
    )
    rwh = WaterSource(
        source_id="RWH-01",
        name="Rainwater Cistern",
        source_type=WaterSourceType.RAINWATER_STORAGE,
        availability_status=WaterAvailabilityStatus.UNAVAILABLE,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )

    registry = WaterSourceRegistry(sources=[pond, canal, rwh])
    assert len(registry.list_sources()) == 3
    assert [s.source_id for s in registry.list_sources(source_type=WaterSourceType.FARM_POND)] == ["POND-01"]
    assert registry.require("CANAL-01").daily_flow_rate_m3_day == pytest.approx(120.0)


def test_registry_rejects_duplicates_theoretical_and_contradictory_records():
    pond = WaterSource(
        source_id="POND-01",
        name="Farm Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=500.0,
        current_available_volume_m3=300.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    registry = WaterSourceRegistry(sources=[pond])
    with pytest.raises(WaterSourceRegistryError, match="Duplicate"):
        registry.register(pond)

    # Theoretical groundwater potential cannot be declared AVAILABLE
    theoretical_gw = WaterSource(
        source_id="GW-THEO",
        name="Regional Aquifer Potential",
        source_type=WaterSourceType.GROUNDWATER,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        current_available_volume_m3=10000.0,
        is_theoretical_only=True,
        data_basis=SupplyDataBasis.MODELLED,
        provenance=_prov(),
    )
    with pytest.raises(WaterSourceRegistryError, match="theoretical potential"):
        registry.register(theoretical_gw)

    # AVAILABLE without quantities rejected
    no_qty = WaterSource(
        source_id="RES-EMPTY",
        name="Unmeasured Reservoir",
        source_type=WaterSourceType.RESERVOIR,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    with pytest.raises(WaterSourceRegistryError, match="without either"):
        registry.register(no_qty)

    # Record mismatching source type or exceeding capacity rejected
    bad_type_rec = WaterSupplyRecord(
        record_id="REC-BAD-TYPE",
        source_id="POND-01",
        source_type=WaterSourceType.RIVER,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        available_volume_m3=200.0,
        observed_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    with pytest.raises(WaterSourceRegistryError, match="contradicts"):
        registry.validate_supply_record(bad_type_rec)

    over_cap_rec = WaterSupplyRecord(
        record_id="REC-OVER-CAP",
        source_id="POND-01",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        available_volume_m3=700.0,
        observed_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    with pytest.raises(WaterSourceRegistryError, match="exceeds"):
        registry.validate_supply_record(over_cap_rec)


def test_schema_rejects_invalid_quantities_and_naive_timestamps():
    with pytest.raises(ValidationError):
        WaterSource(
            source_id="BAD-VOL",
            name="Overflow",
            source_type=WaterSourceType.RESERVOIR,
            availability_status=WaterAvailabilityStatus.AVAILABLE,
            total_capacity_m3=100.0,
            current_available_volume_m3=150.0,
            data_basis=SupplyDataBasis.OBSERVED,
            provenance=_prov(),
        )

    with pytest.raises(ValidationError):
        WaterSupplyRecord(
            record_id="REC-NAIVE",
            source_id="POND-01",
            source_type=WaterSourceType.FARM_POND,
            availability_status=WaterAvailabilityStatus.AVAILABLE,
            available_volume_m3=100.0,
            observed_at=datetime(2026, 12, 30, 8, 0),  # naive
            data_basis=SupplyDataBasis.OBSERVED,
            provenance=_prov(),
        )
