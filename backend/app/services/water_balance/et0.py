"""Daily FAO-56 Penman-Monteith reference evapotranspiration (ET0) calculation engine.

Scientific Reference:
    Allen, R.G., Pereira, L.S., Raes, D., Smith, M. (1998).
    Crop evapotranspiration - Guidelines for computing crop water requirements.
    FAO Irrigation and Drainage Paper No. 56, Rome.
    https://www.fao.org/4/X0490E/X0490E00.htm

All intermediate steps maintain full IEEE-754 double precision without rounding.
Presentation rounding occurs only when constructing the output `DailyEt0Result`.
"""

from dataclasses import dataclass
from datetime import date as dt_date
import math
from typing import Any, List, Optional, Tuple

from app.schemas.common import DataSourceMetadata
from app.schemas.water_balance import (
    DailyEt0Result,
    Et0InputCompleteness,
    WaterBalanceCalculationStatus,
)


# FAO-56 physical and empirical constants
SOLAR_CONSTANT_MJ_M2_MIN: float = 0.0820  # Eq. 21: Gsc [MJ m-2 min-1]
STEFAN_BOLTZMANN_MJ_K4_M2_DAY: float = 4.903e-9  # Eq. 39: sigma [MJ K-4 m-2 day-1]
KELVIN_OFFSET_RADIATION: float = 273.16  # Eq. 39: absolute temperature conversion [K]
KELVIN_OFFSET_AERO: float = 273.0  # Eq. 6: aerodynamic denominator term [K]
GRASS_REFERENCE_ALBEDO: float = 0.23  # Eq. 38: alpha for hypothetical grass reference
PSYCHROMETRIC_COEFF_KPA_C: float = 0.000665  # Eq. 8: cp / (epsilon * lambda)
ANGSTROM_AS: float = 0.25  # Eq. 35: regression constant for overcast skies
ANGSTROM_BS: float = 0.50  # Eq. 35: fraction of extraterrestrial radiation on clear days
DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY: float = 0.0  # Eq. 42: daily G approximated as zero

MIN_METEOROLOGICAL_TEMP_C: float = -90.0
MAX_METEOROLOGICAL_TEMP_C: float = 65.0
MIN_ELEVATION_M: float = -450.0  # Dead Sea basin lower bound
MAX_ELEVATION_M: float = 9000.0  # Mount Everest upper bound
ET0_PRESENTATION_DECIMALS: int = 4


def _require_finite_float(value: Any, name: str) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a numeric value.")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value}.")
    return numeric


def _require_temperature_c(value: Any, name: str) -> float:
    temp = _require_finite_float(value, name)
    if temp < MIN_METEOROLOGICAL_TEMP_C or temp > MAX_METEOROLOGICAL_TEMP_C:
        raise ValueError(
            f"{name} ({temp} °C) is outside physically plausible surface air bounds "
            f"[{MIN_METEOROLOGICAL_TEMP_C}, {MAX_METEOROLOGICAL_TEMP_C}] °C."
        )
    return temp


def kmh_to_ms(wind_speed_kmh: float) -> float:
    """Convert wind speed from km/h to m/s."""
    speed = _require_finite_float(wind_speed_kmh, "wind_speed_kmh")
    if speed < 0.0:
        raise ValueError(f"wind_speed_kmh cannot be negative, got {speed}.")
    return speed / 3.6


def mean_daily_temperature_c(temp_min_c: float, temp_max_c: float) -> float:
    """Compute daily mean air temperature Tmean = (Tmax + Tmin) / 2 (FAO-56 Eq. 9)."""
    t_min = _require_temperature_c(temp_min_c, "temp_min_c")
    t_max = _require_temperature_c(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min} °C) cannot exceed temp_max_c ({t_max} °C).")
    return (t_max + t_min) / 2.0


def saturation_vapour_pressure_kpa(temperature_c: float) -> float:
    """Compute saturation vapour pressure e°(T) in kPa (FAO-56 Eq. 11)."""
    temp = _require_temperature_c(temperature_c, "temperature_c")
    return 0.6108 * math.exp((17.27 * temp) / (temp + 237.3))


