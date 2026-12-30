from datetime import date, datetime, timedelta, timezone

import pytest

from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import (
    DailyIrrigationSchedulePoint,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationEfficiencySource,
    IrrigationMethod,
    IrrigationRecommendationResponse,
    IrrigationRequirement,
    IrrigationSchedule,
    IrrigationTriggerAssessment,
    IrrigationTriggerStatus,
)
from app.schemas.location import LocationReference
from app.schemas.water_balance import WaterBalanceDataSource
from app.schemas.water_supply import (
    SupplyDataBasis,
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeliveryConstraint,
    WaterSource,
    WaterSourceType,
)
from app.services.water_supply.availability import evaluate_water_availability
from app.services.water_supply.scheduler import build_daily_supply_schedule
from app.services.water_supply.source_registry import WaterSourceRegistry


def _prov() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="Test",
        source_type=DataSourceType.OBSERVED,
        retrieved_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )


def _mock_irrigation_schedule(
    start: date,
    daily_gross_mm: list[float | None],
) -> IrrigationRecommendationResponse:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    meta = _prov()
    pts = []
    for i, g_mm in enumerate(daily_gross_mm):
        d = start + timedelta(days=i)
        if g_mm is None:
            pts.append(
                DailyIrrigationSchedulePoint(
                    date=d,
                    crop_id="maize",
                    rainfall_source_type=DataSourceType.REANALYSIS,
                    trigger_status=IrrigationTriggerStatus.UNAVAILABLE,
                    irrigation_event_planned=False,
                    status=IrrigationCalculationStatus.UNAVAILABLE,
                    status_reason="Missing daily weather record.",
                )
            )
        else:
            net_mm = g_mm * 0.75
            pts.append(
                DailyIrrigationSchedulePoint(
                    date=d,
                    crop_id="maize",
                    rooting_depth_m=0.8,
                    taw_mm=100.0,
                    raw_mm=55.0,
                    rainfall_mm=0.0,
                    rainfall_source_type=DataSourceType.REANALYSIS,
                    effective_rainfall_mm=0.0,
                    potential_etc_mm=5.0,
                    starting_depletion_mm=30.0,
                    pre_irrigation_depletion_mm=35.0,
                    trigger_status=(
                        IrrigationTriggerStatus.IRRIGATION_TRIGGERED
                        if g_mm > 0
                        else IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER
                    ),
                    irrigation_event_planned=g_mm > 0,
                    simulated_net_irrigation_mm=net_mm,
                    simulated_gross_irrigation_mm=g_mm,
                    simulated_application_loss_mm=g_mm - net_mm,
                    ending_depletion_mm=20.0,
                    remaining_available_water_mm=80.0,
                    status=IrrigationCalculationStatus.VALID,
                )
            )

    valid_pts = [p for p in pts if p.status == IrrigationCalculationStatus.VALID]
    return IrrigationRecommendationResponse(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id="maize",
        crop_name="Maize (Grain)",
        planting_date=start - timedelta(days=30),
        start_date=start,
        end_date=start + timedelta(days=len(pts) - 1),
        data_source_mode=WaterBalanceDataSource.HISTORICAL,
        trigger_assessment=IrrigationTriggerAssessment(
            date=start,
            crop_id="maize",
            status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
            reason="Test",
        ),
        immediate_requirement=IrrigationRequirement(
            date=start,
            crop_id="maize",
            net_irrigation_mm=0.0,
            gross_irrigation_mm=0.0,
            application_loss_mm=0.0,
            status=IrrigationCalculationStatus.VALID,
            gross_status=IrrigationCalculationStatus.VALID,
            provenance=meta,
        ),
        efficiency=IrrigationEfficiency(
            method=IrrigationMethod.SPRINKLER,
            efficiency_fraction=0.75,
            source_type=IrrigationEfficiencySource.USER_PROVIDED,
            status=IrrigationCalculationStatus.VALID,
        ),
        schedule=IrrigationSchedule(
            start_date=start,
            end_date=start + timedelta(days=len(pts) - 1),
            trigger_threshold_description="RAW",
            daily_records=pts,
            total_net_irrigation_mm=sum(p.simulated_net_irrigation_mm or 0.0 for p in valid_pts),
            total_gross_irrigation_mm=sum(p.simulated_gross_irrigation_mm or 0.0 for p in valid_pts),
            valid_days=len(valid_pts),
            missing_days=len(pts) - len(valid_pts),
            completeness_pct=len(valid_pts) / len(pts) * 100.0,
            completeness_flag="COMPLETE" if len(valid_pts) == len(pts) else "PARTIAL",
        ),
        weather_source=meta,
        completeness_pct=len(valid_pts) / len(pts) * 100.0,
        completeness_flag="COMPLETE" if len(valid_pts) == len(pts) else "PARTIAL",
        calculated_at=now,
    )


