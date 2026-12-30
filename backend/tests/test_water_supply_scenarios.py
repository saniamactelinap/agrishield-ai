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
from app.schemas.water_supply import (
    SupplyDataBasis,
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeliveryConstraint,
    WaterSource,
    WaterSourceType,
)
from app.services.water_supply.availability import evaluate_water_availability
from app.services.water_supply.reconciliation import (
    build_water_demand_from_irrigation,
    reconcile_demand_and_supply,
)
from app.services.water_supply.scenarios import generate_water_supply_scenarios
from app.services.water_supply.source_registry import WaterSourceRegistry


def _prov() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="Test",
        source_type=DataSourceType.OBSERVED,
        retrieved_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )


def _mock_irr() -> IrrigationRecommendationResponse:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    meta = _prov()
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
            status=IrrigationTriggerStatus.IRRIGATION_TRIGGERED,
            reason="Test",
        ),
        immediate_requirement=IrrigationRequirement(
            date=date(2026, 12, 5),
            crop_id="maize",
            net_irrigation_mm=30.0,
            gross_irrigation_mm=40.0,
            application_loss_mm=10.0,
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
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 5),
            trigger_threshold_description="RAW",
            total_net_irrigation_mm=30.0,
            total_gross_irrigation_mm=40.0,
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


def test_supply_scenarios_compare_confirmed_reduced_allocation_conveyance_and_supplemental():
    # Demand: 40 mm * 1 ha = 400 m³ field gross; base e_c = 0.80 -> 500 m³ source withdrawal required
    irr = _mock_irr()
    pond = WaterSource(
        source_id="POND-1",
        name="Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=1000.0,
        current_available_volume_m3=600.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    reg = WaterSourceRegistry(sources=[pond])
    limits = [WaterAllocationLimit(limit_id="CAP-450", max_total_volume_m3=450.0)]
    constraint = WaterDeliveryConstraint(conveyance_efficiency=0.80)

    avail = evaluate_water_availability(
        registry=reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
        allocation_limits=limits,
        delivery_constraint=constraint,
    )
    demand = build_water_demand_from_irrigation(
        irrigation=irr,
        irrigated_area_ha=1.0,
        delivery_constraint=constraint,
    )
    deficit = reconcile_demand_and_supply(demand=demand, availability=avail)

    scenarios = generate_water_supply_scenarios(
        irrigation=irr,
        demand=demand,
        availability=avail,
        deficit=deficit,
        registry=reg,
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 5),
        allocation_limits=limits,
        delivery_constraint=constraint,
        irrigated_area_ha=1.0,
        reduced_supply_factor=0.80,
        comparison_conveyance_efficiencies=[0.95],
        additional_supply_m3=100.0,
    )

    by_id = {s.scenario_id: s for s in scenarios}
    assert by_id["scenario_1_confirmed_supply"].is_hypothetical is False
    assert by_id["scenario_1_confirmed_supply"].status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE
    assert by_id["scenario_1_confirmed_supply"].unmet_demand_m3 == pytest.approx(50.0)

    # Reduced supply (0.8 * 450 = 360 m³) -> deficit 140 m³
    assert by_id["scenario_2_reduced_supply"].is_hypothetical is True
    assert by_id["scenario_2_reduced_supply"].unmet_demand_m3 == pytest.approx(140.0)

    # Unconstrained physical supply (600 m³) covers 500 m³ withdrawal -> SUFFICIENT
    assert by_id["scenario_3_unconstrained_physical_comparison"].status == WaterAvailabilityStatus.SUFFICIENT

    # Higher conveyance eff e_c=0.95 lowers withdrawal to 400/0.95 = 421.05 <= 450 -> SUFFICIENT
    assert by_id["scenario_4_conveyance_eff_1"].status == WaterAvailabilityStatus.SUFFICIENT
    assert by_id["scenario_4_conveyance_eff_1"].remaining_water_m3 == pytest.approx(450.0 - 400.0 / 0.95)

    # Additional 100 m³ -> 550 m³ >= 500 m³ -> SUFFICIENT
    assert by_id["scenario_5_additional_supply"].status == WaterAvailabilityStatus.SUFFICIENT
    assert by_id["scenario_5_additional_supply"].remaining_water_m3 == pytest.approx(50.0)