def mean_saturation_vapour_pressure_kpa(temp_min_c: float, temp_max_c: float) -> float:
    """Compute mean daily saturation vapour pressure es = [e°(Tmax) + e°(Tmin)] / 2 (FAO-56 Eq. 12)."""
    t_min = _require_temperature_c(temp_min_c, "temp_min_c")
    t_max = _require_temperature_c(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min} °C) cannot exceed temp_max_c ({t_max} °C).")
    return (saturation_vapour_pressure_kpa(t_max) + saturation_vapour_pressure_kpa(t_min)) / 2.0


def _validate_humidity_pct(value: Any, name: str) -> float:
    rh = _require_finite_float(value, name)
    if rh < 0.0 or rh > 100.0:
        raise ValueError(f"{name} ({rh}%) must be within [0, 100]%.")
    return rh


def actual_vapour_pressure_kpa(
    *,
    temp_min_c: float,
    temp_max_c: float,
    rh_min_pct: Optional[float] = None,
    rh_max_pct: Optional[float] = None,
    rh_mean_pct: Optional[float] = None,
    dewpoint_c: Optional[float] = None,
) -> Tuple[float, str]:
    """Derive actual vapour pressure ea (kPa) and method identifier per FAO-56 Box 11.

    Priority follows FAO-56 accuracy recommendations:
    1. RHmin and RHmax (Eq. 17)
    2. Dewpoint temperature Tdew (Eq. 14)
    3. RHmax alone (Eq. 18)
    4. RHmean alone (Eq. 19)
    """
    t_min = _require_temperature_c(temp_min_c, "temp_min_c")
    t_max = _require_temperature_c(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min} °C) cannot exceed temp_max_c ({t_max} °C).")

    if rh_min_pct is not None and rh_max_pct is not None:
        rh_min = _validate_humidity_pct(rh_min_pct, "rh_min_pct")
        rh_max = _validate_humidity_pct(rh_max_pct, "rh_max_pct")
        if rh_min > rh_max:
            raise ValueError(f"rh_min_pct ({rh_min}%) cannot exceed rh_max_pct ({rh_max}%).")
        ea = (
            saturation_vapour_pressure_kpa(t_min) * (rh_max / 100.0)
            + saturation_vapour_pressure_kpa(t_max) * (rh_min / 100.0)
        ) / 2.0
        return ea, "FAO-56 Eq. 17 (RHmin and RHmax)"

    if dewpoint_c is not None:
        t_dew = _require_temperature_c(dewpoint_c, "dewpoint_c")
        return saturation_vapour_pressure_kpa(t_dew), "FAO-56 Eq. 14 (Dewpoint temperature)"

    if rh_max_pct is not None:
        rh_max = _validate_humidity_pct(rh_max_pct, "rh_max_pct")
        ea = saturation_vapour_pressure_kpa(t_min) * (rh_max / 100.0)
        return ea, "FAO-56 Eq. 18 (RHmax)"

    if rh_mean_pct is not None:
        rh_mean = _validate_humidity_pct(rh_mean_pct, "rh_mean_pct")
        es = mean_saturation_vapour_pressure_kpa(t_min, t_max)
        return es * (rh_mean / 100.0), "FAO-56 Eq. 19 (RHmean)"

    raise ValueError(
        "Missing humidity input: require (rh_min_pct and rh_max_pct), dewpoint_c, rh_max_pct, or rh_mean_pct."
    )


def saturation_vapour_pressure_slope_kpa_c(mean_temp_c: float) -> float:
    """Compute slope of saturation vapour pressure curve Delta [kPa/°C] (FAO-56 Eq. 13)."""
    t_mean = _require_temperature_c(mean_temp_c, "mean_temp_c")
    denom = t_mean + 237.3
    return (4098.0 * saturation_vapour_pressure_kpa(t_mean)) / (denom * denom)


def atmospheric_pressure_kpa(elevation_m: float) -> float:
    """Compute atmospheric pressure P [kPa] from elevation z [m] (FAO-56 Eq. 7)."""
    z = _require_finite_float(elevation_m, "elevation_m")
    if z < MIN_ELEVATION_M or z > MAX_ELEVATION_M:
        raise ValueError(
            f"elevation_m ({z} m) is outside valid terrestrial bounds [{MIN_ELEVATION_M}, {MAX_ELEVATION_M}] m."
        )
    return 101.3 * (((293.0 - 0.0065 * z) / 293.0) ** 5.26)


