"""FAO-56 Penman-Monteith daily grass-reference evapotranspiration (ET0) calculation engine.

Scientific reference:
    Allen, R. G., Pereira, L. S., Raes, D., & Smith, M. (1998).
    Crop evapotranspiration - Guidelines for computing crop water requirements.
    FAO Irrigation and Drainage Paper No. 56.
    https://www.fao.org/4/X0490E/X0490E00.htm

All intermediate calculations retain full IEEE-754 float64 precision; rounding
occurs only at the schema presentation boundary (`DailyEt0Result`).
Hourly ET0 and crop coefficients (Kc / ETc) are intentionally outside this module.
"""

from dataclasses import dataclass
from datetime import date as dt_date
import math
from typing import List, Optional, Tuple

from app.schemas.common import DataSourceMetadata
from app.schemas.water_balance import (
    DailyEt0Result,
    Et0InputCompleteness,
    WaterBalanceCalculationStatus,
)


# Physical and empirical constants from FAO Irrigation & Drainage Paper 56
SOLAR_CONSTANT_MJ_M2_MIN = 0.0820  # Gsc (Eq. 21)
STEFAN_BOLTZMANN_MJ_K4_M2_DAY = 4.903e-9  # sigma (Eq. 39)
REFERENCE_GRASS_ALBEDO = 0.23  # alpha for clipped reference grass (Eq. 38)
ANGSTROM_AS = 0.25  # Default regression intercept when Rs is derived from n/N (Eq. 35)
ANGSTROM_BS = 0.50  # Default regression slope when Rs is derived from n/N (Eq. 35)
DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY = 0.0  # Gday ~ 0 for 24-hour timesteps (Eq. 42)
PSYCHROMETRIC_COEFF_STANDARD = 0.000665  # cp / (epsilon * lambda) = 0.665e-3 kPa/°C (Eq. 8)

MIN_AIR_TEMP_C = -80.0
MAX_AIR_TEMP_C = 65.0
MIN_ELEVATION_M = -500.0
MAX_ELEVATION_M = 9000.0
MIN_WIND_HEIGHT_M = 0.5  # Avoid logarithmic singularity at z0m (~0.08 m in Eq. 47)


def _require_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric value.")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite (not NaN or infinity).")
    return numeric


def _validate_temperature(temp_c: float, name: str = "temperature_c") -> float:
    t = _require_finite(temp_c, name)
    if t < MIN_AIR_TEMP_C or t > MAX_AIR_TEMP_C:
        raise ValueError(
            f"{name} ({t}°C) is outside physically plausible air temperature bounds "
            f"[{MIN_AIR_TEMP_C}, {MAX_AIR_TEMP_C}] °C."
        )
    return t


def _validate_relative_humidity(rh_pct: float, name: str = "relative_humidity_pct") -> float:
    rh = _require_finite(rh_pct, name)
    if rh < 0.0 or rh > 100.0:
        raise ValueError(f"{name} ({rh}%) must be within [0, 100] %.")
    return rh


def kmh_to_ms(speed_kmh: float) -> float:
    """Convert wind speed from km/h to m/s (1 km/h = 1 / 3.6 m/s)."""
    v = _require_finite(speed_kmh, "speed_kmh")
    if v < 0.0:
        raise ValueError(f"Wind speed cannot be negative, got {v} km/h.")
    return v / 3.6


def wind_speed_at_2m(wind_speed_ms: float, measurement_height_m: float) -> float:
    """Adjust wind speed measured at known height z (m) to standard 2 m height (FAO-56 Eq. 47)."""
    u_z = _require_finite(wind_speed_ms, "wind_speed_ms")
    if u_z < 0.0:
        raise ValueError(f"Wind speed cannot be negative, got {u_z} m/s.")
    z = _require_finite(measurement_height_m, "measurement_height_m")
    if z < MIN_WIND_HEIGHT_M or z > 500.0:
        raise ValueError(
            f"Wind measurement height z ({z} m) must be within [{MIN_WIND_HEIGHT_M}, 500.0] m."
        )
    if math.isclose(z, 2.0, abs_tol=1e-9):
        return u_z
    return u_z * (4.87 / math.log(67.8 * z - 5.42))


