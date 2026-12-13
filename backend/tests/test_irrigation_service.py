import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from app.data.crop_coefficients import UnsupportedCropError
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import IrrigationCalculationStatus, IrrigationTriggerStatus
from app.schemas.location import LocationReference
from app.schemas.soil_water import (
    DailySoilWaterBalance,
    InitialConditionSourceType,
    InitialSoilWaterCondition,
    PeriodSoilWaterSummary,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.irrigation_service import IrrigationService


def _fake_soil_water(
    start: date,
    day_specs: list[tuple[float | None, float | None]],
    *,
    crop_id: str = "maize",
    initial_dr: float | None = 45.0,
    taw: float = 100.0,
    raw: float = 55.0,
    mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
    unavailable_soil_reason: str | None = None,
) -> PeriodSoilWaterSummary:
    w_type = DataSourceType.REANALYSIS if mode == WaterBalanceDataSource.HISTORICAL else DataSourceType.FORECAST
    w_meta = DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=w_type,
        retrieved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
        source_record_id="SVC-W",
    )
    s_meta = DataSourceMetadata(
        source_name="ISRIC SoilGrids 2.0",
        source_type=DataSourceType.MODELLED,
        retrieved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
        source_record_id="SVC-SG",
    )

    records = []
    cur: float | None = initial_dr
    for idx, (rain, etc) in enumerate(day_specs):
        d = start + timedelta(days=idx)
        if unavailable_soil_reason or rain is None or etc is None or cur is None:
            records.append(
                DailySoilWaterBalance(
                    date=d,
                    crop_id=crop_id,
                    rooting_depth_m=0.8,
                    taw_mm=taw if not unavailable_soil_reason else None,
                    raw_mm=raw if not unavailable_soil_reason else None,
                    depletion_fraction_p=0.55 if not unavailable_soil_reason else None,
                    rainfall_mm=rain,
                    potential_etc_mm=etc,
                    stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                    status=SoilWaterCalculationStatus.UNAVAILABLE,
                    status_reason=unavailable_soil_reason or "Missing weather input.",
                )
            )
            cur = None
        else:
            tent = cur - rain + etc
            dp = max(0.0, -tent)
            end_dr = min(taw, max(0.0, tent))
            records.append(
                DailySoilWaterBalance(
                    date=d,
                    crop_id=crop_id,
                    rooting_depth_m=0.8,
                    taw_mm=taw,
                    raw_mm=raw,
                    depletion_fraction_p=0.55,
                    rainfall_mm=rain,
                    effective_rainfall_mm=max(0.0, rain - dp),
                    runoff_mm=0.0,
                    runoff_modelled=False,
                    deep_percolation_mm=dp,
                    capillary_rise_mm=0.0,
                    capillary_rise_modelled=False,
                    potential_etc_mm=etc,
                    effective_etc_mm=etc,
                    unmet_atmospheric_etc_mm=0.0,
                    starting_depletion_mm=cur,
                    ending_depletion_mm=end_dr,
                    remaining_available_water_mm=taw - end_dr,
                    stress_threshold_status=(
                        SoilWaterStressStatus.THRESHOLD_CROSSED
                        if end_dr > raw
                        else SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED
                    ),
                    status=SoilWaterCalculationStatus.VALID,
                )
            )
            cur = end_dr

    valid = [r for r in records if r.status == SoilWaterCalculationStatus.VALID]
    return PeriodSoilWaterSummary(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id=crop_id,
        crop_name="Maize (Grain)" if crop_id == "maize" else crop_id,
        planting_date=start - timedelta(days=30),
        start_date=start,
        end_date=start + timedelta(days=len(records) - 1),
        data_source_mode=mode,
        valid_days=len(valid),
        missing_days=len(records) - len(valid),
        completeness_pct=len(valid) / len(records) * 100.0,
        completeness_flag="HYDRAULICS_UNAVAILABLE" if unavailable_soil_reason else ("COMPLETE" if len(valid) == len(records) else "PARTIAL"),
        status_reason=unavailable_soil_reason,
        initial_depletion_mm=initial_dr if not unavailable_soil_reason else None,
        final_depletion_mm=valid[-1].ending_depletion_mm if valid else None,
        initial_condition=InitialSoilWaterCondition(
            source_type=InitialConditionSourceType.USER_INITIAL_DEPLETION,
            initial_depletion_mm=initial_dr,
            description="Test user depletion",
            provenance=DataSourceMetadata(
                source_name="User test",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
            ),
        )
        if not unavailable_soil_reason
        else None,
        daily_records=records,
        soil_source=s_meta,
        weather_source=w_meta,
        calculated_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
    )