def psychrometric_constant_kpa_c(pressure_kpa: float) -> float:
    """Compute psychrometric constant gamma [kPa/°C] from pressure P [kPa] (FAO-56 Eq. 8)."""
    p = _require_finite_float(pressure_kpa, "pressure_kpa")
    if p <= 0.0:
        raise ValueError(f"pressure_kpa must be positive, got {p}.")
    return PSYCHROMETRIC_COEFF_KPA_C * p


def wind_speed_at_2m_ms(wind_speed_ms: float, measurement_height_m: float) -> float:
    """Adjust wind speed measured at known height z [m] to 2 m height u2 [m/s] (FAO-56 Eq. 47)."""
    uz = _require_finite_float(wind_speed_ms, "wind_speed_ms")
    z = _require_finite_float(measurement_height_m, "measurement_height_m")
    if uz < 0.0:
        raise ValueError(f"wind_speed_ms cannot be negative, got {uz}.")
    if z <= 0.0:
        raise ValueError(f"measurement_height_m must be positive, got {z}.")
    if math.isclose(z, 2.0, rel_tol=0.0, abs_tol=1e-9):
        return uz
    log_arg = 67.8 * z - 5.42
    if log_arg <= 1.0:
        raise ValueError(
            f"measurement_height_m ({z} m) is too low for FAO-56 Eq. 47 logarithmic wind profile."
        )
    return uz * (4.87 / math.log(log_arg))


def day_of_year(target_date: dt_date) -> int:
    """Return Julian day number J in [1, 366] for a calendar date."""
    if not isinstance(target_date, dt_date):
        raise ValueError("target_date must be a datetime.date instance.")
    return target_date.timetuple().tm_yday


def inverse_relative_distance_earth_sun(julian_day: int) -> float:
    """Compute inverse relative distance Earth-Sun dr (FAO-56 Eq. 23)."""
    if isinstance(julian_day, bool) or not isinstance(julian_day, int) or not (1 <= julian_day <= 366):
        raise ValueError(f"julian_day must be an integer in [1, 366], got {julian_day}.")
    return 1.0 + 0.033 * math.cos((2.0 * math.pi * julian_day) / 365.0)


def solar_declination_rad(julian_day: int) -> float:
    """Compute solar declination delta [rad] (FAO-56 Eq. 24)."""
    if isinstance(julian_day, bool) or not isinstance(julian_day, int) or not (1 <= julian_day <= 366):
        raise ValueError(f"julian_day must be an integer in [1, 366], got {julian_day}.")
    return 0.409 * math.sin(((2.0 * math.pi * julian_day) / 365.0) - 1.39)


def sunset_hour_angle_rad(latitude_deg: float, declination_rad: float) -> float:
    """Compute sunset hour angle omega_s [rad] (FAO-56 Eq. 25)."""
    lat_deg = _require_finite_float(latitude_deg, "latitude_deg")
    if lat_deg < -90.0 or lat_deg > 90.0:
        raise ValueError(f"latitude_deg ({lat_deg}) must be within [-90, 90].")
    decl = _require_finite_float(declination_rad, "declination_rad")

    lat_rad = math.radians(lat_deg)
    # Clamp product at extreme polar latitudes so arccos stays within [-1, 1]
    cos_omega = -math.tan(lat_rad) * math.tan(decl)
    cos_omega_clamped = max(-1.0, min(1.0, cos_omega))
    return math.acos(cos_omega_clamped)


def extraterrestrial_radiation_mj_m2_day(latitude_deg: float, julian_day: int) -> float:
    """Compute daily extraterrestrial radiation Ra [MJ m-2 day-1] (FAO-56 Eq. 21)."""
    lat_deg = _require_finite_float(latitude_deg, "latitude_deg")
    if lat_deg < -90.0 or lat_deg > 90.0:
        raise ValueError(f"latitude_deg ({lat_deg}) must be within [-90, 90].")

    lat_rad = math.radians(lat_deg)
    dr = inverse_relative_distance_earth_sun(julian_day)
    decl = solar_declination_rad(julian_day)
    omega_s = sunset_hour_angle_rad(lat_deg, decl)

    ra = (
        ((24.0 * 60.0) / math.pi)
        * SOLAR_CONSTANT_MJ_M2_MIN
        * dr
        * (
            omega_s * math.sin(lat_rad) * math.sin(decl)
            + math.cos(lat_rad) * math.cos(decl) * math.sin(omega_s)
        )
    )
    return max(0.0, ra)