def atmospheric_pressure_kpa(elevation_m: float) -> float:
    """Calculate atmospheric pressure P (kPa) from elevation z in meters (FAO-56 Eq. 7)."""
    z = _require_finite(elevation_m, "elevation_m")
    if z < MIN_ELEVATION_M or z > MAX_ELEVATION_M:
        raise ValueError(
            f"elevation_m ({z} m) is outside valid terrestrial bounds [{MIN_ELEVATION_M}, {MAX_ELEVATION_M}] m."
        )
    return 101.3 * (((293.0 - 0.0065 * z) / 293.0) ** 5.26)


def psychrometric_constant_kpa_c(elevation_m: float) -> float:
    """Calculate psychrometric constant gamma (kPa/°C) from elevation (FAO-56 Eq. 8 & Eq. 7)."""
    pressure = atmospheric_pressure_kpa(elevation_m)
    return PSYCHROMETRIC_COEFF_STANDARD * pressure


def saturation_vapour_pressure_kpa(temp_c: float) -> float:
    """Calculate saturation vapour pressure e°(T) in kPa at air temperature T in °C (FAO-56 Eq. 11)."""
    t = _validate_temperature(temp_c, "temp_c")
    return 0.6108 * math.exp((17.27 * t) / (t + 237.3))


def mean_saturation_vapour_pressure_kpa(temp_min_c: float, temp_max_c: float) -> float:
    """Calculate daily mean saturation vapour pressure es in kPa (FAO-56 Eq. 12)."""
    t_min = _validate_temperature(temp_min_c, "temp_min_c")
    t_max = _validate_temperature(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min}°C) cannot exceed temp_max_c ({t_max}°C).")
    return (saturation_vapour_pressure_kpa(t_max) + saturation_vapour_pressure_kpa(t_min)) / 2.0


def slope_vapour_pressure_curve_kpa_c(temp_mean_c: float) -> float:
    """Calculate slope of saturation vapour pressure curve Delta in kPa/°C at Tmean (FAO-56 Eq. 13)."""
    t = _validate_temperature(temp_mean_c, "temp_mean_c")
    denom = t + 237.3
    return (4098.0 * saturation_vapour_pressure_kpa(t)) / (denom * denom)


def actual_vapour_pressure_from_rh_min_max(
    temp_min_c: float,
    temp_max_c: float,
    rh_min_pct: float,
    rh_max_pct: float,
) -> float:
    """Calculate actual vapour pressure ea (kPa) from RHmax and RHmin (FAO-56 Eq. 17)."""
    t_min = _validate_temperature(temp_min_c, "temp_min_c")
    t_max = _validate_temperature(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min}°C) cannot exceed temp_max_c ({t_max}°C).")
    rh_min = _validate_relative_humidity(rh_min_pct, "rh_min_pct")
    rh_max = _validate_relative_humidity(rh_max_pct, "rh_max_pct")
    if rh_min > rh_max:
        raise ValueError(f"rh_min_pct ({rh_min}%) cannot exceed rh_max_pct ({rh_max}%).")
    return (
        saturation_vapour_pressure_kpa(t_min) * (rh_max / 100.0)
        + saturation_vapour_pressure_kpa(t_max) * (rh_min / 100.0)
    ) / 2.0


def actual_vapour_pressure_from_rh_max(temp_min_c: float, rh_max_pct: float) -> float:
    """Calculate actual vapour pressure ea (kPa) from RHmax only (FAO-56 Eq. 18)."""
    t_min = _validate_temperature(temp_min_c, "temp_min_c")
    rh_max = _validate_relative_humidity(rh_max_pct, "rh_max_pct")
    return saturation_vapour_pressure_kpa(t_min) * (rh_max / 100.0)


def actual_vapour_pressure_from_rh_mean(
    temp_min_c: float,
    temp_max_c: float,
    rh_mean_pct: float,
) -> float:
    """Calculate actual vapour pressure ea (kPa) from RHmean (FAO-56 Eq. 19)."""
    e_s = mean_saturation_vapour_pressure_kpa(temp_min_c, temp_max_c)
    rh_mean = _validate_relative_humidity(rh_mean_pct, "rh_mean_pct")
    return e_s * (rh_mean / 100.0)


def actual_vapour_pressure_from_dewpoint(dewpoint_c: float) -> float:
    """Calculate actual vapour pressure ea (kPa) directly from dewpoint temperature (FAO-56 Eq. 14)."""
    t_dew = _validate_temperature(dewpoint_c, "dewpoint_c")
    return saturation_vapour_pressure_kpa(t_dew)


