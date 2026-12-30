from datetime import date, datetime, timezone

import pytest

from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import (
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
from app.schemas.water_supply import WaterAvailabilityStatus, WaterDeliveryConstraint
from app.services.water_supply.availability import AvailabilitySummary
from app.services.water_supply.reconciliation import (
    build_water_demand_from_irrigation,
    reconcile_demand_and_supply,
)


def _mock_irrigation(net_mm: float | None, eff: float | None) -> IrrigationRecommendationResponse:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    meta = DataSourceMetadata(source_name="Test", source_type=DataSourceType.DERIVED, retrieved_at=now)
    eff_obj = (
        IrrigationEfficiency(
            method=IrrigationMethod.SPRINKLER,
            efficiency_fraction=eff,
            source_type=IrrigationEfficiencySource.USER_PROVIDED,
            status=IrrigationCalculationStatus.VALID,
        )
        if eff is not None
        else IrrigationEfficiency(
            source_type=IrrigationEfficiencySource.UNAVAILABLE,
            status=IrrigationCalculationStatus.UNAVAILABLE,
            status_reason="Missing efficiency",
        )
    )
    gross_mm = (net_mm / eff) if (net_mm is not None and eff is not None) else None
    loss_mm = (gross_mm - net_mm) if (gross_mm is not None and net_mm is not None) else None

    return IrrigationRecommendationResponse(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id="maize",
        crop_name="Maize (Grain)",
        planting_date=date(2026, 11, 1),
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
        data_source_mode=WaterBalanceDataSource.HISTORICAL,
        trigger_assessment=IrrigationTriggerAssessment(
            date=date(2026, 12, 5),
            crop_id="maize",
            status=IrrigationTriggerStatus.IRRIGATION_TRIGGERED if (net_mm or 0) > 0 else IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
            reason="Test trigger",
        ),
        immediate_requirement=IrrigationRequirement(
            date=date(2026, 12, 5),
            crop_id="maize",
            net_irrigation_mm=net_mm,
            gross_irrigation_mm=gross_mm,
            application_loss_mm=loss_mm,
            status=IrrigationCalculationStatus.VALID if net_mm is not None else IrrigationCalculationStatus.UNAVAILABLE,
            gross_status=IrrigationCalculationStatus.VALID if gross_mm is not None else IrrigationCalculationStatus.UNAVAILABLE,
            provenance=meta,
        ),
        efficiency=eff_obj,
        schedule=IrrigationSchedule(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 5),
            trigger_threshold_description="RAW",
            total_net_irrigation_mm=net_mm,
            total_gross_irrigation_mm=gross_mm,
            total_application_loss_mm=loss_mm,
            valid_days=5,
            missing_days=0,
            completeness_pct=100.0,
            completeness_flag="COMPLETE",
        ),
        weather_source=meta,
        completeness_pct=100.0,
        completeness_flag="COMPLETE",
        calculated_at=now,
    )


def _avail(status: WaterAvailabilityStatus, vol_m3: float | None) -> AvailabilitySummary:
    return AvailabilitySummary(
        status=status,
        verified_available_volume_m3=vol_m3,
        verified_stored_volume_m3=vol_m3 or 0.0,
        verified_period_flow_volume_m3=0.0,
        source_units=[],
        global_allocation_limits=[],
        expired_source_ids=["OLD"] if status == WaterAvailabilityStatus.EXPIRED_DATA else [],
        unavailable_source_ids=[],
        warnings=[],
        status_reason=f"Status {status.value}",
    )