def daylight_hours(sunset_angle_rad: float) -> float:
    """Compute maximum possible sunshine duration N [hours] (FAO-56 Eq. 34)."""
    omega_s = _require_finite_float(sunset_angle_rad, "sunset_angle_rad")
    if omega_s < 0.0 or omega_s > math.pi:
        raise ValueError(f"sunset_angle_rad ({omega_s}) must be within [0, pi].")
    return (24.0 / math.pi) * omega_s


def solar_radiation_from_sunshine_mj_m2_day(
    sunshine_hours: float,
    ra_mj_m2_day: float,
    max_daylight_hours: float,
    *,
    a_s: float = ANGSTROM_AS,
    b_s: float = ANGSTROM_BS,
) -> float:
    """Estimate daily incoming solar radiation Rs [MJ m-2 day-1] via Angstrom formula (FAO-56 Eq. 35)."""
    n = _require_finite_float(sunshine_hours, "sunshine_hours")
    ra = _require_finite_float(ra_mj_m2_day, "ra_mj_m2_day")
    n_max = _require_finite_float(max_daylight_hours, "max_daylight_hours")
    if n < 0.0 or n > 24.0:
        raise ValueError(f"sunshine_hours ({n}) must be within [0, 24].")
    if ra < 0.0:
        raise ValueError(f"ra_mj_m2_day ({ra}) cannot be negative.")
    if n_max <= 0.0:
        if n > 0.0:
            raise ValueError("Cannot have positive sunshine_hours during polar night (N=0).")
        return 0.0
    if n > n_max + 0.05:
        raise ValueError(
            f"sunshine_hours ({n}) exceeds maximum daylight hours ({n_max:.3f})."
        )
    n_clamped = min(n, n_max)
    return (a_s + b_s * (n_clamped / n_max)) * ra


def clear_sky_radiation_mj_m2_day(elevation_m: float, ra_mj_m2_day: float) -> float:
    """Compute clear-sky solar radiation Rso [MJ m-2 day-1] (FAO-56 Eq. 37)."""
    z = _require_finite_float(elevation_m, "elevation_m")
    if z < MIN_ELEVATION_M or z > MAX_ELEVATION_M:
        raise ValueError(
            f"elevation_m ({z} m) is outside valid terrestrial bounds [{MIN_ELEVATION_M}, {MAX_ELEVATION_M}] m."
        )
    ra = _require_finite_float(ra_mj_m2_day, "ra_mj_m2_day")
    if ra < 0.0:
        raise ValueError(f"ra_mj_m2_day ({ra}) cannot be negative.")
    return (0.75 + 2.0e-5 * z) * ra


def net_shortwave_radiation_mj_m2_day(
    solar_radiation_mj_m2_day: float,
    albedo: float = GRASS_REFERENCE_ALBEDO,
) -> float:
    """Compute net shortwave radiation Rns = (1 - albedo) * Rs (FAO-56 Eq. 38)."""
    rs = _require_finite_float(solar_radiation_mj_m2_day, "solar_radiation_mj_m2_day")
    if rs < 0.0:
        raise ValueError(f"solar_radiation_mj_m2_day ({rs}) cannot be negative.")
    return (1.0 - albedo) * rs


def net_longwave_radiation_mj_m2_day(
    *,
    temp_min_c: float,
    temp_max_c: float,
    actual_vapour_pressure_kpa: float,
    solar_radiation_mj_m2_day: float,
    clear_sky_radiation_mj_m2_day_val: float,
) -> float:
    """Compute net outgoing longwave radiation Rnl [MJ m-2 day-1] (FAO-56 Eq. 39)."""
    t_min = _require_temperature_c(temp_min_c, "temp_min_c")
    t_max = _require_temperature_c(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min} °C) cannot exceed temp_max_c ({t_max} °C).")

    ea = _require_finite_float(actual_vapour_pressure_kpa, "actual_vapour_pressure_kpa")
    if ea < 0.0:
        raise ValueError(f"actual_vapour_pressure_kpa ({ea}) cannot be negative.")

    rs = _require_finite_float(solar_radiation_mj_m2_day, "solar_radiation_mj_m2_day")
    rso = _require_finite_float(clear_sky_radiation_mj_m2_day_val, "clear_sky_radiation_mj_m2_day")
    if rs < 0.0 or rso < 0.0:
        raise ValueError("Solar and clear-sky radiation values must be non-negative.")

    t_max_k = t_max + KELVIN_OFFSET_RADIATION
    t_min_k = t_min + KELVIN_OFFSET_RADIATION
    mean_t4 = ((t_max_k ** 4) + (t_min_k ** 4)) / 2.0

    vapour_term = 0.34 - 0.14 * math.sqrt(ea)

    if rso > 0.0:
        # FAO-56 Eq. 39 caps relative shortwave radiation Rs/Rso at 1.0
        rel_rs = min(rs / rso, 1.0)
    else:
        # Polar night edge case when Rso == 0: fallback clear-sky ratio 0.50 (conservative)
        rel_rs = 0.50 if rs == 0.0 else 1.0

    cloud_term = 1.35 * rel_rs - 0.35

    return STEFAN_BOLTZMANN_MJ_K4_M2_DAY * mean_t4 * vapour_term * cloud_term


