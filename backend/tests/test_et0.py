from datetime import date, datetime, timezone
import math
import pytest

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.water_balance import WaterBalanceCalculationStatus
from app.services.water_balance.et0 import (
    actual_vapour_pressure_from_dewpoint,
    actual_vapour_pressure_from_rh_max,
    actual_vapour_pressure_from_rh_mean,
    actual_vapour_pressure_from_rh_min_max,
    atmospheric_pressure_kpa,
    compute_fao56_daily_et0,
    compute_solar_geometry,
    evaluate_daily_et0,
    kmh_to_ms,
    mean_saturation_vapour_pressure_kpa,
    net_radiation_mj_m2_day,
    psychrometric_constant_kpa_c,
    saturation_vapour_pressure_kpa,
    slope_vapour_pressure_curve_kpa_c,
    solar_radiation_from_sunshine_hours,
    wind_speed_at_2m,
)


@pytest.fixture
def sample_source() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="FAO-56 Reference",
        source_type=DataSourceType.OBSERVED,
        retrieved_at=datetime(2024, 7, 6, 12, 0, tzinfo=timezone.utc),
    )


def test_saturation_and_actual_vapour_pressure_methods() -> None:
    # FAO-56 Example 18 values: Tmax=21.5, Tmin=12.3
    assert saturation_vapour_pressure_kpa(21.5) == pytest.approx(2.564, abs=0.002)
    assert saturation_vapour_pressure_kpa(12.3) == pytest.approx(1.431, abs=0.002)
    assert mean_saturation_vapour_pressure_kpa(12.3, 21.5) == pytest.approx(1.997, abs=0.002)

    # Eq. 17: RHmin=63%, RHmax=84%
    ea_17 = actual_vapour_pressure_from_rh_min_max(12.3, 21.5, 63.0, 84.0)
    assert ea_17 == pytest.approx(1.409, abs=0.002)

    # Eq. 18: RHmax only
    ea_18 = actual_vapour_pressure_from_rh_max(12.3, 84.0)
    assert ea_18 == pytest.approx(1.431 * 0.84, abs=0.002)

    # Eq. 19: RHmean
    ea_19 = actual_vapour_pressure_from_rh_mean(12.3, 21.5, 73.5)
    assert ea_19 == pytest.approx(1.997 * 0.735, abs=0.002)

    # Eq. 14: Dewpoint
    ea_dew = actual_vapour_pressure_from_dewpoint(12.0)
    assert ea_dew == pytest.approx(1.402, abs=0.002)


def test_slope_pressure_psychrometric_and_wind_height_conversion() -> None:
    # FAO-56 Example 18: Tmean = 16.9°C, z = 100 m, u10 = 10 km/h
    assert slope_vapour_pressure_curve_kpa_c(16.9) == pytest.approx(0.122, abs=0.001)
    assert atmospheric_pressure_kpa(100.0) == pytest.approx(100.1, abs=0.1)
    assert psychrometric_constant_kpa_c(100.0) == pytest.approx(0.0666, abs=0.0002)

    u10_ms = kmh_to_ms(10.0)
    assert u10_ms == pytest.approx(2.7778, abs=1e-4)
    assert wind_speed_at_2m(u10_ms, 10.0) == pytest.approx(2.078, abs=0.002)
    assert wind_speed_at_2m(2.5, 2.0) == pytest.approx(2.5, abs=1e-9)


def test_solar_geometry_and_net_radiation_against_fao56_examples() -> None:
    # FAO-56 Example 8: Sept 3 (J=246), 20°S
    geom_ex8 = compute_solar_geometry(date(1998, 9, 3), -20.0, 0.0)
    assert geom_ex8.day_of_year == 246
    assert geom_ex8.inverse_relative_distance_earth_sun == pytest.approx(0.985, abs=0.002)
    assert geom_ex8.sunset_hour_angle_rad == pytest.approx(1.527, abs=0.002)

    # FAO-56 Example 18: July 6 (J=187), Uccle 50.8°N, 100 m, n=9.25 h
    geom_18 = compute_solar_geometry(date(1998, 7, 6), 50.8, 100.0)
    assert geom_18.day_of_year == 187
    assert geom_18.extraterrestrial_radiation_mj_m2_day == pytest.approx(41.09, abs=0.05)
    assert geom_18.daylight_hours == pytest.approx(16.1, abs=0.05)
    assert geom_18.clear_sky_radiation_mj_m2_day == pytest.approx(30.90, abs=0.05)

    rs = solar_radiation_from_sunshine_hours(
        9.25,
        geom_18.daylight_hours,
        geom_18.extraterrestrial_radiation_mj_m2_day,
    )
    assert rs == pytest.approx(22.07, abs=0.05)

    ea = actual_vapour_pressure_from_rh_min_max(12.3, 21.5, 63.0, 84.0)
    rns, rnl, rn = net_radiation_mj_m2_day(
        solar_radiation_mj_m2=rs,
        clear_sky_radiation_mj_m2_day=geom_18.clear_sky_radiation_mj_m2_day,
        temp_min_c=12.3,
        temp_max_c=21.5,
        actual_vapour_pressure_kpa=ea,
    )
    assert rns == pytest.approx(17.00, abs=0.05)
    assert rnl == pytest.approx(3.71, abs=0.05)
    assert rn == pytest.approx(13.28, abs=0.05)


