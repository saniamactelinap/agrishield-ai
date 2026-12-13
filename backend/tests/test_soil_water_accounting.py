from datetime import date, datetime, timezone

import pytest

from app.schemas.common import DataSourceType
from app.schemas.soil_water import (
    InitialConditionSourceType,
    InitialScenarioPreset,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.services.soil_water.water_accounting import (
    resolve_initial_soil_water_condition,
    step_daily_soil_water_balance,
)


def test_resolve_initial_condition_variants_and_missing_rejection():
    with pytest.raises(ValueError, match="explicit initial soil-water condition is required"):
        resolve_initial_soil_water_condition(
            taw_mm=100.0,
            field_capacity_m3_m3=0.30,
            wilting_point_m3_m3=0.10,
            rooting_depth_m=0.5,
            base_depletion_fraction_p=0.5,
        )

    # Conflicting inputs rejected
    with pytest.raises(ValueError, match="only one"):
        resolve_initial_soil_water_condition(
            taw_mm=100.0,
            field_capacity_m3_m3=0.30,
            wilting_point_m3_m3=0.10,
            rooting_depth_m=0.5,
            base_depletion_fraction_p=0.5,
            initial_depletion_mm=10.0,
            initial_scenario=InitialScenarioPreset.FIELD_CAPACITY,
        )

    # Observed sensor VWC conversion: FC=0.30, VWC=0.24, Zr=0.5m -> Dr,0 = 1000*(0.30-0.24)*0.5 = 30.0 mm
    obs = resolve_initial_soil_water_condition(
        taw_mm=100.0,
        field_capacity_m3_m3=0.30,
        wilting_point_m3_m3=0.10,
        rooting_depth_m=0.5,
        base_depletion_fraction_p=0.5,
        measured_vwc_m3_m3=0.24,
        measured_source_name="TDR Probe Plot-A",
        measured_timestamp=datetime(2024, 6, 1, 6, 0, tzinfo=timezone.utc),
    )
    assert obs.source_type == InitialConditionSourceType.MEASURED_SOIL_MOISTURE
    assert obs.provenance.source_type == DataSourceType.OBSERVED
    assert obs.initial_depletion_mm == pytest.approx(30.0)

    # Explicit scenario assumption is tagged SCENARIO_ASSUMPTION / ESTIMATED (non-observational)
    scen = resolve_initial_soil_water_condition(
        taw_mm=100.0,
        field_capacity_m3_m3=0.30,
        wilting_point_m3_m3=0.10,
        rooting_depth_m=0.5,
        base_depletion_fraction_p=0.5,
        initial_scenario=InitialScenarioPreset.HALF_TAW,
    )
    assert scen.source_type == InitialConditionSourceType.SCENARIO_ASSUMPTION
    assert scen.provenance.source_type == DataSourceType.ESTIMATED
    assert scen.initial_depletion_mm == pytest.approx(50.0)

    # Invalid out-of-range depletion rejected
    with pytest.raises(ValueError, match="must lie within"):
        resolve_initial_soil_water_condition(
            taw_mm=100.0,
            field_capacity_m3_m3=0.30,
            wilting_point_m3_m3=0.10,
            rooting_depth_m=0.5,
            base_depletion_fraction_p=0.5,
            initial_depletion_mm=120.0,
        )


def test_step_daily_accounting_conservation_deep_percolation_and_runoff():
    # Case 1: Heavy rain triggers FAO-56 Eq. 88 deep percolation (Dr_end = 0)
    heavy = step_daily_soil_water_balance(
        target_date=date(2024, 6, 1),
        crop_id="maize",
        rooting_depth_m=1.0,
        taw_mm=150.0,
        raw_mm=82.5,
        depletion_fraction_p=0.55,
        starting_depletion_mm=20.0,
        rainfall_mm=40.0,
        potential_etc_mm=5.0,
        runoff_mm=5.0,
    )
    assert heavy.status == SoilWaterCalculationStatus.VALID
    assert heavy.runoff_modelled is True
    assert heavy.runoff_mm == pytest.approx(5.0)
    # Infiltrated = 35, starting=20, ETc=5 -> tentative=-10 -> DP=10, Dr_end=0, effective_rain = 35-10=25
    assert heavy.deep_percolation_mm == pytest.approx(10.0)
    assert heavy.ending_depletion_mm == pytest.approx(0.0)
    assert heavy.effective_rainfall_mm == pytest.approx(25.0)
    assert heavy.remaining_available_water_mm == pytest.approx(150.0)
    assert heavy.stress_threshold_status == SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED

    # Case 2: Dry day crosses RAW threshold
    dry = step_daily_soil_water_balance(
        target_date=date(2024, 6, 2),
        crop_id="maize",
        rooting_depth_m=1.0,
        taw_mm=150.0,
        raw_mm=82.5,
        depletion_fraction_p=0.55,
        starting_depletion_mm=80.0,
        rainfall_mm=0.0,
        potential_etc_mm=6.0,
    )
    assert dry.runoff_modelled is False
    assert "RUNOFF_SIMPLIFIED_ZERO_NO_CN_OR_SLOPE" in dry.quality_flags
    assert dry.ending_depletion_mm == pytest.approx(86.0)
    assert dry.remaining_available_water_mm == pytest.approx(64.0)
    assert dry.stress_threshold_status == SoilWaterStressStatus.THRESHOLD_CROSSED

    # Case 3: Wilting boundary accounts for unmet atmospheric ETc instead of silently clipping
    wilting = step_daily_soil_water_balance(
        target_date=date(2024, 6, 3),
        crop_id="maize",
        rooting_depth_m=1.0,
        taw_mm=150.0,
        raw_mm=82.5,
        depletion_fraction_p=0.55,
        starting_depletion_mm=147.0,
        rainfall_mm=0.0,
        potential_etc_mm=6.0,
    )
    assert wilting.ending_depletion_mm == pytest.approx(150.0)
    assert wilting.effective_etc_mm == pytest.approx(3.0)
    assert wilting.unmet_atmospheric_etc_mm == pytest.approx(3.0)
    assert "POTENTIAL_ETC_EXCEEDS_TAW_WATER_LIMITED_DEFICIT_ACCOUNTED" in wilting.quality_flags


def test_step_daily_accounting_rejects_invalid_state_and_preserves_missing():
    with pytest.raises(ValueError, match="starting_depletion_mm"):
        step_daily_soil_water_balance(
            target_date=date(2024, 6, 1),
            crop_id="maize",
            rooting_depth_m=1.0,
            taw_mm=150.0,
            raw_mm=82.5,
            depletion_fraction_p=0.55,
            starting_depletion_mm=-5.0,
            rainfall_mm=0.0,
            potential_etc_mm=5.0,
        )

    missing_rain = step_daily_soil_water_balance(
        target_date=date(2024, 6, 1),
        crop_id="maize",
        rooting_depth_m=1.0,
        taw_mm=150.0,
        raw_mm=82.5,
        depletion_fraction_p=0.55,
        starting_depletion_mm=20.0,
        rainfall_mm=None,
        potential_etc_mm=5.0,
    )
    assert missing_rain.status == SoilWaterCalculationStatus.UNAVAILABLE
    assert missing_rain.ending_depletion_mm is None
    assert "rainfall" in (missing_rain.status_reason or "").lower()
