"""Documented pedotransfer functions (PTFs) for soil hydraulic property estimation.

Primary method implemented:
    Saxton, K. E., and W. J. Rawls (2006).
    "Soil Water Characteristic Estimates by Texture and Organic Matter for Hydrologic Solutions."
    Soil Science Society of America Journal, 70(5): 1569-1578.

Input unit expectations (consistent with SoilGrids SoilDepthProfileSummary):
    - sand_pct: g/100g (%) in [0, 95]
    - clay_pct: g/100g (%) in [0, 60]
    - silt_pct (optional consistency check): g/100g (%)
    - organic_carbon_g_kg: g/kg, converted via SOC% = g/kg / 10 and OM% = SOC% * 1.724
    - bulk_density_kg_dm3 (optional): kg/dm³ (= g/cm³) for density-adjusted FC (theta_33_DF)

Output units:
    - Volumetric water content (m³/m³) at field capacity (-33 kPa), permanent wilting point
      (-1500 kPa), saturation (0 kPa), and available water capacity (AWC = theta_FC - theta_WP).
"""

from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional, Tuple


SAXTON_RAWLS_2006_METHOD = "Saxton and Rawls (2006) Pedotransfer Function"
SAXTON_RAWLS_2006_VERSION = "saxton-rawls-2006-v1"
SAXTON_RAWLS_2006_CITATION = (
    "Saxton, K. E., & Rawls, W. J. (2006). Soil Water Characteristic Estimates by Texture "
    "and Organic Matter for Hydrologic Solutions. Soil Sci. Soc. Am. J., 70(5), 1569-1578."
)

# Van Bemmelen factor converting Soil Organic Carbon (%) to Soil Organic Matter (%)
VAN_BEMMELEN_OM_FACTOR = 1.724
MINERAL_PARTICLE_DENSITY_KG_DM3 = 2.65

# Published domain bounds from Saxton & Rawls (2006) calibration dataset
MAX_VALID_SAND_PCT = 95.0
MAX_VALID_CLAY_PCT = 60.0
MAX_VALID_OM_PCT = 8.0
MIN_VALID_BULK_DENSITY_KG_DM3 = 0.8
MAX_VALID_BULK_DENSITY_KG_DM3 = 2.1
TEXTURE_SUM_TOLERANCE_PCT = 2.0

# Published standard errors of estimate (Table 1, Saxton & Rawls 2006, m³/m³)
SE_THETA_WP_M3_M3 = 0.02
SE_THETA_FC_M3_M3 = 0.05
SE_AWC_M3_M3 = math.hypot(SE_THETA_FC_M3_M3, SE_THETA_WP_M3_M3)


