from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.data.crop_coefficients import get_crop_profile
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.crop_coefficient import (
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    Fao56GrowthStage,
    KcDeterminationMethod,
)
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyRainfallBalance,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.services.crop_water.etc import calculate_daily_etc, calculate_period_crop_water
from app.services.crop_water.kc import calculate_daily_kc


def _weather_meta(mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL) -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=(
            DataSourceType.REANALYSIS
            if mode == WaterBalanceDataSource.HISTORICAL
            else DataSourceType.FORECAST
        ),
        retrieved_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc),
        source_record_id="TEST-WEATHER",
    )


def _location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
    )


def _build_period_balance(
    start: date,
    et0_values: list[float | None],
    rain_values: list[float | None] | None = None,
    mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
) -> PeriodWaterBalance:
    records: list[DailyRainfallBalance] = []
    rains = rain_values or [0.0 for _ in et0_values]
    for idx, (et0, rain) in enumerate(zip(et0_values, rains)):
        day = start + timedelta(days=idx)
        if et0 is not None and rain is not None:
            records.append(
                DailyRainfallBalance(
                    date=day,
                    rainfall_mm=rain,
                    et0_mm=et0,
                    rainfall_minus_et0_mm=rain - et0,
                    status=WaterBalanceCalculationStatus.VALID,
                )
            )
        else:
            records.append(
                DailyRainfallBalance(
                    date=day,
                    rainfall_mm=rain,
                    et0_mm=et0,
                    rainfall_minus_et0_mm=None,
                    status=WaterBalanceCalculationStatus.UNAVAILABLE,
                    status_reason="Missing meteorological radiation input.",
                )
            )

    valid = [r for r in records if r.status == WaterBalanceCalculationStatus.VALID]
    total_days = len(records)
    valid_days = len(valid)
    missing_days = total_days - valid_days
    return PeriodWaterBalance(
        assessment_id="wb-test-1",
        location=_location(),
        data_source_mode=mode,
        start_date=start,
        end_date=start + timedelta(days=total_days - 1),
        total_days=total_days,
        valid_days=valid_days,
        missing_days=missing_days,
        completeness_pct=(valid_days / total_days) * 100.0,
        is_complete=(valid_days == total_days),
        total_rainfall_mm=sum(r.rainfall_mm for r in valid if r.rainfall_mm is not None) if valid_days else None,
        total_et0_mm=sum(r.et0_mm for r in valid if r.et0_mm is not None) if valid_days else None,
        cumulative_balance_mm=sum(r.rainfall_minus_et0_mm for r in valid if r.rainfall_minus_et0_mm is not None)
        if valid_days
        else None,
        daily_records=records,
        source=_weather_meta(mode),
    )


def test_calculate_daily_etc_valid_and_missing_inputs():
    rice = get_crop_profile("rice")
    assert rice is not None
    planting = date(2024, 6, 1)
    kc_rec = calculate_daily_kc(rice, date(2024, 6, 10), planting)
    weather_meta = _weather_meta()

    res = calculate_daily_etc(
        target_date=date(2024, 6, 10),
        et0_mm=5.0,
        daily_kc=kc_rec,
        weather_source=weather_meta,
        kc_source=rice.source,
        rainfall_mm=2.5,
    )
    assert res.status == CropWaterCalculationStatus.VALID
    assert res.kc_value == pytest.approx(1.05)
    assert res.etc_mm == pytest.approx(5.25)
    assert res.rainfall_mm == pytest.approx(2.5)

    missing_et0 = calculate_daily_etc(
        target_date=date(2024, 6, 10),
        et0_mm=None,
        daily_kc=kc_rec,
        weather_source=weather_meta,
        kc_source=rice.source,
        et0_unavailable_reason="Radiation missing.",
    )
    assert missing_et0.status == CropWaterCalculationStatus.UNAVAILABLE
    assert missing_et0.etc_mm is None
    assert "Radiation missing." in (missing_et0.status_reason or "")

    missing_kc = calculate_daily_kc(rice, date(2024, 6, 10), None)
    unavail_kc = calculate_daily_etc(
        target_date=date(2024, 6, 10),
        et0_mm=5.0,
        daily_kc=missing_kc,
        weather_source=weather_meta,
        kc_source=rice.source,
    )
    assert unavail_kc.status == CropWaterCalculationStatus.UNAVAILABLE
    assert unavail_kc.etc_mm is None
    assert unavail_kc.et0_mm == pytest.approx(5.0)


