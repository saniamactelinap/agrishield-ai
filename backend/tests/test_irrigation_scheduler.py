from datetime import date, datetime, timedelta, timezone

import pytest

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
from app.services.irrigation.requirement import resolve_application_efficiency
from app.services.irrigation.scheduler import build_irrigation_schedule


def _make_soil_water_summary(
    start: date,
    day_specs: list[tuple[float | None, float | None]],
    *,
    initial_dr: float = 40.0,
    taw: float = 100.0,
    raw: float = 50.0,
    mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
) -> PeriodSoilWaterSummary:
    w_type = DataSourceType.REANALYSIS if mode == WaterBalanceDataSource.HISTORICAL else DataSourceType.FORECAST
    w_meta = DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=w_type,
        retrieved_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
        source_record_id="SCHED-TEST",
    )
    records = []
    cur_dr: float | None = initial_dr
    for idx, (rain, etc) in enumerate(day_specs):
        d = start + timedelta(days=idx)
        if rain is None or etc is None or cur_dr is None:
            records.append(
                DailySoilWaterBalance(
                    date=d,
                    crop_id="maize",
                    rooting_depth_m=0.8,
                    taw_mm=taw,
                    raw_mm=raw,
                    depletion_fraction_p=0.5,
                    rainfall_mm=rain,
                    potential_etc_mm=etc,
                    stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                    status=SoilWaterCalculationStatus.UNAVAILABLE,
                    status_reason="Missing daily weather input.",
                )
            )
            cur_dr = None
        else:
            tent = cur_dr - rain + etc
            dp = max(0.0, -tent)
            end_dr = min(taw, max(0.0, tent))
            records.append(
                DailySoilWaterBalance(
                    date=d,
                    crop_id="maize",
                    rooting_depth_m=0.8,
                    taw_mm=taw,
                    raw_mm=raw,
                    depletion_fraction_p=0.5,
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
                    starting_depletion_mm=cur_dr,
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
            cur_dr = end_dr

    valid = [r for r in records if r.status == SoilWaterCalculationStatus.VALID]
    return PeriodSoilWaterSummary(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id="maize",
        crop_name="Maize (Grain)",
        planting_date=start - timedelta(days=30),
        start_date=start,
        end_date=start + timedelta(days=len(records) - 1),
        data_source_mode=mode,
        valid_days=len(valid),
        missing_days=len(records) - len(valid),
        completeness_pct=len(valid) / len(records) * 100.0,
        completeness_flag="COMPLETE" if len(valid) == len(records) else "PARTIAL",
        initial_depletion_mm=initial_dr,
        final_depletion_mm=valid[-1].ending_depletion_mm if valid else None,
        initial_condition=InitialSoilWaterCondition(
            source_type=InitialConditionSourceType.USER_INITIAL_DEPLETION,
            initial_depletion_mm=initial_dr,
            description="Test initial depletion",
            provenance=DataSourceMetadata(
                source_name="User test input",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
            ),
        ),
        daily_records=records,
        weather_source=w_meta,
        calculated_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
    )


def test_scheduler_triggers_updates_post_irrigation_state_and_delays_on_rain():
    start = date(2026, 6, 1)
    # Initial Dr=40, RAW=50, TAW=100; target=20 mm, eff=0.75
    # Day 1: rain=0, ETc=6 -> pre_dr=46 <= 50 (no trigger)
    # Day 2: rain=0, ETc=6 -> pre_dr=52 > 50 -> trigger! net=52-20=32, gross=32/0.75, end_dr=20
    # Day 3: rain=10, ETc=5 -> pre_dr=20-10+5=15 <= 50 (no trigger)
    summary = _make_soil_water_summary(
        start,
        [(0.0, 6.0), (0.0, 6.0), (10.0, 5.0)],
        initial_dr=40.0,
        taw=100.0,
        raw=50.0,
        mode=WaterBalanceDataSource.FORECAST,
    )
    eff = resolve_application_efficiency(application_efficiency=0.75)

    sched = build_irrigation_schedule(
        soil_water=summary,
        efficiency=eff,
        target_depletion_mm=20.0,
    )
    assert sched.completeness_flag == "COMPLETE"
    assert sched.potential_irrigation_dates == [date(2026, 6, 2)]
    assert sched.total_net_irrigation_mm == pytest.approx(32.0)
    assert sched.total_gross_irrigation_mm == pytest.approx(32.0 / 0.75)

    d1, d2, d3 = sched.daily_records
    assert d1.trigger_status == IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER
    assert d1.ending_depletion_mm == pytest.approx(46.0)
    assert d1.rainfall_source_type == DataSourceType.FORECAST

    assert d2.trigger_status == IrrigationTriggerStatus.IRRIGATION_TRIGGERED
    assert d2.irrigation_event_planned is True
    assert d2.pre_irrigation_depletion_mm == pytest.approx(52.0)
    assert d2.ending_depletion_mm == pytest.approx(20.0)
    assert "SIMULATED_IRRIGATION_EVENT" in d2.quality_flags

    assert d3.starting_depletion_mm == pytest.approx(20.0)
    assert d3.ending_depletion_mm == pytest.approx(15.0)
    assert any("FORECAST rainfall" in w for w in sched.warnings)


def test_scheduler_halts_on_missing_daily_data_without_zero_filling():
    start = date(2026, 6, 1)
    summary = _make_soil_water_summary(
        start,
        [(0.0, 5.0), (None, 5.0), (0.0, 5.0)],
        mode=WaterBalanceDataSource.HISTORICAL,
    )
    sched = build_irrigation_schedule(soil_water=summary)
    assert sched.completeness_flag == "PARTIAL"
    assert sched.valid_days == 1
    assert sched.missing_days == 2
    assert sched.daily_records[0].status == IrrigationCalculationStatus.VALID
    assert sched.daily_records[0].rainfall_source_type == DataSourceType.REANALYSIS
    assert sched.daily_records[1].status == IrrigationCalculationStatus.UNAVAILABLE
    assert sched.daily_records[2].status == IrrigationCalculationStatus.UNAVAILABLE