@dataclass(frozen=True)
class SolarRadiationGeometry:
    """Daily solar geometry and extraterrestrial/clear-sky radiation quantities."""

    day_of_year: int
    latitude_rad: float
    inverse_relative_distance_earth_sun: float
    solar_declination_rad: float
    sunset_hour_angle_rad: float
    extraterrestrial_radiation_mj_m2_day: float
    daylight_hours: float
    clear_sky_radiation_mj_m2_day: float


def compute_solar_geometry(
    target_date: dt_date,
    latitude_deg: float,
    elevation_m: float,
) -> SolarRadiationGeometry:
    """Compute daily FAO-56 solar geometry, Ra (Eq. 21), N (Eq. 34), and Rso (Eq. 37)."""
    if not isinstance(target_date, dt_date):
        raise ValueError("target_date must be a calendar date instance.")
    lat = _require_finite(latitude_deg, "latitude_deg")
    if lat < -90.0 or lat > 90.0:
        raise ValueError(f"latitude_deg ({lat}) must be within [-90, 90] degrees.")
    z = _require_finite(elevation_m, "elevation_m")
    if z < MIN_ELEVATION_M or z > MAX_ELEVATION_M:
        raise ValueError(
            f"elevation_m ({z} m) is outside valid terrestrial bounds [{MIN_ELEVATION_M}, {MAX_ELEVATION_M}] m."
        )

    day_num = target_date.timetuple().tm_yday
    phi = math.radians(lat)
    solar_angle = (2.0 * math.pi * day_num) / 365.0
    d_r = 1.0 + 0.033 * math.cos(solar_angle)
    delta_solar = 0.409 * math.sin(solar_angle - 1.39)

    if abs(lat) >= 90.0:
        cos_omega = -1.0 if (lat * delta_solar) > 0.0 else 1.0
    else:
        cos_omega = max(-1.0, min(1.0, -math.tan(phi) * math.tan(delta_solar)))
    omega_s = math.acos(cos_omega)

    ra_raw = (
        (24.0 * 60.0 / math.pi)
        * SOLAR_CONSTANT_MJ_M2_MIN
        * d_r
        * (
            omega_s * math.sin(phi) * math.sin(delta_solar)
            + math.cos(phi) * math.cos(delta_solar) * math.sin(omega_s)
        )
    )
    ra = max(0.0, ra_raw)
    daylight_hours = (24.0 / math.pi) * omega_s
    r_so = (0.75 + 2.0e-5 * z) * ra

    return SolarRadiationGeometry(
        day_of_year=day_num,
        latitude_rad=phi,
        inverse_relative_distance_earth_sun=d_r,
        solar_declination_rad=delta_solar,
        sunset_hour_angle_rad=omega_s,
        extraterrestrial_radiation_mj_m2_day=ra,
        daylight_hours=daylight_hours,
        clear_sky_radiation_mj_m2_day=r_so,
    )


def solar_radiation_from_sunshine_hours(
    sunshine_hours: float,
    daylight_hours: float,
    extraterrestrial_radiation_mj_m2_day: float,
    as_coeff: float = ANGSTROM_AS,
    bs_coeff: float = ANGSTROM_BS,
) -> float:
    """Estimate incoming solar radiation Rs from bright sunshine hours n (FAO-56 Eq. 35)."""
    n = _require_finite(sunshine_hours, "sunshine_hours")
    N = _require_finite(daylight_hours, "daylight_hours")
    ra = _require_finite(extraterrestrial_radiation_mj_m2_day, "extraterrestrial_radiation_mj_m2_day")
    if n < 0.0 or n > 24.0:
        raise ValueError(f"sunshine_hours ({n}) must be within [0, 24] hours.")
    if N < 0.0 or N > 24.0:
        raise ValueError(f"daylight_hours ({N}) must be within [0, 24] hours.")
    if ra < 0.0:
        raise ValueError("extraterrestrial_radiation_mj_m2_day cannot be negative.")
    if N == 0.0:
        if n > 0.0:
            raise ValueError("sunshine_hours cannot be positive during polar night (N == 0).")
        return 0.0
    if n > N + 0.5:
        raise ValueError(
            f"sunshine_hours ({n}) cannot exceed astronomical daylight duration ({N:.2f} h)."
        )
    ratio = min(1.0, n / N)
    return (as_coeff + bs_coeff * ratio) * ra


