from datetime import date, datetime, timezone
import pytest
from pydantic import ValidationError

from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyEt0Result,
    DailyRainfallBalance,
    Et0InputCompleteness,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.services.water_balance.rainfall_balance import (
    DailyRainfallRecord,
    calculate_period_rainfall_balance,
    compute_daily_balance_record,
)


@pytest.fixture
def sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=59.0),
    )


@pytest.fixture
def sample_source() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=DataSourceType.REANALYSIS,
        retrieved_at=datetime(2024, 2, 1, 0, 0, tzinfo=timezone.utc),
    )


def _valid_et0(target_date: date, et0_mm: float, source: DataSourceMetadata) -> DailyEt0Result:
    return DailyEt0Result(
        date=target_date,
        et0_mm=et0_mm,
        humidity_method="FAO-56 Eq. 17",
        wind_height_m=10.0,
        status=WaterBalanceCalculationStatus.VALID,
        input_completeness=Et0InputCompleteness(
            has_temperature_range=True,
            has_humidity=True,
            has_wind_speed=True,
            has_solar_radiation=True,
            has_elevation=True,
            missing_inputs=[],
        ),
        source=source,
    )


def _unavailable_et0(target_date: date, source: DataSourceMetadata) -> DailyEt0Result:
    return DailyEt0Result(
        date=target_date,
        et0_mm=None,
        status=WaterBalanceCalculationStatus.UNAVAILABLE,
        input_completeness=Et0InputCompleteness(
            has_temperature_range=True,
            has_humidity=False,
            has_wind_speed=True,
            has_solar_radiation=True,
            has_elevation=True,
            missing_inputs=["humidity"],
        ),
        data_quality_notes=["Missing humidity input"],
        source=source,
    )


def test_daily_positive_negative_and_zero_balance(sample_source: DataSourceMetadata) -> None:
    d = date(2024, 1, 1)

    pos = compute_daily_balance_record(
        target_date=d, rainfall_mm=12.5, et0_result=_valid_et0(d, 4.2, sample_source)
    )
    assert pos.status == WaterBalanceCalculationStatus.VALID
    assert pos.rainfall_minus_et0_mm == pytest.approx(8.3)

    neg = compute_daily_balance_record(
        target_date=d, rainfall_mm=1.0, et0_result=_valid_et0(d, 5.4, sample_source)
    )
    assert neg.status == WaterBalanceCalculationStatus.VALID
    assert neg.rainfall_minus_et0_mm == pytest.approx(-4.4)

    zero = compute_daily_balance_record(
        target_date=d, rainfall_mm=4.5, et0_result=_valid_et0(d, 4.5, sample_source)
    )
    assert zero.status == WaterBalanceCalculationStatus.VALID
    assert zero.rainfall_minus_et0_mm == pytest.approx(0.0)


def test_missing_rainfall_and_missing_et0_never_substituted_with_zero(
    sample_source: DataSourceMetadata,
) -> None:
    d = date(2024, 1, 2)

    no_rain = compute_daily_balance_record(
        target_date=d, rainfall_mm=None, et0_result=_valid_et0(d, 4.0, sample_source)
    )
    assert no_rain.status == WaterBalanceCalculationStatus.UNAVAILABLE
    assert no_rain.rainfall_mm is None
    assert no_rain.et0_mm == pytest.approx(4.0)
    assert no_rain.rainfall_minus_et0_mm is None

    no_et0 = compute_daily_balance_record(
        target_date=d, rainfall_mm=10.0, et0_result=_unavailable_et0(d, sample_source)
    )
    assert no_et0.status == WaterBalanceCalculationStatus.UNAVAILABLE
    assert no_et0.rainfall_mm == pytest.approx(10.0)
    assert no_et0.et0_mm is None
    assert no_et0.rainfall_minus_et0_mm is None


def test_complete_period_cumulative_balance(
    sample_location: LocationReference,
    sample_source: DataSourceMetadata,
) -> None:
    d1, d2, d3 = date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)
    rain = [
        DailyRainfallRecord(date=d1, rainfall_mm=10.0),
        DailyRainfallRecord(date=d2, rainfall_mm=0.0),
        DailyRainfallRecord(date=d3, rainfall_mm=4.0),
    ]
    et0s = [
        _valid_et0(d1, 3.5, sample_source),
        _valid_et0(d2, 4.5, sample_source),
        _valid_et0(d3, 4.0, sample_source),
    ]

    summary = calculate_period_rainfall_balance(
        assessment_id="wb-test-complete",
        location=sample_location,
        data_source_mode=WaterBalanceDataSource.HISTORICAL,
        start_date=d1,
        end_date=d3,
        rainfall_records=rain,
        et0_results=et0s,
        source=sample_source,
    )

    assert summary.total_days == 3
    assert summary.valid_days == 3
    assert summary.missing_days == 0
    assert summary.completeness_pct == 100.0
    assert summary.is_complete is True
    assert summary.total_rainfall_mm == pytest.approx(14.0)
    assert summary.total_et0_mm == pytest.approx(12.0)
    assert summary.cumulative_balance_mm == pytest.approx(2.0)


