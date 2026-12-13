from datetime import date, datetime, timedelta, timezone

import pytest

from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import IrrigationMethod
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
from app.services.irrigation.scenarios import generate_irrigation_scenarios
from app.services.irrigation.scheduler import build_irrigation_schedule


def _make_summary(
    start: date,
    day_specs: list[tuple[float | None, float | None]],
    *,
    initial_dr: float = 42.0,
    taw: float = 100.0,
    raw: float = 50.0,
    mode: WaterBalanceDataSource = WaterBalanceDataSource.FORECAST,
) -> PeriodSoilWaterSummary:
    w_type = DataSourceType.FORECAST if mode == WaterBalanceDataSource.FORECAST else DataSourceType.REANALYSIS
    w_meta = DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=w_type,
        retrieved_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
        source_record_id="SCEN-TEST",
    )
    records = []
    cur: float | None = initial_dr
    for idx, (rain, etc) in enumerate(day_specs):
        d = start + timedelta(days=idx)
        if rain is None or etc is None or cur is None:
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
                    status_reason="Missing daily inputs.",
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
                    starting_depletion_mm=cur,
                    ending_depletion_mm=end_dr,
                    remaining_available_water_mm=taw - end_dr,
                    stress_threshold_status=SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED,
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
            description="Test initial",
            provenance=DataSourceMetadata(
                source_name="User input",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
            ),
        ),
        daily_records=records,
        weather_source=w_meta,
        calculated_at=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
    )


def test_scenarios_compare_forecast_contingency_target_and_efficiencies():
    start = date(2026, 6, 1)
    # Forecast rain of 15 mm on day 2 delays/reduces irrigation compared with zero-rainfall contingency
    summary = _make_summary(
        start,
        [(0.0, 6.0), (15.0, 6.0), (0.0, 6.0)],
        initial_dr=46.0,
        taw=100.0,
        raw=50.0,
        mode=WaterBalanceDataSource.FORECAST,
    )
    eff_sprinkler = resolve_application_efficiency(
        irrigation_method=IrrigationMethod.SPRINKLER,
        application_efficiency=0.75,
    )
    baseline = build_irrigation_schedule(soil_water=summary, efficiency=eff_sprinkler)

    scenarios = generate_irrigation_scenarios(
        soil_water=summary,
        baseline_schedule=baseline,
        efficiency=eff_sprinkler,
        conservative_target_depletion_mm=30.0,
        comparison_efficiencies=[
            (IrrigationMethod.SURFACE, 0.60),
            (IrrigationMethod.DRIP, 0.90),
        ],
    )
    ids = {s.scenario_id: s for s in scenarios}
    assert "scenario_a_raw_replenishment" in ids
    assert "scenario_b_target_replenishment" in ids
    assert "scenario_c_zero_rainfall_contingency" in ids
    assert "scenario_d_efficiency_1_surface" in ids
    assert "scenario_d_efficiency_2_drip" in ids

    scen_a = ids["scenario_a_raw_replenishment"]
    scen_b = ids["scenario_b_target_replenishment"]
    scen_c = ids["scenario_c_zero_rainfall_contingency"]
    scen_drip = ids["scenario_d_efficiency_2_drip"]

    # Day 1 triggers at 46+6=52 > 50 (net=2), Day 2 rain=15 brings Dr=50-15+6=41, Day 3 Dr=47 <= 50 -> baseline net=2
    assert scen_a.net_irrigation_mm == pytest.approx(2.0)
    assert scen_a.forecast_uncertainty_note is not None
    # Conservative target=30 applies 52-30=22 mm on day 1
    assert scen_b.net_irrigation_mm == pytest.approx(22.0)
    assert scen_b.difference_from_baseline_net_mm == pytest.approx(20.0)
    # Zero-rain contingency misses day 2's 15mm rain -> needs much more irrigation than baseline
    assert scen_c.net_irrigation_mm is not None and scen_c.net_irrigation_mm > scen_a.net_irrigation_mm
    assert scen_c.difference_from_baseline_net_mm is not None and scen_c.difference_from_baseline_net_mm > 0
    # Drip (0.90) saves gross water vs sprinkler baseline (0.75)
    assert scen_drip.gross_irrigation_mm is not None and scen_a.gross_irrigation_mm is not None
    assert scen_drip.gross_irrigation_mm < scen_a.gross_irrigation_mm
    assert scen_drip.water_saved_gross_mm is not None and scen_drip.water_saved_gross_mm > 0.0


def test_scenarios_preserve_missing_efficiency_and_partial_data():
    start = date(2026, 6, 1)
    summary = _make_summary(
        start,
        [(0.0, 6.0), (None, 6.0)],
        initial_dr=48.0,
        mode=WaterBalanceDataSource.HISTORICAL,
    )
    baseline = build_irrigation_schedule(soil_water=summary, efficiency=None)
    scenarios = generate_irrigation_scenarios(
        soil_water=summary,
        baseline_schedule=baseline,
        efficiency=None,
    )
    assert scenarios[0].completeness_pct == pytest.approx(50.0)
    assert scenarios[0].gross_irrigation_mm is None
    assert scenarios[0].water_saved_gross_mm is None