def net_radiation_mj_m2_day(
    *,
    solar_radiation_mj_m2: float,
    clear_sky_radiation_mj_m2_day: float,
    temp_min_c: float,
    temp_max_c: float,
    actual_vapour_pressure_kpa: float,
) -> Tuple[float, float, float]:
    """Compute (Rns, Rnl, Rn) in MJ/m²/day using FAO-56 Eqs. 38, 39, and 40."""
    r_s = _require_finite(solar_radiation_mj_m2, "solar_radiation_mj_m2")
    r_so = _require_finite(clear_sky_radiation_mj_m2_day, "clear_sky_radiation_mj_m2_day")
    t_min = _validate_temperature(temp_min_c, "temp_min_c")
    t_max = _validate_temperature(temp_max_c, "temp_max_c")
    e_a = _require_finite(actual_vapour_pressure_kpa, "actual_vapour_pressure_kpa")
    if r_s < 0.0:
        raise ValueError(f"solar_radiation_mj_m2 cannot be negative, got {r_s}.")
    if r_so < 0.0:
        raise ValueError(f"clear_sky_radiation_mj_m2_day cannot be negative, got {r_so}.")
    if e_a < 0.0:
        raise ValueError(f"actual_vapour_pressure_kpa cannot be negative, got {e_a}.")

    r_ns = (1.0 - REFERENCE_GRASS_ALBEDO) * r_s

    t_max_k4 = (t_max + 273.16) ** 4
    t_min_k4 = (t_min + 273.16) ** 4
    if r_so == 0.0:
        if r_s > 0.0:
            raise ValueError(
                "solar_radiation_mj_m2 cannot be positive when clear_sky_radiation_mj_m2_day is zero."
            )
        rel_sw = 0.0
    else:
        rel_sw = min(1.0, r_s / r_so)

    humidity_factor = 0.34 - 0.14 * math.sqrt(e_a)
    cloud_factor = 1.35 * rel_sw - 0.35
    r_nl = (
        STEFAN_BOLTZMANN_MJ_K4_M2_DAY
        * ((t_max_k4 + t_min_k4) / 2.0)
        * humidity_factor
        * cloud_factor
    )
    r_n = r_ns - r_nl
    return r_ns, r_nl, r_n


@dataclass(frozen=True)
class Fao56Et0Computation:
    """Complete deterministic output and intermediates from a single-day FAO-56 ET0 run."""

    et0_mm_day: float
    humidity_method: str
    radiation_method: str
    mean_temp_c: float
    pressure_kpa: float
    psychrometric_constant_kpa_c: float
    delta_kpa_c: float
    es_kpa: float
    ea_kpa: float
    u2_ms: float
    wind_height_m: float
    solar_geometry: SolarRadiationGeometry
    solar_radiation_mj_m2: float
    r_ns_mj_m2_day: float
    r_nl_mj_m2_day: float
    net_radiation_mj_m2_day: float
    soil_heat_flux_mj_m2_day: float


def _resolve_actual_vapour_pressure(
    *,
    temp_min_c: float,
    temp_max_c: float,
    rh_min_pct: Optional[float],
    rh_max_pct: Optional[float],
    rh_mean_pct: Optional[float],
    dewpoint_c: Optional[float],
) -> Tuple[float, str, List[str]]:
    notes: List[str] = []
    if rh_min_pct is not None and rh_max_pct is not None:
        e_a = actual_vapour_pressure_from_rh_min_max(
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            rh_min_pct=rh_min_pct,
            rh_max_pct=rh_max_pct,
        )
        return e_a, "FAO-56 Eq. 17 (RHmax and RHmin)", notes

    if dewpoint_c is not None:
        e_a = actual_vapour_pressure_from_dewpoint(dewpoint_c)
        return e_a, "FAO-56 Eq. 14 (Tdew)", notes

    if rh_max_pct is not None:
        e_a = actual_vapour_pressure_from_rh_max(temp_min_c=temp_min_c, rh_max_pct=rh_max_pct)
        notes.append("Computed actual vapour pressure from RHmax only (FAO-56 Eq. 18).")
        return e_a, "FAO-56 Eq. 18 (RHmax)", notes

    if rh_mean_pct is not None:
        e_a = actual_vapour_pressure_from_rh_mean(
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            rh_mean_pct=rh_mean_pct,
        )
        notes.append(
            "Computed actual vapour pressure from RHmean (FAO-56 Eq. 19; RHmin/RHmax preferred when available)."
        )
        return e_a, "FAO-56 Eq. 19 (RHmean)", notes

    raise ValueError(
        "At least one humidity input (RHmin+RHmax, Tdew, RHmax, or RHmean) is required for FAO-56 ET0."
    )