def test_reconciliation_efficiency_separation_and_sufficient_partial_insufficient():
    # Net = 30 mm over 1 ha -> 300 m³; field eff = 0.75 -> field gross = 40 mm = 400 m³
    # Conveyance eff = 0.80 -> source withdrawal = 400 / 0.80 = 500 m³ (loss = 100 m³)
    irr = _mock_irrigation(30.0, 0.75)
    constraint = WaterDeliveryConstraint(conveyance_efficiency=0.80)
    demand = build_water_demand_from_irrigation(
        irrigation=irr,
        irrigated_area_ha=1.0,
        delivery_constraint=constraint,
    )
    assert demand.net_irrigation_m3 == pytest.approx(300.0)
    assert demand.field_gross_irrigation_m3 == pytest.approx(400.0)
    assert demand.conveyance_loss_m3 == pytest.approx(100.0)
    assert demand.source_withdrawal_required_m3 == pytest.approx(500.0)

    # Sufficient
    suff = reconcile_demand_and_supply(
        demand=demand,
        availability=_avail(WaterAvailabilityStatus.AVAILABLE, 600.0),
    )
    assert suff.status == WaterAvailabilityStatus.SUFFICIENT
    assert suff.water_deficit_m3 == pytest.approx(0.0)
    assert suff.unmet_demand_pct == pytest.approx(0.0)
    assert suff.supply_coverage_pct == pytest.approx(100.0)
    assert suff.remaining_supply_after_demand_m3 == pytest.approx(100.0)

    # Partially available (300 of 500 m³ -> 60% coverage, 40% unmet)
    part = reconcile_demand_and_supply(
        demand=demand,
        availability=_avail(WaterAvailabilityStatus.AVAILABLE, 300.0),
    )
    assert part.status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE
    assert part.water_deficit_m3 == pytest.approx(200.0)
    assert part.supply_coverage_pct == pytest.approx(60.0)
    assert part.unmet_demand_pct == pytest.approx(40.0)

    # Insufficient (0 m³)
    insuff = reconcile_demand_and_supply(
        demand=demand,
        availability=_avail(WaterAvailabilityStatus.AVAILABLE, 0.0),
    )
    assert insuff.status == WaterAvailabilityStatus.INSUFFICIENT
    assert insuff.water_deficit_m3 == pytest.approx(500.0)
    assert insuff.unmet_demand_pct == pytest.approx(100.0)


def test_reconciliation_missing_conveyance_expired_and_zero_demand():
    irr = _mock_irrigation(30.0, 0.75)

    # Missing conveyance efficiency -> cannot claim sufficient supply
    no_ec = build_water_demand_from_irrigation(irrigation=irr, irrigated_area_ha=1.0, delivery_constraint=None)
    assert no_ec.source_withdrawal_required_m3 is None
    res_unavail = reconcile_demand_and_supply(
        demand=no_ec,
        availability=_avail(WaterAvailabilityStatus.AVAILABLE, 5000.0),
    )
    assert res_unavail.status == WaterAvailabilityStatus.UNAVAILABLE

    # Expired supply data
    with_ec = build_water_demand_from_irrigation(
        irrigation=irr,
        irrigated_area_ha=1.0,
        delivery_constraint=WaterDeliveryConstraint(conveyance_efficiency=0.8),
    )
    res_exp = reconcile_demand_and_supply(
        demand=with_ec,
        availability=_avail(WaterAvailabilityStatus.EXPIRED_DATA, None),
    )
    assert res_exp.status == WaterAvailabilityStatus.EXPIRED_DATA

    # Zero demand handled without division errors
    zero_irr = _mock_irrigation(0.0, None)
    zero_demand = build_water_demand_from_irrigation(irrigation=zero_irr, irrigated_area_ha=1.0)
    res_zero = reconcile_demand_and_supply(
        demand=zero_demand,
        availability=_avail(WaterAvailabilityStatus.AVAILABLE, 200.0),
    )
    assert res_zero.status == WaterAvailabilityStatus.SUFFICIENT
    assert res_zero.water_deficit_m3 == pytest.approx(0.0)
    assert res_zero.unmet_demand_pct == pytest.approx(0.0)
    assert res_zero.supply_coverage_pct == pytest.approx(100.0)