def test_incomplete_period_and_empty_period_handling(
    sample_location: LocationReference,
    sample_source: DataSourceMetadata,
) -> None:
    d1, d2, d3, d4 = (
        date(2024, 1, 1),
        date(2024, 1, 2),
        date(2024, 1, 3),
        date(2024, 1, 4),
    )
    # Only d1 and d2 complete; d3 unavailable ET0; d4 omitted completely
    rain = [
        DailyRainfallRecord(date=d1, rainfall_mm=8.0),
        DailyRainfallRecord(date=d2, rainfall_mm=2.0),
        DailyRainfallRecord(date=d3, rainfall_mm=5.0),
    ]
    et0s = [
        _valid_et0(d1, 4.0, sample_source),
        _valid_et0(d2, 5.0, sample_source),
        _unavailable_et0(d3, sample_source),
    ]

    partial = calculate_period_rainfall_balance(
        assessment_id="wb-test-partial",
        location=sample_location,
        data_source_mode=WaterBalanceDataSource.HISTORICAL,
        start_date=d1,
        end_date=d4,
        rainfall_records=rain,
        et0_results=et0s,
        source=sample_source,
    )
    assert partial.total_days == 4
    assert partial.valid_days == 2
    assert partial.missing_days == 2
    assert partial.completeness_pct == 50.0
    assert partial.is_complete is False
    assert partial.total_rainfall_mm == pytest.approx(10.0)  # excludes d3's 5.0 mm
    assert partial.total_et0_mm == pytest.approx(9.0)
    assert partial.cumulative_balance_mm == pytest.approx(1.0)
    assert any("Incomplete period" in note for note in partial.data_quality_notes)

    # All missing -> zero valid days, None totals
    empty = calculate_period_rainfall_balance(
        assessment_id="wb-test-empty",
        location=sample_location,
        data_source_mode=WaterBalanceDataSource.HISTORICAL,
        start_date=d1,
        end_date=d2,
        rainfall_records=[],
        et0_results=[],
        source=sample_source,
    )
    assert empty.valid_days == 0
    assert empty.missing_days == 2
    assert empty.completeness_pct == 0.0
    assert empty.is_complete is False
    assert empty.total_rainfall_mm is None
    assert empty.total_et0_mm is None
    assert empty.cumulative_balance_mm is None


def test_duplicate_dates_out_of_window_and_invalid_values_rejected(
    sample_location: LocationReference,
    sample_source: DataSourceMetadata,
) -> None:
    d1, d2 = date(2024, 1, 1), date(2024, 1, 2)

    # Duplicate rainfall date
    with pytest.raises(ValueError, match="Duplicate rainfall record"):
        calculate_period_rainfall_balance(
            assessment_id="wb-dup-rain",
            location=sample_location,
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            start_date=d1,
            end_date=d2,
            rainfall_records=[
                DailyRainfallRecord(date=d1, rainfall_mm=1.0),
                DailyRainfallRecord(date=d1, rainfall_mm=2.0),
            ],
            et0_results=[],
            source=sample_source,
        )

    # Duplicate ET0 date
    with pytest.raises(ValueError, match="Duplicate ET0 result"):
        calculate_period_rainfall_balance(
            assessment_id="wb-dup-et0",
            location=sample_location,
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            start_date=d1,
            end_date=d2,
            rainfall_records=[],
            et0_results=[
                _valid_et0(d1, 3.0, sample_source),
                _valid_et0(d1, 4.0, sample_source),
            ],
            source=sample_source,
        )

    # Out-of-range record date
    with pytest.raises(ValueError, match="outside requested period"):
        calculate_period_rainfall_balance(
            assessment_id="wb-oob",
            location=sample_location,
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            start_date=d1,
            end_date=d2,
            rainfall_records=[DailyRainfallRecord(date=date(2024, 1, 5), rainfall_mm=1.0)],
            et0_results=[],
            source=sample_source,
        )

    # Invalid numeric values rejected
    for bad_rain in (-1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            compute_daily_balance_record(
                target_date=d1,
                rainfall_mm=bad_rain,
                et0_result=_valid_et0(d1, 3.0, sample_source),
            )

    # Schema rejects inconsistent balance
    with pytest.raises(ValidationError):
        DailyRainfallBalance(
            date=d1,
            rainfall_mm=5.0,
            et0_mm=3.0,
            rainfall_minus_et0_mm=10.0,
            status=WaterBalanceCalculationStatus.VALID,
        )