def test_fao56_example18_penman_monteith_published_reference(
    sample_source: DataSourceMetadata,
) -> None:
    """Verify full FAO-56 Paper 56 Example 18 (Uccle, Brussels: ET0 = 3.88 ≈ 3.9 mm/day)."""
    comp, _ = compute_fao56_daily_et0(
        target_date=date(1998, 7, 6),
        latitude_deg=50.8,
        elevation_m=100.0,
        temp_min_c=12.3,
        temp_max_c=21.5,
        wind_speed_ms=kmh_to_ms(10.0),
        wind_measurement_height_m=10.0,
        rh_min_pct=63.0,
        rh_max_pct=84.0,
        sunshine_hours=9.25,
    )
    assert comp.et0_mm_day == pytest.approx(3.88, abs=0.01)

    res = evaluate_daily_et0(
        target_date=date(1998, 7, 6),
        latitude_deg=50.8,
        elevation_m=100.0,
        temp_min_c=12.3,
        temp_max_c=21.5,
        wind_speed_ms=kmh_to_ms(10.0),
        wind_measurement_height_m=10.0,
        rh_min_pct=63.0,
        rh_max_pct=84.0,
        sunshine_hours=9.25,
        source=sample_source,
    )
    assert res.status == WaterBalanceCalculationStatus.VALID
    assert res.et0_mm == pytest.approx(3.88, abs=0.01)
    assert res.input_completeness.is_complete is True
    assert res.wind_height_m == 10.0


def test_evaluate_daily_et0_with_direct_shortwave_radiation_and_rhmean(
    sample_source: DataSourceMetadata,
) -> None:
    res = evaluate_daily_et0(
        target_date=date(2024, 3, 15),
        latitude_deg=10.7867,
        elevation_m=59.0,
        temp_min_c=24.0,
        temp_max_c=35.0,
        wind_speed_ms=kmh_to_ms(11.0),
        wind_measurement_height_m=10.0,
        rh_mean_pct=62.0,
        solar_radiation_mj_m2=23.5,
        source=sample_source,
    )
    assert res.status == WaterBalanceCalculationStatus.VALID
    assert res.et0_mm is not None and res.et0_mm > 0.0
    assert res.humidity_method == "FAO-56 Eq. 19 (RHmean)"
    assert any("RHmean" in note for note in res.data_quality_notes)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"temp_min_c": 30.0, "temp_max_c": 20.0},
        {"temp_min_c": -100.0, "temp_max_c": 20.0},
        {"temp_min_c": 20.0, "temp_max_c": 75.0},
        {"rh_min_pct": -1.0, "rh_max_pct": 80.0},
        {"rh_min_pct": 50.0, "rh_max_pct": 105.0},
        {"rh_min_pct": 85.0, "rh_max_pct": 60.0},
        {"wind_speed_ms": -0.5},
        {"wind_measurement_height_m": 0.1},
        {"elevation_m": -600.0},
        {"elevation_m": 10000.0},
        {"latitude_deg": 95.0},
        {"solar_radiation_mj_m2": -1.0},
        {"sunshine_hours": None, "solar_radiation_mj_m2": None},
    ],
)
def test_invalid_physical_inputs_rejected_in_engine(kwargs: dict) -> None:
    base = {
        "target_date": date(2024, 5, 1),
        "latitude_deg": 10.7867,
        "elevation_m": 59.0,
        "temp_min_c": 23.0,
        "temp_max_c": 34.0,
        "wind_speed_ms": 2.5,
        "wind_measurement_height_m": 10.0,
        "rh_min_pct": 45.0,
        "rh_max_pct": 85.0,
        "solar_radiation_mj_m2": 22.0,
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        compute_fao56_daily_et0(**base)


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), True])
def test_non_finite_and_boolean_values_rejected(bad_val: float) -> None:
    with pytest.raises(ValueError):
        saturation_vapour_pressure_kpa(bad_val)
    with pytest.raises(ValueError):
        kmh_to_ms(bad_val)
    with pytest.raises(ValueError):
        atmospheric_pressure_kpa(bad_val)
    with pytest.raises(ValueError):
        wind_speed_at_2m(bad_val, 10.0)


def test_missing_inputs_return_explicit_unavailable_never_fabricated(
    sample_source: DataSourceMetadata,
) -> None:
    # Missing solar radiation, elevation, and humidity -> UNAVAILABLE, et0_mm=None
    res = evaluate_daily_et0(
        target_date=date(2024, 1, 15),
        latitude_deg=10.7867,
        elevation_m=None,
        temp_min_c=21.0,
        temp_max_c=31.0,
        wind_speed_ms=2.0,
        wind_measurement_height_m=10.0,
        rh_min_pct=None,
        rh_max_pct=None,
        rh_mean_pct=None,
        solar_radiation_mj_m2=None,
        source=sample_source,
    )
    assert res.status == WaterBalanceCalculationStatus.UNAVAILABLE
    assert res.et0_mm is None
    assert res.input_completeness.is_complete is False
    assert res.input_completeness.has_elevation is False
    assert res.input_completeness.has_humidity is False
    assert res.input_completeness.has_solar_radiation is False
    assert len(res.input_completeness.missing_inputs) >= 3

    # Also test physically invalid input inside evaluate_daily_et0 -> UNAVAILABLE cleanly
    bad_temp = evaluate_daily_et0(
        target_date=date(2024, 1, 15),
        latitude_deg=10.7867,
        elevation_m=59.0,
        temp_min_c=35.0,  # inverted Tmin > Tmax
        temp_max_c=20.0,
        wind_speed_ms=2.0,
        wind_measurement_height_m=10.0,
        rh_mean_pct=65.0,
        solar_radiation_mj_m2=18.0,
        source=sample_source,
    )
    assert bad_temp.status == WaterBalanceCalculationStatus.UNAVAILABLE
    assert bad_temp.et0_mm is None