def test_calculate_daily_etc_rejects_negative_and_non_finite():
    rice = get_crop_profile("rice")
    assert rice is not None
    kc_rec = calculate_daily_kc(rice, date(2024, 6, 1), date(2024, 6, 1))

    with pytest.raises(ValueError, match="negative"):
        calculate_daily_etc(
            target_date=date(2024, 6, 1),
            et0_mm=-0.1,
            daily_kc=kc_rec,
            weather_source=_weather_meta(),
        )
    with pytest.raises(ValueError, match="finite"):
        calculate_daily_etc(
            target_date=date(2024, 6, 1),
            et0_mm=float("nan"),
            daily_kc=kc_rec,
            weather_source=_weather_meta(),
        )


def test_period_crop_water_complete_partial_missing_calendar_and_unsupported():
    maize = get_crop_profile("maize")
    assert maize is not None
    planting = date(2024, 6, 1)

    # Complete period (initial stage Kc = 0.30, ET0 = [4.0, 5.0, 6.0])
    wb_complete = _build_period_balance(planting, [4.0, 5.0, 6.0], [1.0, 0.0, 2.0])
    summary = calculate_period_crop_water(
        water_balance=wb_complete,
        crop_id="maize",
        profile=maize,
        planting_date=planting,
        calculated_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    assert summary.completeness_flag == "COMPLETE"
    assert summary.valid_days == 3
    assert summary.unavailable_days == 0
    assert summary.completeness_pct == pytest.approx(100.0)
    assert summary.total_et0_mm == pytest.approx(15.0)
    assert summary.total_etc_mm == pytest.approx(4.5)
    assert summary.total_rainfall_mm == pytest.approx(3.0)
    assert summary.weather_source.source_type == DataSourceType.REANALYSIS

    # Partial period (day 2 missing ET0)
    wb_partial = _build_period_balance(
        planting,
        [4.0, None, 6.0],
        [1.0, 2.0, 3.0],
        mode=WaterBalanceDataSource.FORECAST,
    )
    partial_summary = calculate_period_crop_water(
        water_balance=wb_partial,
        crop_id="maize",
        profile=maize,
        planting_date=planting,
        calculated_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    assert partial_summary.completeness_flag == "PARTIAL"
    assert partial_summary.valid_days == 2
    assert partial_summary.unavailable_days == 1
    assert partial_summary.total_etc_mm == pytest.approx(3.0)
    assert partial_summary.weather_source.source_type == DataSourceType.FORECAST

    # Missing planting date
    missing_cal = calculate_period_crop_water(
        water_balance=wb_complete,
        crop_id="maize",
        profile=maize,
        planting_date=None,
    )
    assert missing_cal.completeness_flag == "MISSING_CALENDAR"
    assert missing_cal.valid_days == 0
    assert missing_cal.total_etc_mm is None

    # Unsupported crop profile
    unsupported = calculate_period_crop_water(
        water_balance=wb_complete,
        crop_id="sugarcane",
        profile=None,
        planting_date=planting,
        unsupported_reason="Cycle variability precludes single default profile.",
    )
    assert unsupported.completeness_flag == "UNSUPPORTED_CROP"
    assert unsupported.valid_days == 0
    assert unsupported.total_etc_mm is None
    assert "Cycle variability" in (unsupported.status_reason or "")


def test_calculate_daily_etc_date_mismatch_crop_mismatch_and_zero_boundaries():
    rice = get_crop_profile("rice")
    assert rice is not None
    kc_rec = calculate_daily_kc(rice, date(2024, 6, 10), date(2024, 6, 1))
    weather_meta = _weather_meta()

    # Zero ET0 is physically valid (ETc = 0.0)
    zero_et0 = calculate_daily_etc(
        target_date=date(2024, 6, 10),
        et0_mm=0.0,
        daily_kc=kc_rec,
        weather_source=weather_meta,
        crop_id="rice",
        kc_source=rice.source,
    )
    assert zero_et0.status == CropWaterCalculationStatus.VALID
    assert zero_et0.etc_mm == pytest.approx(0.0)

    # Zero Kc is invalid per schema constraint (Kc > 0)
    with pytest.raises(ValidationError):
        DailyCropCoefficient(
            date=date(2024, 6, 10),
            crop_id="rice",
            growth_stage=Fao56GrowthStage.INITIAL,
            day_of_season=10,
            kc_value=0.0,
            determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
            status=CropWaterCalculationStatus.VALID,
        )

    # Date mismatch rejected explicitly
    with pytest.raises(ValueError, match="Date mismatch"):
        calculate_daily_etc(
            target_date=date(2024, 6, 11),
            et0_mm=4.0,
            daily_kc=kc_rec,
            weather_source=weather_meta,
        )

    # Crop mismatch rejected explicitly
    with pytest.raises(ValueError, match="Crop mismatch"):
        calculate_daily_etc(
            target_date=date(2024, 6, 10),
            et0_mm=4.0,
            daily_kc=kc_rec,
            weather_source=weather_meta,
            crop_id="maize",
        )