class _StubSoilWaterService:
    def __init__(self, result: PeriodSoilWaterSummary | None = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls = 0

    async def get_soil_water_balance(self, **kwargs) -> PeriodSoilWaterSummary:
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


def test_irrigation_service_valid_and_missing_efficiency_provenance():
    start = date(2026, 6, 1)
    sw = _fake_soil_water(
        start,
        [(0.0, 6.0), (0.0, 6.0), (0.0, 6.0)],
        initial_dr=50.0,
        taw=100.0,
        raw=55.0,
        mode=WaterBalanceDataSource.FORECAST,
    )
    stub = _StubSoilWaterService(result=sw)
    svc = IrrigationService(soil_water_service=stub)  # type: ignore[arg-type]

    # Case 1: With explicit efficiency=0.75 and target=20
    res = asyncio.run(
        svc.get_irrigation_recommendation(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=2),
            planting_date=start - timedelta(days=30),
            data_source_mode=WaterBalanceDataSource.FORECAST,
            initial_depletion_mm=50.0,
            application_efficiency=0.75,
            target_depletion_mm=20.0,
        )
    )
    assert stub.calls == 1
    assert res.completeness_flag == "COMPLETE"
    assert res.weather_source.source_type == DataSourceType.FORECAST
    assert res.soil_source is not None and res.soil_source.source_type == DataSourceType.MODELLED
    assert res.schedule.potential_irrigation_dates == [date(2026, 6, 1)]
    assert res.schedule.total_net_irrigation_mm == pytest.approx(36.0)
    assert res.schedule.total_gross_irrigation_mm == pytest.approx(48.0)

    # Case 2: Reusing precomputed soil_water_summary with missing efficiency -> zero refetch, gross unavailable
    res_no_eff = asyncio.run(
        svc.get_irrigation_recommendation(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=2),
            planting_date=start - timedelta(days=30),
            data_source_mode=WaterBalanceDataSource.FORECAST,
            initial_depletion_mm=50.0,
            application_efficiency=None,
            target_depletion_mm=20.0,
            soil_water_summary=sw,
        )
    )
    assert stub.calls == 1
    assert res_no_eff.schedule.total_net_irrigation_mm == pytest.approx(36.0)
    assert res_no_eff.schedule.total_gross_irrigation_mm is None
    assert res_no_eff.immediate_requirement.gross_status == IrrigationCalculationStatus.UNAVAILABLE


def test_irrigation_service_unavailable_soil_incomplete_weather_and_error_propagation():
    start = date(2026, 6, 1)
    unavail_sw = _fake_soil_water(
        start,
        [(0.0, 5.0), (0.0, 5.0)],
        unavailable_soil_reason="SoilGrids pixel masked.",
    )
    svc_unavail = IrrigationService(soil_water_service=_StubSoilWaterService(result=unavail_sw))  # type: ignore[arg-type]
    res_unavail = asyncio.run(
        svc_unavail.get_irrigation_recommendation(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=1),
            initial_depletion_mm=20.0,
        )
    )
    assert res_unavail.trigger_assessment.status == IrrigationTriggerStatus.UNAVAILABLE
    assert res_unavail.immediate_requirement.status == IrrigationCalculationStatus.UNAVAILABLE
    assert res_unavail.scenarios == []

    # Missing daily ETc / rainfall keeps schedule PARTIAL
    partial_sw = _fake_soil_water(start, [(0.0, 6.0), (None, 6.0)], initial_dr=52.0)
    svc_partial = IrrigationService(soil_water_service=_StubSoilWaterService(result=partial_sw))  # type: ignore[arg-type]
    res_partial = asyncio.run(
        svc_partial.get_irrigation_recommendation(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=start,
            end_date=start + timedelta(days=1),
            initial_depletion_mm=52.0,
        )
    )
    assert res_partial.completeness_flag == "PARTIAL"
    assert res_partial.completeness_pct == pytest.approx(50.0)

    # Unsupported crop and missing initial state propagate cleanly
    svc_err = IrrigationService(
        soil_water_service=_StubSoilWaterService(exc=UnsupportedCropError("sugarcane"))  # type: ignore[arg-type]
    )
    with pytest.raises(UnsupportedCropError):
        asyncio.run(
            svc_err.get_irrigation_recommendation(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="sugarcane",
                start_date=start,
                end_date=start + timedelta(days=1),
                initial_depletion_mm=20.0,
            )
        )

    # Invalid efficiency rejected before calling SoilWaterService
    stub_never = _StubSoilWaterService(result=unavail_sw)
    svc_bad_eff = IrrigationService(soil_water_service=stub_never)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="application_efficiency"):
        asyncio.run(
            svc_bad_eff.get_irrigation_recommendation(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="maize",
                start_date=start,
                end_date=start + timedelta(days=1),
                initial_depletion_mm=20.0,
                application_efficiency=1.2,
            )
        )
    assert stub_never.calls == 0