class PedotransferStatus(str, Enum):
    """Availability status of a pedotransfer hydraulic estimate."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class PedotransferEstimate:
    """Validated hydraulic property estimates from a soil texture/OM layer."""

    status: PedotransferStatus
    field_capacity_m3_m3: Optional[float]
    wilting_point_m3_m3: Optional[float]
    saturation_m3_m3: Optional[float]
    available_water_capacity_m3_m3: Optional[float]
    normal_bulk_density_kg_dm3: Optional[float]
    used_bulk_density_kg_dm3: Optional[float]
    organic_matter_pct: Optional[float]
    method: str
    method_version: str
    source_publication: str
    density_adjusted: bool
    quality_flags: Tuple[str, ...]
    uncertainty_fc_se_m3_m3: Optional[float] = None
    uncertainty_wp_se_m3_m3: Optional[float] = None
    uncertainty_awc_se_m3_m3: Optional[float] = None
    unavailable_reason: Optional[str] = None


def _unavailable_estimate(reason: str, flags: Tuple[str, ...] = ()) -> PedotransferEstimate:
    return PedotransferEstimate(
        status=PedotransferStatus.UNAVAILABLE,
        field_capacity_m3_m3=None,
        wilting_point_m3_m3=None,
        saturation_m3_m3=None,
        available_water_capacity_m3_m3=None,
        normal_bulk_density_kg_dm3=None,
        used_bulk_density_kg_dm3=None,
        organic_matter_pct=None,
        method=SAXTON_RAWLS_2006_METHOD,
        method_version=SAXTON_RAWLS_2006_VERSION,
        source_publication=SAXTON_RAWLS_2006_CITATION,
        density_adjusted=False,
        quality_flags=flags,
        unavailable_reason=reason,
    )


def convert_soc_g_kg_to_om_pct(organic_carbon_g_kg: float) -> float:
    """Convert Soil Organic Carbon (g/kg) to Soil Organic Matter (% weight) using 1.724."""
    if not math.isfinite(organic_carbon_g_kg) or organic_carbon_g_kg < 0.0:
        raise ValueError(f"organic_carbon_g_kg must be finite and non-negative, got {organic_carbon_g_kg}")
    soc_pct = organic_carbon_g_kg / 10.0
    return soc_pct * VAN_BEMMELEN_OM_FACTOR


def estimate_saxton_rawls_2006(
    *,
    sand_pct: Optional[float],
    clay_pct: Optional[float],
    silt_pct: Optional[float] = None,
    organic_carbon_g_kg: Optional[float] = None,
    organic_matter_pct: Optional[float] = None,
    bulk_density_kg_dm3: Optional[float] = None,
) -> PedotransferEstimate:
    """Estimate volumetric FC (-33 kPa), WP (-1500 kPa), saturation, and AWC via Saxton & Rawls (2006).

    Returns PedotransferStatus.UNAVAILABLE with explicit explanation whenever required
    inputs are missing, out of physical texture bounds, or outside the published
    Saxton & Rawls (2006) calibration domain (sand <= 95%, clay <= 60%, OM <= 8%).
    """
    if sand_pct is None or clay_pct is None:
        return _unavailable_estimate(
            "Both sand_pct and clay_pct are required for Saxton & Rawls (2006) hydraulic estimation.",
            flags=("MISSING_REQUIRED_TEXTURE",),
        )

    if organic_matter_pct is None and organic_carbon_g_kg is None:
        return _unavailable_estimate(
            "Organic carbon (or organic matter) is required for Saxton & Rawls (2006) estimation.",
            flags=("MISSING_ORGANIC_CARBON",),
        )

    for label, val in (
        ("sand_pct", sand_pct),
        ("clay_pct", clay_pct),
        ("silt_pct", silt_pct),
        ("organic_carbon_g_kg", organic_carbon_g_kg),
        ("organic_matter_pct", organic_matter_pct),
        ("bulk_density_kg_dm3", bulk_density_kg_dm3),
    ):
        if val is not None and not math.isfinite(val):
            return _unavailable_estimate(
                f"Non-finite input value for {label}.",
                flags=("NON_FINITE_INPUT",),
            )

    if sand_pct < 0.0 or clay_pct < 0.0 or sand_pct + clay_pct > 100.0 + TEXTURE_SUM_TOLERANCE_PCT:
        return _unavailable_estimate(
            f"Invalid texture percentages: sand={sand_pct}%, clay={clay_pct}%.",
            flags=("INVALID_TEXTURE_FRACTIONS",),
        )

    if silt_pct is not None:
        if silt_pct < 0.0 or silt_pct > 100.0:
            return _unavailable_estimate(
                f"Invalid silt_pct: {silt_pct}%.",
                flags=("INVALID_TEXTURE_FRACTIONS",),
            )
        total_texture = sand_pct + silt_pct + clay_pct
        if abs(total_texture - 100.0) > TEXTURE_SUM_TOLERANCE_PCT:
            return _unavailable_estimate(
                f"Soil texture fractions must sum to ~100% (+/- {TEXTURE_SUM_TOLERANCE_PCT}%), "
                f"got {total_texture:.2f}%.",
                flags=("TEXTURE_SUM_MISMATCH",),
            )

    if sand_pct > MAX_VALID_SAND_PCT:
        return _unavailable_estimate(
            f"Sand content ({sand_pct:.1f}%) exceeds Saxton & Rawls (2006) validated domain (<= {MAX_VALID_SAND_PCT}%).",
            flags=("OUTSIDE_SAND_DOMAIN",),
        )
    if clay_pct > MAX_VALID_CLAY_PCT:
        return _unavailable_estimate(
            f"Clay content ({clay_pct:.1f}%) exceeds Saxton & Rawls (2006) validated domain (<= {MAX_VALID_CLAY_PCT}%).",
            flags=("OUTSIDE_CLAY_DOMAIN",),
        )

    quality_flags = []
    if organic_matter_pct is not None:
        if organic_matter_pct < 0.0:
            return _unavailable_estimate(
                f"organic_matter_pct cannot be negative ({organic_matter_pct}%).",
                flags=("INVALID_ORGANIC_MATTER",),
            )
        om_pct = organic_matter_pct
    else:
        assert organic_carbon_g_kg is not None
        if organic_carbon_g_kg < 0.0:
            return _unavailable_estimate(
                f"organic_carbon_g_kg cannot be negative ({organic_carbon_g_kg} g/kg).",
                flags=("INVALID_ORGANIC_CARBON",),
            )
        om_pct = convert_soc_g_kg_to_om_pct(organic_carbon_g_kg)
        quality_flags.append("SOC_CONVERTED_TO_OM_VAN_BEMMELEN_1_724")

    if om_pct > MAX_VALID_OM_PCT:
        return _unavailable_estimate(
            f"Organic matter ({om_pct:.2f}%) exceeds Saxton & Rawls (2006) mineral-soil limit "
            f"(OM <= {MAX_VALID_OM_PCT}%); organic/peat soils are outside this model.",
            flags=("OUTSIDE_OM_DOMAIN",),
        )

    s_frac = sand_pct / 100.0
    c_frac = clay_pct / 100.0

    # Saxton & Rawls (2006) Table 1 - Permanent wilting point (-1500 kPa)
    theta_1500t = (
        -0.024 * s_frac
        + 0.487 * c_frac
        + 0.006 * om_pct
        + 0.005 * (s_frac * om_pct)
        - 0.013 * (c_frac * om_pct)
        + 0.068 * (s_frac * c_frac)
        + 0.031
    )
    theta_1500 = theta_1500t + (0.14 * theta_1500t - 0.02)

    # Saxton & Rawls (2006) Table 1 - Field capacity (-33 kPa)
    theta_33t = (
        -0.251 * s_frac
        + 0.195 * c_frac
        + 0.011 * om_pct
        + 0.006 * (s_frac * om_pct)
        - 0.027 * (c_frac * om_pct)
        + 0.452 * (s_frac * c_frac)
        + 0.299
    )
    theta_33 = theta_33t + (1.283 * (theta_33t ** 2) - 0.374 * theta_33t - 0.015)

    # Saxton & Rawls (2006) Table 1 - Saturation minus 33 kPa & total saturation porosity
    theta_s_33t = (
        0.278 * s_frac
        + 0.034 * c_frac
        + 0.022 * om_pct
        - 0.018 * (s_frac * om_pct)
        - 0.027 * (c_frac * om_pct)
        - 0.584 * (s_frac * c_frac)
        + 0.078
    )
    theta_s_33 = theta_s_33t + (0.636 * theta_s_33t - 0.107)
    theta_s_normal = theta_33 + theta_s_33 - 0.097 * s_frac + 0.043
    rho_normal = (1.0 - theta_s_normal) * MINERAL_PARTICLE_DENSITY_KG_DM3

    density_adjusted = False
    used_bulk_density = rho_normal
    theta_fc = theta_33
    theta_sat = theta_s_normal

    if bulk_density_kg_dm3 is not None:
        if (
            bulk_density_kg_dm3 < MIN_VALID_BULK_DENSITY_KG_DM3
            or bulk_density_kg_dm3 > MAX_VALID_BULK_DENSITY_KG_DM3
        ):
            return _unavailable_estimate(
                f"Bulk density ({bulk_density_kg_dm3:.2f} kg/dm³) is outside validated mineral-soil "
                f"range [{MIN_VALID_BULK_DENSITY_KG_DM3}, {MAX_VALID_BULK_DENSITY_KG_DM3}] kg/dm³.",
                flags=("OUTSIDE_BULK_DENSITY_DOMAIN",),
            )
        theta_sat_df = 1.0 - (bulk_density_kg_dm3 / MINERAL_PARTICLE_DENSITY_KG_DM3)
        theta_fc = theta_33 - 0.2 * (theta_s_normal - theta_sat_df)
        theta_sat = theta_sat_df
        used_bulk_density = bulk_density_kg_dm3
        density_adjusted = True
        quality_flags.append("BULK_DENSITY_ADJUSTED_THETA_33_DF")
    else:
        quality_flags.append("NORMAL_PACKING_DENSITY_ESTIMATED_NO_BDOD_INPUT")

    for val in (theta_1500, theta_fc, theta_sat):
        if not math.isfinite(val) or val <= 0.0 or val >= 1.0:
            return _unavailable_estimate(
                f"Estimated volumetric water content fell outside physical bounds (0, 1): "
                f"WP={theta_1500:.4f}, FC={theta_fc:.4f}, SAT={theta_sat:.4f}.",
                flags=("PHYSICAL_BOUNDS_VIOLATION",),
            )

    if theta_fc <= theta_1500:
        return _unavailable_estimate(
            f"Estimated field capacity ({theta_fc:.4f} m³/m³) is not greater than wilting point "
            f"({theta_1500:.4f} m³/m³).",
            flags=("NON_POSITIVE_AWC",),
        )

    if theta_sat <= theta_fc:
        return _unavailable_estimate(
            f"Estimated saturation porosity ({theta_sat:.4f} m³/m³) is not greater than field capacity "
            f"({theta_fc:.4f} m³/m³); density input conflicts with pore space retention.",
            flags=("SATURATION_BELOW_FIELD_CAPACITY",),
        )

    awc = theta_fc - theta_1500
    return PedotransferEstimate(
        status=PedotransferStatus.VALID,
        field_capacity_m3_m3=theta_fc,
        wilting_point_m3_m3=theta_1500,
        saturation_m3_m3=theta_sat,
        available_water_capacity_m3_m3=awc,
        normal_bulk_density_kg_dm3=rho_normal,
        used_bulk_density_kg_dm3=used_bulk_density,
        organic_matter_pct=om_pct,
        method=SAXTON_RAWLS_2006_METHOD,
        method_version=SAXTON_RAWLS_2006_VERSION,
        source_publication=SAXTON_RAWLS_2006_CITATION,
        density_adjusted=density_adjusted,
        quality_flags=tuple(quality_flags),
        uncertainty_fc_se_m3_m3=SE_THETA_FC_M3_M3,
        uncertainty_wp_se_m3_m3=SE_THETA_WP_M3_M3,
        uncertainty_awc_se_m3_m3=SE_AWC_M3_M3,
        unavailable_reason=None,
    )