def compute_fao56_daily_et0(
    *,
    target_date: dt_date,
    latitude_deg: float,
    elevation_m: float,
    temp_min_c: float,
    temp_max_c: float,
    wind_speed_ms: float,
    wind_measurement_height_m: float,
    rh_min_pct: Optional[float] = None,
    rh_max_pct: Optional[float] = None,
    rh_mean_pct: Optional[float] = None,
    dewpoint_c: Optional[float] = None,
    solar_radiation_mj_m2: Optional[float] = None,
    sunshine_hours: Optional[float] = None,
) -> Tuple[Fao56Et0Computation, List[str]]:
    """Run the strict FAO-56 Penman-Monteith daily ET0 computation (Eq. 6).

    Raises ValueError immediately on missing required inputs, non-finite inputs,
    or physically invalid values.
    """
    t_min = _validate_temperature(temp_min_c, "temp_min_c")
    t_max = _validate_temperature(temp_max_c, "temp_max_c")
    if t_min > t_max:
        raise ValueError(f"temp_min_c ({t_min}°C) cannot exceed temp_max_c ({t_max}°C).")
    t_mean = (t_max + t_min) / 2.0

    geometry = compute_solar_geometry(
        target_date=target_date,
        latitude_deg=latitude_deg,
        elevation_m=elevation_m,
    )
    pressure = atmospheric_pressure_kpa(elevation_m)
    gamma = PSYCHROMETRIC_COEFF_STANDARD * pressure
    delta = slope_vapour_pressure_curve_kpa_c(t_mean)
    e_s = mean_saturation_vapour_pressure_kpa(t_min, t_max)
    u_2 = wind_speed_at_2m(wind_speed_ms, wind_measurement_height_m)

    e_a, humidity_method, notes = _resolve_actual_vapour_pressure(
        temp_min_c=t_min,
        temp_max_c=t_max,
        rh_min_pct=rh_min_pct,
        rh_max_pct=rh_max_pct,
        rh_mean_pct=rh_mean_pct,
        dewpoint_c=dewpoint_c,
    )
    if e_a > e_s:
        raise ValueError(
            f"Derived actual vapour pressure ea ({e_a:.4f} kPa) exceeds saturation vapour pressure es ({e_s:.4f} kPa)."
        )

    if solar_radiation_mj_m2 is not None:
        r_s = _require_finite(solar_radiation_mj_m2, "solar_radiation_mj_m2")
        if r_s < 0.0:
            raise ValueError(f"solar_radiation_mj_m2 cannot be negative, got {r_s}.")
        radiation_method = "Direct shortwave solar radiation (Rs)"
    elif sunshine_hours is not None:
        r_s = solar_radiation_from_sunshine_hours(
            sunshine_hours=sunshine_hours,
            daylight_hours=geometry.daylight_hours,
            extraterrestrial_radiation_mj_m2_day=geometry.extraterrestrial_radiation_mj_m2_day,
        )
        radiation_method = "FAO-56 Eq. 35 (Angstrom sunshine hours)"
    else:
        raise ValueError(
            "Solar radiation (solar_radiation_mj_m2) or sunshine_hours is required for FAO-56 ET0."
        )

    r_ns, r_nl, r_n = net_radiation_mj_m2_day(
        solar_radiation_mj_m2=r_s,
        clear_sky_radiation_mj_m2_day=geometry.clear_sky_radiation_mj_m2_day,
        temp_min_c=t_min,
        temp_max_c=t_max,
        actual_vapour_pressure_kpa=e_a,
    )

    numerator = 0.408 * delta * (r_n - DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY) + gamma * (
        900.0 / (t_mean + 273.0)
    ) * u_2 * (e_s - e_a)
    denominator = delta + gamma * (1.0 + 0.34 * u_2)
    et0_raw = numerator / denominator

    if et0_raw < 0.0:
        raise ValueError(
            f"Computed negative ET0 ({et0_raw:.4f} mm/day), indicating physically inconsistent radiative/vapour inputs."
        )

    if not math.isclose(wind_measurement_height_m, 2.0, abs_tol=1e-9):
        notes.append(
            f"Wind speed converted from {wind_measurement_height_m} m to 2 m reference height via FAO-56 Eq. 47."
        )

    computation = Fao56Et0Computation(
        et0_mm_day=et0_raw,
        humidity_method=humidity_method,
        radiation_method=radiation_method,
        mean_temp_c=t_mean,
        pressure_kpa=pressure,
        psychrometric_constant_kpa_c=gamma,
        delta_kpa_c=delta,
        es_kpa=e_s,
        ea_kpa=e_a,
        u2_ms=u_2,
        wind_height_m=float(wind_measurement_height_m),
        solar_geometry=geometry,
        solar_radiation_mj_m2=r_s,
        r_ns_mj_m2_day=r_ns,
        r_nl_mj_m2_day=r_nl,
        net_radiation_mj_m2_day=r_n,
        soil_heat_flux_mj_m2_day=DAILY_SOIL_HEAT_FLUX_MJ_M2_DAY,
    )
    return computation, notes