def net_radiation_mj_m2_day(
    *,
    target_date: dt_date,
    latitude_deg: float,
    elevation_m: float,
    temp_min_c: float,
    temp_max_c: float,
    actual_vapour_pressure_kpa: float,
    solar_radiation_mj_m2_day: Optional[float] = None,
    sunshine_hours: Optional[float] = None,
) -> Tuple[float, str]:
    """Compute daily net radiation Rn = Rns - Rnl [MJ m-2 day-1] (FAO-56 Eq. 40)."""
    j = day_of_year(target_date)
    ra = extraterrestrial_radiation_mj_m2_day(latitude_deg, j)
    decl = solar_declination_rad(j)
    omega_s = sunset_hour_angle_rad(latitude_deg, decl)
    rso = clear_sky_radiation_mj_m2_day(elevation_m, ra)

    if solar_radiation_mj_m2_day is not None:
        rs = _require_finite_float(solar_radiation_mj_m2_day, "solar_radiation_mj_m2_day")
        if rs < 0.0:
            raise ValueError(f"solar_radiation_mj_m2_day ({rs}) cannot be negative.")
        radiation_method = "Measured/Modelled shortwave solar radiation (Rs)"
    elif sunshine_hours is not None:
        n_max = daylight_hours(omega_s)
        rs = solar_radiation_from_sunshine_mj_m2_day(sunshine_hours, ra, n_max)
        radiation_method = "FAO-56 Eq. 35 (Angstrom sunshine duration)"
    else:
        raise ValueError(
            "Missing radiation input: require either solar_radiation_mj_m2_day (Rs) or sunshine_hours."
        )

    rns = net_shortwave_radiation_mj_m2_day(rs)
    rnl = net_longwave_radiation_mj_m2_day(
        temp_min_c=temp_min_c,
        temp_max_c=temp_max_c,
        actual_vapour_pressure_kpa=actual_vapour_pressure_kpa,
        solar_radiation_mj_m2_day=rs,
        clear_sky_radiation_mj_m2_day_val=rso,
    )
    return rns - rnl, radiation_method


def penman_monteith_daily_et0(
    *,
    mean_temp_c: float,
    net_radiation_mj_m2: float,
    soil_heat_flux_mj_m2: float = DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY,
    wind_2m_ms: float,
    es_kpa: float,
    ea_kpa: float,
    delta_kpa_c: float,
    gamma_kpa_c: float,
) -> float:
    """Evaluate the daily FAO-56 Penman-Monteith equation (FAO-56 Eq. 6) in mm/day."""
    t = _require_temperature_c(mean_temp_c, "mean_temp_c")
    rn = _require_finite_float(net_radiation_mj_m2, "net_radiation_mj_m2")
    g = _require_finite_float(soil_heat_flux_mj_m2, "soil_heat_flux_mj_m2")
    u2 = _require_finite_float(wind_2m_ms, "wind_2m_ms")
    es = _require_finite_float(es_kpa, "es_kpa")
    ea = _require_finite_float(ea_kpa, "ea_kpa")
    delta = _require_finite_float(delta_kpa_c, "delta_kpa_c")
    gamma = _require_finite_float(gamma_kpa_c, "gamma_kpa_c")

    if u2 < 0.0:
        raise ValueError(f"wind_2m_ms cannot be negative, got {u2}.")
    if es < 0.0 or ea < 0.0:
        raise ValueError("Saturation and actual vapour pressures must be non-negative.")
    if delta <= 0.0 or gamma <= 0.0:
        raise ValueError("Slope delta and psychrometric constant gamma must be positive.")

    vpd = es - ea
    if vpd < 0.0:
        raise ValueError(
            f"Actual vapour pressure ea ({ea:.4f} kPa) cannot exceed saturation vapour pressure es ({es:.4f} kPa)."
        )

    numerator = (
        0.408 * delta * (rn - g)
        + gamma * (900.0 / (t + KELVIN_OFFSET_AERO)) * u2 * vpd
    )
    denominator = delta + gamma * (1.0 + 0.34 * u2)
    et0 = numerator / denominator

    if et0 < 0.0:
        raise ValueError(
            f"Computed FAO-56 ET0 ({et0:.4f} mm/day) is negative due to physically inconsistent inputs or net radiative cooling."
        )
    return et0


