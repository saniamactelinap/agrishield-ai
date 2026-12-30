import asyncio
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
from app.services.water_supply.source_registry import WaterSourceRegistryError
from app.services.water_supply_service import WaterSupplyService


def _prov(source_type: DataSourceType = DataSourceType.OBSERVED) -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="WUA Gauging Station",
        source_type=source_type,
        retrieved_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )


def _mock_irrigation(
    start: date,
    mode: WaterBalanceDataSource = WaterBalanceDataSource.FORECAST,
) -> IrrigationRecommendationResponse:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    w_type = DataSourceType.FORECAST if mode == WaterBalanceDataSource.FORECAST else DataSourceType.REANALYSIS
    w_meta = _prov(w_type)
    s_meta = _prov(DataSourceType.MODELLED)
    pts = [
        DailyIrrigationSchedulePoint(
            date=start,
            crop_id="maize",
            rooting_depth_m=0.8,
            taw_mm=100.0,
            raw_mm=55.0,
            rainfall_mm=0.0,
            rainfall_source_type=w_type,
            effective_rainfall_mm=0.0,
            potential_etc_mm=5.0,
            starting_depletion_mm=52.0,
            pre_irrigation_depletion_mm=57.0,
            trigger_status=IrrigationTriggerStatus.IRRIGATION_TRIGGERED,
            irrigation_event_planned=True,
            simulated_net_irrigation_mm=24.0,
            simulated_gross_irrigation_mm=32.0,
            simulated_application_loss_mm=8.0,
            ending_depletion_mm=33.0,
            remaining_available_water_mm=67.0,
            status=IrrigationCalculationStatus.VALID,
        ),
        DailyIrrigationSchedulePoint(
            date=start + timedelta(days=1),
            crop_id="maize",
            rooting_depth_m=0.8,
            taw_mm=100.0,
            raw_mm=55.0,
            rainfall_mm=0.0,
            rainfall_source_type=w_type,
            effective_rainfall_mm=0.0,
            potential_etc_mm=5.0,
            starting_depletion_mm=33.0,
            pre_irrigation_depletion_mm=38.0,
            trigger_status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
            irrigation_event_planned=False,
            simulated_net_irrigation_mm=0.0,
            simulated_gross_irrigation_mm=0.0,
            simulated_application_loss_mm=0.0,
            ending_depletion_mm=38.0,
            remaining_available_water_mm=62.0,
            status=IrrigationCalculationStatus.VALID,
        ),
    ]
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
        end_date=start + timedelta(days=1),
        data_source_mode=mode,
        trigger_assessment=IrrigationTriggerAssessment(
            date=start + timedelta(days=1),
            crop_id="maize",
            status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
            reason="Test",
        ),
        immediate_requirement=IrrigationRequirement(
            date=start + timedelta(days=1),
            crop_id="maize",
            net_irrigation_mm=0.0,
            gross_irrigation_mm=0.0,
            application_loss_mm=0.0,
            status=IrrigationCalculationStatus.VALID,
            gross_status=IrrigationCalculationStatus.VALID,
            provenance=w_meta,
        ),
        efficiency=IrrigationEfficiency(
            method=IrrigationMethod.SPRINKLER,
            efficiency_fraction=0.75,
            source_type=IrrigationEfficiencySource.USER_PROVIDED,
            status=IrrigationCalculationStatus.VALID,
        ),
        schedule=IrrigationSchedule(
            start_date=start,
            end_date=start + timedelta(days=1),
            potential_irrigation_dates=[start],
            trigger_threshold_description="RAW",
            daily_records=pts,
            total_net_irrigation_mm=24.0,
            total_gross_irrigation_mm=32.0,
            total_application_loss_mm=8.0,
            valid_days=2,
            missing_days=0,
            completeness_pct=100.0,
            completeness_flag="COMPLETE",
        ),
        soil_source=s_meta,
        weather_source=w_meta,
        calculated_at=now,
        completeness_pct=100.0,
        completeness_flag="COMPLETE",
    )