def evaluate_daily_et0(
    *,
    target_date: dt_date,
    latitude_deg: float,
    elevation_m: Optional[float],
    temp_min_c: Optional[float],
    temp_max_c: Optional[float],
    wind_speed_ms: Optional[float],
    wind_measurement_height_m: Optional[float],
    source: DataSourceMetadata,
    rh_min_pct: Optional[float] = None,
    rh_max_pct: Optional[float] = None,
    rh_mean_pct: Optional[float] = None,
    dewpoint_c: Optional[float] = None,
    solar_radiation_mj_m2: Optional[float] = None,
    sunshine_hours: Optional[float] = None,
    precision_digits: int = 4,
) -> DailyEt0Result:
    """Evaluate a daily weather record and return a DailyEt0Result without fabricating missing values."""
    missing: List[str] = []
    has_temp = temp_min_c is not None and temp_max_c is not None
    if temp_min_c is None:
        missing.append("temp_min_c")
    if temp_max_c is None:
        missing.append("temp_max_c")

    has_humidity = (
        (rh_min_pct is not None and rh_max_pct is not None)
        or dewpoint_c is not None
        or rh_max_pct is not None
        or rh_mean_pct is not None
    )
    if not has_humidity:
        missing.append("humidity (rh_min/rh_max, rh_mean, or dewpoint_c)")

    has_wind = wind_speed_ms is not None and wind_measurement_height_m is not None
    if wind_speed_ms is None:
        missing.append("wind_speed_ms")
    if wind_measurement_height_m is None:
        missing.append("wind_measurement_height_m")

    has_radiation = solar_radiation_mj_m2 is not None or sunshine_hours is not None
    if not has_radiation:
        missing.append("solar_radiation_mj_m2 (or sunshine_hours)")

    has_elevation = elevation_m is not None
    if not has_elevation:
        missing.append("elevation_m")

    completeness = Et0InputCompleteness(
        has_temperature_range=has_temp,
        has_humidity=has_humidity,
        has_wind_speed=has_wind,
        has_solar_radiation=has_radiation,
        has_elevation=has_elevation,
        missing_inputs=missing,
    )

    if not completeness.is_complete:
        return DailyEt0Result(
            date=target_date,
            et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            input_completeness=completeness,
            data_quality_notes=[
                f"ET0 unavailable due to missing required meteorological inputs: {', '.join(missing)}."
            ],
            source=source,
        )

    assert elevation_m is not None
    assert temp_min_c is not None
    assert temp_max_c is not None
    assert wind_speed_ms is not None
    assert wind_measurement_height_m is not None

    try:
        computation, notes = compute_fao56_daily_et0(
            target_date=target_date,
            latitude_deg=latitude_deg,
            elevation_m=elevation_m,
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            wind_speed_ms=wind_speed_ms,
            wind_measurement_height_m=wind_measurement_height_m,
            rh_min_pct=rh_min_pct,
            rh_max_pct=rh_max_pct,
            rh_mean_pct=rh_mean_pct,
            dewpoint_c=dewpoint_c,
            solar_radiation_mj_m2=solar_radiation_mj_m2,
            sunshine_hours=sunshine_hours,
        )
    except ValueError as exc:
        invalid_completeness = Et0InputCompleteness(
            has_temperature_range=has_temp,
            has_humidity=has_humidity,
            has_wind_speed=has_wind,
            has_solar_radiation=has_radiation,
            has_elevation=has_elevation,
            missing_inputs=[str(exc)],
        )
        return DailyEt0Result(
            date=target_date,
            et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            input_completeness=invalid_completeness,
            data_quality_notes=[f"ET0 calculation rejected invalid physical input: {exc}"],
            source=source,
        )

    return DailyEt0Result(
        date=target_date,
        et0_mm=round(computation.et0_mm_day, precision_digits),
        humidity_method=computation.humidity_method,
        wind_height_m=computation.wind_height_m,
        status=WaterBalanceCalculationStatus.VALID,
        input_completeness=completeness,
        data_quality_notes=notes,
        source=source,
    )