@dataclass(frozen=True)
class DailyEt0Inputs:
    """Meteorological and geographic inputs for one day's FAO-56 ET0 calculation."""

    target_date: dt_date
    latitude_deg: Optional[float]
    elevation_m: Optional[float]
    temp_min_c: Optional[float]
    temp_max_c: Optional[float]
    rh_min_pct: Optional[float] = None
    rh_max_pct: Optional[float] = None
    rh_mean_pct: Optional[float] = None
    dewpoint_c: Optional[float] = None
    wind_speed_ms: Optional[float] = None
    wind_speed_kmh: Optional[float] = None
    wind_measurement_height_m: Optional[float] = None
    solar_radiation_mj_m2_day: Optional[float] = None
    sunshine_hours: Optional[float] = None


def calculate_daily_et0(
    inputs: DailyEt0Inputs,
    *,
    source: DataSourceMetadata,
) -> DailyEt0Result:
    """Validate completeness and compute daily FAO-56 Penman-Monteith ET0 cleanly.

    Never fabricates missing humidity, radiation, wind speed, or elevation values.
    Missing or physically invalid daily inputs produce an explicit UNAVAILABLE
    `DailyEt0Result` with `et0_mm=None` and detailed diagnostic reasons.
    """
    missing: List[str] = []
    notes: List[str] = []

    has_lat = (
        inputs.latitude_deg is not None
        and not isinstance(inputs.latitude_deg, bool)
        and isinstance(inputs.latitude_deg, (int, float))
        and math.isfinite(float(inputs.latitude_deg))
    )
    if not has_lat:
        missing.append("latitude_deg")

    has_temp_range = inputs.temp_min_c is not None and inputs.temp_max_c is not None
    if not has_temp_range:
        if inputs.temp_min_c is None:
            missing.append("temp_min_c")
        if inputs.temp_max_c is None:
            missing.append("temp_max_c")

    has_humidity = (
        (inputs.rh_min_pct is not None and inputs.rh_max_pct is not None)
        or inputs.dewpoint_c is not None
        or inputs.rh_max_pct is not None
        or inputs.rh_mean_pct is not None
    )
    if not has_humidity:
        missing.append("humidity (rh_min_pct/rh_max_pct, rh_mean_pct, or dewpoint_c)")

    raw_wind_present = inputs.wind_speed_ms is not None or inputs.wind_speed_kmh is not None
    has_wind = raw_wind_present and inputs.wind_measurement_height_m is not None
    if not raw_wind_present:
        missing.append("wind_speed")
    elif inputs.wind_measurement_height_m is None:
        missing.append("wind_measurement_height_m")

    has_radiation = (
        inputs.solar_radiation_mj_m2_day is not None or inputs.sunshine_hours is not None
    )
    if not has_radiation:
        missing.append("solar_radiation_mj_m2_day (or sunshine_hours)")

    has_elevation = inputs.elevation_m is not None
    if not has_elevation:
        missing.append("elevation_m")

    completeness = Et0InputCompleteness(
        has_temperature_range=has_temp_range,
        has_humidity=has_humidity,
        has_wind_speed=has_wind,
        has_solar_radiation=has_radiation,
        has_elevation=has_elevation,
        missing_inputs=missing,
    )

    if missing or not completeness.is_complete:
        return DailyEt0Result(
            date=inputs.target_date,
            et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            wind_height_m=inputs.wind_measurement_height_m,
            input_completeness=completeness,
            data_quality_notes=[f"ET0 unavailable due to missing inputs: {', '.join(missing)}."],
            source=source,
        )

    assert inputs.latitude_deg is not None
    assert inputs.elevation_m is not None
    assert inputs.temp_min_c is not None
    assert inputs.temp_max_c is not None
    assert inputs.wind_measurement_height_m is not None

    try:
        t_mean = mean_daily_temperature_c(inputs.temp_min_c, inputs.temp_max_c)
        es = mean_saturation_vapour_pressure_kpa(inputs.temp_min_c, inputs.temp_max_c)
        ea, humidity_method = actual_vapour_pressure_kpa(
            temp_min_c=inputs.temp_min_c,
            temp_max_c=inputs.temp_max_c,
            rh_min_pct=inputs.rh_min_pct,
            rh_max_pct=inputs.rh_max_pct,
            rh_mean_pct=inputs.rh_mean_pct,
            dewpoint_c=inputs.dewpoint_c,
        )
        if ea > es:
            # Saturated measurement tolerance note only when within slight non-linearity (<0.05 kPa),
            # otherwise treat as physically inconsistent.
            if ea - es <= 0.05:
                ea = es
                notes.append("Actual vapour pressure slightly exceeded saturation due to RH/T aggregation; clamped to es.")
            else:
                raise ValueError(
                    f"Actual vapour pressure ea ({ea:.4f} kPa) exceeds es ({es:.4f} kPa)."
                )

        if humidity_method == "FAO-56 Eq. 19 (RHmean)":
            notes.append("ea derived from RHmean (Eq. 19); RHmin/RHmax (Eq. 17) preferred when available.")

        delta = saturation_vapour_pressure_slope_kpa_c(t_mean)
        pressure = atmospheric_pressure_kpa(inputs.elevation_m)
        gamma = psychrometric_constant_kpa_c(pressure)

        uz_ms = (
            _require_finite_float(inputs.wind_speed_ms, "wind_speed_ms")
            if inputs.wind_speed_ms is not None
            else kmh_to_ms(_require_finite_float(inputs.wind_speed_kmh, "wind_speed_kmh"))
        )
        u2_ms = wind_speed_at_2m_ms(uz_ms, inputs.wind_measurement_height_m)
        if not math.isclose(inputs.wind_measurement_height_m, 2.0, rel_tol=0.0, abs_tol=1e-9):
            notes.append(
                f"Wind speed converted from {inputs.wind_measurement_height_m:g} m to 2 m via FAO-56 Eq. 47."
            )

        rn, radiation_method = net_radiation_mj_m2_day(
            target_date=inputs.target_date,
            latitude_deg=inputs.latitude_deg,
            elevation_m=inputs.elevation_m,
            temp_min_c=inputs.temp_min_c,
            temp_max_c=inputs.temp_max_c,
            actual_vapour_pressure_kpa=ea,
            solar_radiation_mj_m2_day=inputs.solar_radiation_mj_m2_day,
            sunshine_hours=inputs.sunshine_hours,
        )
        notes.append(f"Radiation basis: {radiation_method}.")

        et0_raw = penman_monteith_daily_et0(
            mean_temp_c=t_mean,
            net_radiation_mj_m2=rn,
            soil_heat_flux_mj_m2=DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY,
            wind_2m_ms=u2_ms,
            es_kpa=es,
            ea_kpa=ea,
            delta_kpa_c=delta,
            gamma_kpa_c=gamma,
        )
    except ValueError as exc:
        failed_completeness = completeness.model_copy(
            update={"missing_inputs": [*completeness.missing_inputs, f"invalid_input ({exc})"]}
        )
        return DailyEt0Result(
            date=inputs.target_date,
            et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            wind_height_m=inputs.wind_measurement_height_m,
            input_completeness=failed_completeness,
            data_quality_notes=[f"ET0 unavailable due to invalid meteorological input: {exc}"],
            source=source,
        )

    return DailyEt0Result(
        date=inputs.target_date,
        et0_mm=round(et0_raw, ET0_PRESENTATION_DECIMALS),
        humidity_method=humidity_method,
        wind_height_m=inputs.wind_measurement_height_m,
        status=WaterBalanceCalculationStatus.VALID,
        input_completeness=completeness,
        data_quality_notes=notes,
        source=source,
    )
