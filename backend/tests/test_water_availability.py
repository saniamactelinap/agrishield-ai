from datetime import date, datetime, timezone

import pytest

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
from app.services.water_supply.availability import (
    depth_mm_to_volume_m3,
    evaluate_water_availability,
    volume_m3_to_depth_mm,
)
from app.services.water_supply.source_registry import WaterSourceRegistry


def _prov() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="WUA Log",
        source_type=DataSourceType.OBSERVED,
        retrieved_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )


def test_mm_and_m3_unit_conversions():
    assert depth_mm_to_volume_m3(depth_mm=40.0, irrigated_area_ha=1.0) == pytest.approx(400.0)
    assert depth_mm_to_volume_m3(depth_mm=40.0, irrigated_area_ha=2.5) == pytest.approx(1000.0)
    assert volume_m3_to_depth_mm(volume_m3=1000.0, irrigated_area_ha=2.5) == pytest.approx(40.0)

    with pytest.raises(ValueError, match="positive"):
        depth_mm_to_volume_m3(depth_mm=10.0, irrigated_area_ha=0.0)
    with pytest.raises(ValueError, match="non-negative"):
        volume_m3_to_depth_mm(volume_m3=-5.0, irrigated_area_ha=1.0)


def test_availability_missing_and_expired_records_never_fabricate_supply():
    empty_reg = WaterSourceRegistry()
    unavail = evaluate_water_availability(
        registry=empty_reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
    )
    assert unavail.status == WaterAvailabilityStatus.UNAVAILABLE
    assert unavail.verified_available_volume_m3 is None

    pond = WaterSource(
        source_id="POND-1",
        name="Farm Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=1000.0,
        current_available_volume_m3=400.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    reg = WaterSourceRegistry(sources=[pond])
    expired_rec = WaterSupplyRecord(
        record_id="REC-OLD",
        source_id="POND-1",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        available_volume_m3=400.0,
        observed_at=datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc),
        valid_until=datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc),
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    exp_res = evaluate_water_availability(
        registry=reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
        supply_records=[expired_rec],
        evaluation_time=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    assert exp_res.status == WaterAvailabilityStatus.EXPIRED_DATA
    assert exp_res.verified_available_volume_m3 is None
    assert exp_res.expired_source_ids == ["POND-1"]


def test_stored_volume_vs_flow_rate_operating_and_allocation_limits():
    # Pond: 300 m³ stored once over 5 days; Canal: 100 m³/day flow throttled by operating limit 80 m³/day -> 400 m³
    pond = WaterSource(
        source_id="POND-1",
        name="Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=500.0,
        current_available_volume_m3=300.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    canal = WaterSource(
        source_id="CANAL-1",
        name="Canal",
        source_type=WaterSourceType.CANAL,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        daily_flow_rate_m3_day=100.0,
        data_basis=SupplyDataBasis.USER_PROVIDED,
        provenance=_prov(),
    )
    reg = WaterSourceRegistry(sources=[pond, canal])

    rec_pond = WaterSupplyRecord(
        record_id="R-POND",
        source_id="POND-1",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        available_volume_m3=300.0,
        observed_at=datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc),
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    rec_canal = WaterSupplyRecord(
        record_id="R-CANAL",
        source_id="CANAL-1",
        source_type=WaterSourceType.CANAL,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        daily_flow_m3_day=100.0,
        operating_limit_m3_day=80.0,
        observed_at=datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc),
        data_basis=SupplyDataBasis.USER_PROVIDED,
        provenance=_prov(),
    )

    avail = evaluate_water_availability(
        registry=reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),  # 5 days
        supply_records=[rec_pond, rec_canal],
        evaluation_time=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
    )
    assert avail.status == WaterAvailabilityStatus.AVAILABLE
    assert avail.verified_stored_volume_m3 == pytest.approx(300.0)
    assert avail.verified_period_flow_volume_m3 == pytest.approx(400.0)
    assert avail.verified_available_volume_m3 == pytest.approx(700.0)

    # Apply global period allocation cap 500 m³ and delivery rate cap
    capped = evaluate_water_availability(
        registry=reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
        supply_records=[rec_pond, rec_canal],
        allocation_limits=[
            WaterAllocationLimit(limit_id="CAP-1", max_total_volume_m3=500.0),
        ],
        delivery_constraint=WaterDeliveryConstraint(
            conveyance_efficiency=0.80,
            max_delivery_rate_m3_day=72.0,  # 72*5 / 0.8 = 450 m³ source ceiling
        ),
        evaluation_time=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
    )
    assert capped.verified_available_volume_m3 == pytest.approx(450.0)