class _StubIrrigationService:
    def __init__(self, result: IrrigationRecommendationResponse) -> None:
        self._result = result
        self.calls = 0

    async def get_irrigation_recommendation(self, **kwargs) -> IrrigationRecommendationResponse:
        self.calls += 1
        return self._result


def test_water_supply_service_reconciles_demand_supply_and_reuses_precomputed():
    start = date(2026, 12, 1)
    irr = _mock_irrigation(start, mode=WaterBalanceDataSource.FORECAST)
    stub = _StubIrrigationService(irr)
    service = WaterSupplyService(irrigation_service=stub)  # type: ignore[arg-type]

    pond = WaterSource(
        source_id="POND-1",
        name="Farm Pond",
        source_type=WaterSourceType.FARM_POND,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        total_capacity_m3=500.0,
        current_available_volume_m3=300.0,
        data_basis=SupplyDataBasis.OBSERVED,
        provenance=_prov(),
    )
    constraint = WaterDeliveryConstraint(conveyance_efficiency=0.80)

    # Demand: 32 mm * 1.0 ha = 320 m³ field gross; / 0.80 = 400 m³ withdrawal required vs 300 m³ available
    res = asyncio.run(
        service.assess_water_supply(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=1),
            planting_date=start - timedelta(days=30),
            data_source_mode=WaterBalanceDataSource.FORECAST,
            initial_depletion_mm=52.0,
            application_efficiency=0.75,
            irrigated_area_ha=1.0,
            sources=[pond],
            delivery_constraint=constraint,
        )
    )
    assert stub.calls == 1
    assert res.deficit.status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE
    assert res.demand.source_withdrawal_required_m3 == pytest.approx(400.0)
    assert res.deficit.water_deficit_m3 == pytest.approx(100.0)
    assert res.first_shortage_date == start
    assert res.weather_source.source_type == DataSourceType.FORECAST
    assert res.soil_source is not None and res.soil_source.source_type == DataSourceType.MODELLED

    # Precomputed irrigation_recommendation avoids refetching
    res2 = asyncio.run(
        service.assess_water_supply(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=1),
            data_source_mode=WaterBalanceDataSource.FORECAST,
            irrigated_area_ha=1.0,
            sources=[pond],
            allocation_limits=[WaterAllocationLimit(limit_id="CAP", max_total_volume_m3=450.0)],
            delivery_constraint=constraint,
            irrigation_recommendation=irr,
        )
    )
    assert stub.calls == 1
    assert res2.deficit.status == WaterAvailabilityStatus.PARTIALLY_AVAILABLE


def test_water_supply_service_missing_sources_and_invalid_registry_rejection():
    start = date(2026, 12, 1)
    irr = _mock_irrigation(start, mode=WaterBalanceDataSource.HISTORICAL)
    stub = _StubIrrigationService(irr)
    service = WaterSupplyService(irrigation_service=stub)  # type: ignore[arg-type]

    # Missing supply sources -> UNAVAILABLE (never zero or unlimited)
    res_no_src = asyncio.run(
        service.assess_water_supply(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=1),
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            irrigated_area_ha=1.0,
            delivery_constraint=WaterDeliveryConstraint(conveyance_efficiency=0.8),
        )
    )
    assert res_no_src.deficit.status == WaterAvailabilityStatus.UNAVAILABLE
    assert res_no_src.verified_available_supply_m3 is None

    # Theoretical groundwater rejected upfront before calling IrrigationService
    bad_src = WaterSource(
        source_id="GW-1",
        name="Aquifer",
        source_type=WaterSourceType.GROUNDWATER,
        availability_status=WaterAvailabilityStatus.AVAILABLE,
        current_available_volume_m3=1000.0,
        is_theoretical_only=True,
        data_basis=SupplyDataBasis.MODELLED,
        provenance=_prov(DataSourceType.MODELLED),
    )
    with pytest.raises(WaterSourceRegistryError):
        asyncio.run(
            service.assess_water_supply(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="maize",
                start_date=start,
                end_date=start + timedelta(days=1),
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                sources=[bad_src],
            )
        )
    assert stub.calls == 1
