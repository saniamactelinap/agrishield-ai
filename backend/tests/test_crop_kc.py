from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.data.crop_coefficients import get_crop_profile
from app.schemas.crop_coefficient import (
    CropGrowthCalendar,
    CropWaterCalculationStatus,
    Fao56GrowthStage,
    KcDeterminationMethod,
)
from app.services.crop_water.kc import (
    StageWindow,
    build_crop_calendar,
    calculate_daily_kc,
    compute_stage_windows,
    validate_stage_windows,
)


def test_stage_windows_contiguous_and_crop_specific():
    planting = date(2024, 6, 1)
    maize = get_crop_profile("maize")
    rice = get_crop_profile("rice")
    assert maize is not None and rice is not None

    maize_windows = compute_stage_windows(maize, planting)
    rice_windows = compute_stage_windows(rice, planting)

    assert maize_windows[Fao56GrowthStage.INITIAL].duration_days == 20
    assert maize_windows[Fao56GrowthStage.LATE_SEASON].end_date == planting + timedelta(days=124)
    assert rice_windows[Fao56GrowthStage.LATE_SEASON].end_date == planting + timedelta(days=149)


def test_validate_stage_windows_rejects_overlap_and_gap():
    overlap = [
        StageWindow(Fao56GrowthStage.INITIAL, date(2024, 1, 1), date(2024, 1, 10), 10, 1, 10),
        StageWindow(Fao56GrowthStage.DEVELOPMENT, date(2024, 1, 10), date(2024, 1, 20), 11, 10, 20),
    ]
    with pytest.raises(ValueError, match="Overlapping"):
        validate_stage_windows(overlap)

    gap = [
        StageWindow(Fao56GrowthStage.INITIAL, date(2024, 1, 1), date(2024, 1, 10), 10, 1, 10),
        StageWindow(Fao56GrowthStage.DEVELOPMENT, date(2024, 1, 12), date(2024, 1, 20), 9, 12, 20),
    ]
    with pytest.raises(ValueError, match="Gap"):
        validate_stage_windows(gap)


def test_constant_and_interpolated_kc_across_all_stages():
    # Maize: L_ini=20 (kc=0.30), L_dev=35, L_mid=40 (kc=1.20), L_late=30 (kc_end=0.35), total=125
    maize = get_crop_profile("maize")
    assert maize is not None
    planting = date(2024, 6, 1)

    # Initial stage: day 1 and day 20
    day1 = calculate_daily_kc(maize, planting, planting)
    assert day1.status == CropWaterCalculationStatus.VALID
    assert day1.growth_stage == Fao56GrowthStage.INITIAL
    assert day1.day_of_season == 1
    assert day1.kc_value == pytest.approx(0.30)
    assert day1.determination_method == KcDeterminationMethod.FAO56_STAGE_CONSTANT
    assert day1.is_interpolated is False

    # Development stage: day 21 -> 0.30 + (1/35)*(1.20-0.30), day 55 -> 1.20
    day21 = calculate_daily_kc(maize, planting + timedelta(days=20), planting)
    assert day21.growth_stage == Fao56GrowthStage.DEVELOPMENT
    assert day21.determination_method == KcDeterminationMethod.FAO56_LINEAR_INTERPOLATION
    assert day21.is_interpolated is True
    assert day21.kc_value == pytest.approx(0.30 + (1.0 / 35.0) * (1.20 - 0.30))

    day55 = calculate_daily_kc(maize, planting + timedelta(days=54), planting)
    assert day55.growth_stage == Fao56GrowthStage.DEVELOPMENT
    assert day55.kc_value == pytest.approx(1.20)

    # Mid-season stage: day 56..95
    day70 = calculate_daily_kc(maize, planting + timedelta(days=69), planting)
    assert day70.growth_stage == Fao56GrowthStage.MID_SEASON
    assert day70.kc_value == pytest.approx(1.20)
    assert day70.is_interpolated is False

    # Late-season stage: day 96..125
    day110 = calculate_daily_kc(maize, planting + timedelta(days=109), planting)
    assert day110.growth_stage == Fao56GrowthStage.LATE_SEASON
    assert day110.is_interpolated is True
    assert day110.kc_value == pytest.approx(1.20 + (15.0 / 30.0) * (0.35 - 1.20))

    day125 = calculate_daily_kc(maize, planting + timedelta(days=124), planting)
    assert day125.growth_stage == Fao56GrowthStage.LATE_SEASON
    assert day125.kc_value == pytest.approx(0.35)


def test_leap_year_date_counting_is_exact():
    wheat = get_crop_profile("wheat")
    assert wheat is not None
    # Planted Jan 15 in leap year 2024 vs non-leap year 2023; Feb 29 exists only in 2024.
    res_leap = calculate_daily_kc(wheat, date(2024, 3, 15), date(2024, 1, 15))
    res_nonleap = calculate_daily_kc(wheat, date(2023, 3, 15), date(2023, 1, 15))
    assert res_leap.day_of_season == 61
    assert res_nonleap.day_of_season == 60


def test_missing_planting_date_and_out_of_calendar_bounds():
    rice = get_crop_profile("rice")
    assert rice is not None
    planting = date(2024, 6, 1)

    missing = calculate_daily_kc(rice, date(2024, 7, 1), None)
    assert missing.status == CropWaterCalculationStatus.UNAVAILABLE
    assert missing.kc_value is None
    assert missing.determination_method == KcDeterminationMethod.UNAVAILABLE
    assert "planting date" in (missing.status_reason or "").lower()

    pre_planting = calculate_daily_kc(rice, date(2024, 5, 31), planting)
    assert pre_planting.status == CropWaterCalculationStatus.UNAVAILABLE
    assert "precedes" in (pre_planting.status_reason or "").lower()

    post_harvest = calculate_daily_kc(rice, planting + timedelta(days=150), planting)
    assert post_harvest.status == CropWaterCalculationStatus.UNAVAILABLE
    assert post_harvest.kc_value is None
    assert "exceeds" in (post_harvest.status_reason or "").lower()

    explicit_harvest_cutoff = calculate_daily_kc(
        rice,
        date(2024, 9, 2),
        planting,
        expected_harvest_date=date(2024, 9, 1),
    )
    assert explicit_harvest_cutoff.status == CropWaterCalculationStatus.UNAVAILABLE


def test_build_crop_calendar_and_invalid_calendar_rejection():
    cotton = get_crop_profile("cotton")
    assert cotton is not None

    cal_missing = build_crop_calendar(cotton, None)
    assert cal_missing.planting_date is None
    assert cal_missing.current_stage is None

    planting = date(2024, 5, 1)
    cal = build_crop_calendar(cotton, planting, reference_date=date(2024, 6, 15))
    assert cal.current_stage == Fao56GrowthStage.DEVELOPMENT
    assert cal.expected_harvest_date == planting + timedelta(days=179)

    with pytest.raises(ValueError, match="cannot be earlier than planting_date"):
        build_crop_calendar(cotton, planting, expected_harvest_date=date(2024, 4, 15))

    with pytest.raises(ValidationError):
        CropGrowthCalendar(
            crop_id="cotton",
            planting_date=date(2024, 5, 1),
            expected_harvest_date=date(2024, 4, 1),
        )