def test_daily_supply_depletes_stored_pool_without_double_allocation():
    # Pond has 350 m³ total stored volume. Area = 1.0 ha, conveyance eff = 0.80.
    # Day 1 gross = 16 mm -> 160 / 0.8 = 200 m³ required (allocated 200, remaining 150)
    # Day 2 gross = 16 mm -> 160 / 0.8 = 200 m³ required (allocated 150, shortage 50 -> first shortage!)
    # Day 3 gross = 8 mm -> 80 / 0.8 = 100 m³ required (allocated 0, shortage 100)
    start = date(2026, 12, 1)
    irr = _mock_irrigation_schedule(start, [16.0, 16.0, 8.0])
    pond = WaterSource(
        source_id="POND-1",
        name="Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=500.0,
        current_available_volume_m3=350.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    reg = WaterSourceRegistry(sources=[pond])
    constraint = WaterDeliveryConstraint(conveyance_efficiency=0.80)
    avail = evaluate_water_availability(
        registry=reg,
        start_date=start,
        end_date=start + timedelta(days=2),
        delivery_constraint=constraint,
        evaluation_time=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
    )

    sched = build_daily_supply_schedule(
        irrigation=irr,
        availability=avail,
        irrigated_area_ha=1.0,
        delivery_constraint=constraint,
    )
    assert sched.completeness_flag == "COMPLETE"
    assert sched.first_shortage_date == date(2026, 12, 2)
    assert sched.shortage_dates == [date(2026, 12, 2), date(2026, 12, 3)]

    p1, p2, p3 = sched.daily_points
    assert p1.status == WaterAvailabilityStatus.SUFFICIENT
    assert p1.allocated_supply_m3 == pytest.approx(200.0)
    assert p1.remaining_stored_volume_m3 == pytest.approx(150.0)

    assert p2.status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE
    assert p2.allocated_supply_m3 == pytest.approx(150.0)
    assert p2.shortage_m3 == pytest.approx(50.0)
    assert p2.remaining_stored_volume_m3 == pytest.approx(0.0)

    assert p3.status == WaterAvailabilityStatus.INSUFFICIENT
    assert p3.allocated_supply_m3 == pytest.approx(0.0)
    assert p3.shortage_m3 == pytest.approx(100.0)


def test_daily_scheduler_allocation_cap_and_missing_days():
    start = date(2026, 12, 1)
    irr = _mock_irrigation_schedule(start, [16.0, None, 16.0])
    canal = WaterSource(
        source_id="CANAL-1",
        name="Canal",
        source_type=WaterSourceType.CANAL,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        daily_flow_rate_m3_day=300.0,
        data_basis=SupplyDataBasis.USER_PROVIDED,
        provenance=_prov(),
    )
    reg = WaterSourceRegistry(sources=[canal])
    limits = [WaterAllocationLimit(limit_id="DAILY-CAP", max_daily_volume_m3_day=150.0)]
    constraint = WaterDeliveryConstraint(conveyance_efficiency=0.80)
    avail = evaluate_water_availability(
        registry=reg,
        start_date=start,
        end_date=start + timedelta(days=2),
        allocation_limits=limits,
        delivery_constraint=constraint,
    )

    sched = build_daily_supply_schedule(
        irrigation=irr,
        availability=avail,
        irrigated_area_ha=1.0,
        delivery_constraint=constraint,
    )
    assert sched.completeness_flag == "PARTIAL"
    assert sched.daily_points[0].allocated_supply_m3 == pytest.approx(150.0)
    assert sched.daily_points[0].shortage_m3 == pytest.approx(50.0)
    assert sched.daily_points[1].status == WaterAvailabilityStatus.UNAVAILABLE
    assert sched.daily_points[2].status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE
