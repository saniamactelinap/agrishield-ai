"""FAO-56 root-zone soil water capacity (TAW, RAW), rooting depth, and threshold engine."""

from datetime import date as dt_date
import math
from typing import List, Optional, Tuple

from app.schemas.common import DataSourceMetadata
from app.schemas.crop_coefficient import CropCoefficientProfile
from app.schemas.soil import ModelledSoilProfile, SoilDepthProfileSummary
from app.schemas.soil_water import (
    CropRootingProfile,
    InitialConditionSourceType,
    RootZoneWaterState,
    SoilHydraulicProperties,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.services.soil_water.pedotransfer import (
    PedotransferStatus,
    SE_AWC_M3_M3,
    SE_THETA_FC_M3_M3,
    SE_THETA_WP_M3_M3,
    estimate_saxton_rawls_2006,
)

# FAO-56 Chapter 8 Eq. 83 operational limits on depletion fraction p
FAO56_EQ83_MIN_P = 0.1
FAO56_EQ83_MAX_P = 0.8
MAX_VALID_ROOTING_DEPTH_M = 5.0
DEPTH_COVERAGE_TOLERANCE_CM = 0.05


def estimate_profile_horizon_hydraulics(
    soil_profile: ModelledSoilProfile,
) -> List[SoilHydraulicProperties]:
    """Apply Saxton & Rawls (2006) PTF to every horizon in a ModelledSoilProfile."""
    results: List[SoilHydraulicProperties] = []
    ordered_depths = sorted(
        soil_profile.depth_summaries,
        key=lambda item: (item.depth.top_depth_cm, item.depth.bottom_depth_cm),
    )

    for summary in ordered_depths:
        results.append(_estimate_single_horizon(summary, soil_profile.source))
    return results


def _estimate_single_horizon(
    summary: SoilDepthProfileSummary,
    source: DataSourceMetadata,
) -> SoilHydraulicProperties:
    ptf = estimate_saxton_rawls_2006(
        sand_pct=summary.sand_pct,
        clay_pct=summary.clay_pct,
        silt_pct=summary.silt_pct,
        organic_carbon_g_kg=summary.organic_carbon_g_kg,
        bulk_density_kg_dm3=summary.bulk_density_kg_dm3,
    )
    if ptf.status == PedotransferStatus.UNAVAILABLE:
        return SoilHydraulicProperties(
            depth_interval_label=summary.depth.label,
            top_depth_cm=summary.depth.top_depth_cm,
            bottom_depth_cm=summary.depth.bottom_depth_cm,
            field_capacity_m3_m3=None,
            wilting_point_m3_m3=None,
            available_water_capacity_m3_m3=None,
            saturation_m3_m3=None,
            bulk_density_kg_dm3=summary.bulk_density_kg_dm3,
            estimation_method=ptf.method,
            source_publication=ptf.source_publication,
            soil_input_provenance=source,
            quality_flags=list(ptf.quality_flags),
            is_user_override=False,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason=ptf.unavailable_reason or "Pedotransfer estimation unavailable.",
        )

    return SoilHydraulicProperties(
        depth_interval_label=summary.depth.label,
        top_depth_cm=summary.depth.top_depth_cm,
        bottom_depth_cm=summary.depth.bottom_depth_cm,
        field_capacity_m3_m3=ptf.field_capacity_m3_m3,
        wilting_point_m3_m3=ptf.wilting_point_m3_m3,
        available_water_capacity_m3_m3=ptf.available_water_capacity_m3_m3,
        saturation_m3_m3=ptf.saturation_m3_m3,
        bulk_density_kg_dm3=ptf.used_bulk_density_kg_dm3,
        estimation_method=ptf.method,
        source_publication=ptf.source_publication,
        soil_input_provenance=source,
        quality_flags=list(ptf.quality_flags),
        uncertainty_fc_se_m3_m3=ptf.uncertainty_fc_se_m3_m3,
        uncertainty_wp_se_m3_m3=ptf.uncertainty_wp_se_m3_m3,
        uncertainty_awc_se_m3_m3=ptf.uncertainty_awc_se_m3_m3,
        is_user_override=False,
        status=SoilWaterCalculationStatus.VALID,
        status_reason=None,
    )


def integrate_root_zone_hydraulics(
    soil_profile: ModelledSoilProfile,
    rooting_depth_m: float,
) -> Tuple[SoilHydraulicProperties, List[SoilHydraulicProperties]]:
    """Depth-weight Saxton & Rawls horizon hydraulic properties from 0 to rooting_depth_m.

    Rejects masked SoilGrids pixels, missing depths, gaps inside [0, Zr], or horizons
    whose hydraulic estimates are UNAVAILABLE rather than extrapolating incomplete layers.
    """
    if not math.isfinite(rooting_depth_m) or rooting_depth_m <= 0.0:
        raise ValueError(f"rooting_depth_m must be finite and positive, got {rooting_depth_m}")

    target_depth_cm = rooting_depth_m * 100.0
    horizon_results = estimate_profile_horizon_hydraulics(soil_profile)
    depth_label = f"0-{target_depth_cm:g}cm"

    def _unavailable(reason: str, flags: Optional[List[str]] = None) -> SoilHydraulicProperties:
        return SoilHydraulicProperties(
            depth_interval_label=depth_label,
            top_depth_cm=0.0,
            bottom_depth_cm=target_depth_cm,
            field_capacity_m3_m3=None,
            wilting_point_m3_m3=None,
            available_water_capacity_m3_m3=None,
            saturation_m3_m3=None,
            bulk_density_kg_dm3=None,
            estimation_method="Depth-weighted Saxton & Rawls (2006)",
            source_publication="Saxton & Rawls (2006) over ISRIC SoilGrids 2.0",
            soil_input_provenance=soil_profile.source,
            quality_flags=flags or ["HYDRAULICS_UNAVAILABLE"],
            is_user_override=False,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason=reason,
        )

    if soil_profile.masked_pixel:
        return (
            _unavailable(
                "SoilGrids returned a masked pixel (no valid soil horizons at this coordinate).",
                flags=["MASKED_SOIL_PIXEL"],
            ),
            horizon_results,
        )

    if not horizon_results:
        return (
            _unavailable(
                "Soil profile contains no depth horizon summaries for hydraulic integration.",
                flags=["EMPTY_SOIL_PROFILE"],
            ),
            horizon_results,
        )

    covered_cursor_cm = 0.0
    weighted_fc = 0.0
    weighted_wp = 0.0
    weighted_sat = 0.0
    weighted_bd = 0.0
    has_sat_all = True
    has_bd_all = True
    combined_flags = set()

    for horizon in horizon_results:
        if horizon.bottom_depth_cm <= 0.0 or horizon.top_depth_cm >= target_depth_cm:
            continue

        overlap_start = max(0.0, horizon.top_depth_cm)
        overlap_end = min(target_depth_cm, horizon.bottom_depth_cm)
        if overlap_end <= overlap_start:
            continue

        if overlap_start - covered_cursor_cm > DEPTH_COVERAGE_TOLERANCE_CM:
            return (
                _unavailable(
                    f"Depth coverage gap in soil profile between {covered_cursor_cm:.1f} cm "
                    f"and {overlap_start:.1f} cm within rooting depth {target_depth_cm:.1f} cm.",
                    flags=["INADEQUATE_SOIL_DEPTH_COVERAGE"],
                ),
                horizon_results,
            )

        if (
            horizon.status != SoilWaterCalculationStatus.VALID
            or horizon.field_capacity_m3_m3 is None
            or horizon.wilting_point_m3_m3 is None
        ):
            return (
                _unavailable(
                    f"Horizon {horizon.depth_interval_label} required for rooting depth {depth_label} "
                    f"is unavailable: {horizon.status_reason}",
                    flags=["HORIZON_HYDRAULICS_UNAVAILABLE"],
                ),
                horizon_results,
            )

        thickness = overlap_end - overlap_start
        weighted_fc += horizon.field_capacity_m3_m3 * thickness
        weighted_wp += horizon.wilting_point_m3_m3 * thickness
        if horizon.saturation_m3_m3 is not None:
            weighted_sat += horizon.saturation_m3_m3 * thickness
        else:
            has_sat_all = False
        if horizon.bulk_density_kg_dm3 is not None:
            weighted_bd += horizon.bulk_density_kg_dm3 * thickness
        else:
            has_bd_all = False

        combined_flags.update(horizon.quality_flags)
        covered_cursor_cm = max(covered_cursor_cm, overlap_end)

    if target_depth_cm - covered_cursor_cm > DEPTH_COVERAGE_TOLERANCE_CM:
        return (
            _unavailable(
                f"Soil profile only covers 0-{covered_cursor_cm:.1f} cm, insufficient for "
                f"target rooting depth {target_depth_cm:.1f} cm.",
                flags=["INADEQUATE_SOIL_DEPTH_COVERAGE"],
            ),
            horizon_results,
        )

    fc = weighted_fc / covered_cursor_cm
    wp = weighted_wp / covered_cursor_cm
    awc = fc - wp
    sat = (weighted_sat / covered_cursor_cm) if has_sat_all else None
    bd = (weighted_bd / covered_cursor_cm) if has_bd_all else None
    combined_flags.add("DEPTH_THICKNESS_WEIGHTED_INTEGRATION")

    integrated = SoilHydraulicProperties(
        depth_interval_label=depth_label,
        top_depth_cm=0.0,
        bottom_depth_cm=target_depth_cm,
        field_capacity_m3_m3=fc,
        wilting_point_m3_m3=wp,
        available_water_capacity_m3_m3=awc,
        saturation_m3_m3=sat,
        bulk_density_kg_dm3=bd,
        estimation_method="Depth-weighted Saxton & Rawls (2006)",
        source_publication=(
            "Saxton, K. E., & Rawls, W. J. (2006), SSSAJ 70(5):1569-1578; "
            "applied to ISRIC SoilGrids 2.0 layers"
        ),
        soil_input_provenance=soil_profile.source,
        quality_flags=sorted(combined_flags),
        uncertainty_fc_se_m3_m3=SE_THETA_FC_M3_M3,
        uncertainty_wp_se_m3_m3=SE_THETA_WP_M3_M3,
        uncertainty_awc_se_m3_m3=SE_AWC_M3_M3,
        is_user_override=False,
        status=SoilWaterCalculationStatus.VALID,
        status_reason=None,
    )
    return integrated, horizon_results


def calculate_effective_rooting_depth(
    *,
    rooting_profile: CropRootingProfile,
    crop_profile: CropCoefficientProfile,
    target_date: dt_date,
    planting_date: Optional[dt_date],
    override_rooting_depth_m: Optional[float] = None,
) -> Tuple[Optional[float], str]:
    """Determine effective rooting depth Zr (m) on target_date.

    - Uses ``override_rooting_depth_m`` explicitly when supplied.
    - Returns None when ``planting_date`` is missing, precedes target_date, or lies post-harvest.
    - Applies FAO-56 linear expansion from ``min_rooting_depth_m`` at planting day 1 to
      ``max_rooting_depth_m`` at completion of the Development stage, staying constant thereafter.
    """
    if override_rooting_depth_m is not None:
        if not math.isfinite(override_rooting_depth_m) or override_rooting_depth_m <= 0.0:
            raise ValueError(f"override_rooting_depth_m must be finite and positive, got {override_rooting_depth_m}")
        if override_rooting_depth_m > MAX_VALID_ROOTING_DEPTH_M:
            raise ValueError(
                f"override_rooting_depth_m ({override_rooting_depth_m} m) exceeds supported limit "
                f"({MAX_VALID_ROOTING_DEPTH_M} m)."
            )
        return override_rooting_depth_m, "USER_ROOTING_DEPTH_OVERRIDE"

    if planting_date is None:
        return None, "Planting date missing; cannot establish crop growth-stage rooting depth."

    day_of_season = (target_date - planting_date).days + 1
    if day_of_season < 1:
        return None, f"Target date ({target_date.isoformat()}) precedes planting_date ({planting_date.isoformat()})."
    if day_of_season > crop_profile.total_cycle_days:
        return None, (
            f"Day {day_of_season} exceeds crop cycle duration ({crop_profile.total_cycle_days} days)."
        )

    expansion_days = crop_profile.initial_stage_days + crop_profile.development_stage_days
    if day_of_season >= expansion_days or expansion_days <= 1:
        return rooting_profile.max_rooting_depth_m, "FAO56_FULL_EFFECTIVE_ROOTING_DEPTH"

    fraction = (day_of_season - 1) / (expansion_days - 1)
    zr = rooting_profile.min_rooting_depth_m + fraction * (
        rooting_profile.max_rooting_depth_m - rooting_profile.min_rooting_depth_m
    )
    return zr, "FAO56_LINEAR_ROOT_ELONGATION_MODELLED"


def calculate_taw_mm(
    *,
    field_capacity_m3_m3: float,
    wilting_point_m3_m3: float,
    rooting_depth_m: float,
) -> float:
    """Calculate FAO-56 Total Available Water: TAW = 1000 * (theta_FC - theta_WP) * Zr [mm]."""
    for label, val in (
        ("field_capacity_m3_m3", field_capacity_m3_m3),
        ("wilting_point_m3_m3", wilting_point_m3_m3),
        ("rooting_depth_m", rooting_depth_m),
    ):
        if not math.isfinite(val):
            raise ValueError(f"{label} must be finite, got {val}")

    if wilting_point_m3_m3 <= 0.0 or field_capacity_m3_m3 <= wilting_point_m3_m3 or field_capacity_m3_m3 >= 1.0:
        raise ValueError(
            f"Require 0 < theta_WP < theta_FC < 1; got WP={wilting_point_m3_m3}, FC={field_capacity_m3_m3}"
        )
    if rooting_depth_m <= 0.0:
        raise ValueError(f"rooting_depth_m must be positive, got {rooting_depth_m}")

    return 1000.0 * (field_capacity_m3_m3 - wilting_point_m3_m3) * rooting_depth_m


def adjust_depletion_fraction_p(
    *,
    base_p: float,
    etc_mm: float,
) -> float:
    """Adjust FAO-56 Table 22 depletion fraction p for daily ETc via Equation 83.

    p = p_table + 0.04 * (5 - ETc), constrained to [0.1, 0.8].
    """
    if not math.isfinite(base_p) or base_p <= 0.0 or base_p > 0.9:
        raise ValueError(f"base_p must be finite in (0, 0.9], got {base_p}")
    if not math.isfinite(etc_mm) or etc_mm < 0.0:
        raise ValueError(f"etc_mm must be finite and non-negative, got {etc_mm}")

    adjusted = base_p + 0.04 * (5.0 - etc_mm)
    return min(FAO56_EQ83_MAX_P, max(FAO56_EQ83_MIN_P, adjusted))


def calculate_raw_mm(*, taw_mm: float, depletion_fraction_p: float) -> float:
    """Calculate Readily Available Water: RAW = p * TAW [mm]."""
    if not math.isfinite(taw_mm) or taw_mm <= 0.0:
        raise ValueError(f"taw_mm must be finite and positive, got {taw_mm}")
    if not math.isfinite(depletion_fraction_p) or depletion_fraction_p <= 0.0 or depletion_fraction_p > 0.9:
        raise ValueError(f"depletion_fraction_p must be finite in (0, 0.9], got {depletion_fraction_p}")
    return depletion_fraction_p * taw_mm


def calculate_remaining_available_water_mm(*, taw_mm: float, depletion_mm: float) -> float:
    """Calculate Remaining Available Water = TAW - Dr [mm], enforcing 0 <= Dr <= TAW."""
    if not math.isfinite(taw_mm) or taw_mm <= 0.0:
        raise ValueError(f"taw_mm must be finite and positive, got {taw_mm}")
    if not math.isfinite(depletion_mm):
        raise ValueError(f"depletion_mm must be finite, got {depletion_mm}")
    if depletion_mm < 0.0 or depletion_mm > taw_mm + 1e-9:
        raise ValueError(
            f"Root-zone depletion Dr ({depletion_mm:.4f} mm) must satisfy 0 <= Dr <= TAW ({taw_mm:.4f} mm); "
            "invalid depletion is never silently clipped."
        )
    return max(0.0, taw_mm - depletion_mm)


def classify_stress_threshold(
    *,
    depletion_mm: Optional[float],
    raw_mm: Optional[float],
    taw_mm: Optional[float],
) -> SoilWaterStressStatus:
    """Classify whether root-zone depletion exceeds Readily Available Water (RAW)."""
    if depletion_mm is None or raw_mm is None or taw_mm is None:
        return SoilWaterStressStatus.UNAVAILABLE
    if depletion_mm < 0.0 or depletion_mm > taw_mm + 1e-9:
        raise ValueError(
            f"Invalid depletion_mm ({depletion_mm}) relative to TAW ({taw_mm}) during threshold check."
        )
    if depletion_mm > raw_mm + 1e-9:
        return SoilWaterStressStatus.THRESHOLD_CROSSED
    return SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED


def build_root_zone_state(
    *,
    target_date: dt_date,
    crop_id: str,
    rooting_depth_m: Optional[float],
    hydraulics: SoilHydraulicProperties,
    rooting_profile: Optional[CropRootingProfile],
    etc_mm: Optional[float],
    depletion_mm: Optional[float],
    initial_condition_source: InitialConditionSourceType,
) -> RootZoneWaterState:
    """Build a complete daily RootZoneWaterState snapshot with TAW, RAW, and threshold status."""
    if (
        rooting_depth_m is None
        or hydraulics.status != SoilWaterCalculationStatus.VALID
        or hydraulics.field_capacity_m3_m3 is None
        or hydraulics.wilting_point_m3_m3 is None
        or rooting_profile is None
    ):
        return RootZoneWaterState(
            date=target_date,
            crop_id=crop_id,
            rooting_depth_m=rooting_depth_m,
            taw_mm=None,
            raw_mm=None,
            depletion_fraction_p=None,
            root_zone_depletion_mm=None,
            remaining_available_water_mm=None,
            depletion_fraction_of_taw=None,
            stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
            initial_condition_source=initial_condition_source,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason=hydraulics.status_reason or "Required rooting depth or hydraulic properties unavailable.",
        )

    taw_mm = calculate_taw_mm(
        field_capacity_m3_m3=hydraulics.field_capacity_m3_m3,
        wilting_point_m3_m3=hydraulics.wilting_point_m3_m3,
        rooting_depth_m=rooting_depth_m,
    )

    if etc_mm is None:
        return RootZoneWaterState(
            date=target_date,
            crop_id=crop_id,
            rooting_depth_m=rooting_depth_m,
            taw_mm=taw_mm,
            raw_mm=None,
            depletion_fraction_p=None,
            root_zone_depletion_mm=depletion_mm,
            remaining_available_water_mm=(
                calculate_remaining_available_water_mm(taw_mm=taw_mm, depletion_mm=depletion_mm)
                if depletion_mm is not None
                else None
            ),
            depletion_fraction_of_taw=(depletion_mm / taw_mm) if depletion_mm is not None else None,
            stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
            initial_condition_source=initial_condition_source,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason="Daily ETc is unavailable to adjust depletion fraction p (FAO-56 Eq. 83) and RAW.",
        )

    p_eff = adjust_depletion_fraction_p(
        base_p=rooting_profile.base_depletion_fraction_p,
        etc_mm=etc_mm,
    )
    raw_mm = calculate_raw_mm(taw_mm=taw_mm, depletion_fraction_p=p_eff)

    if depletion_mm is None:
        return RootZoneWaterState(
            date=target_date,
            crop_id=crop_id,
            rooting_depth_m=rooting_depth_m,
            taw_mm=taw_mm,
            raw_mm=raw_mm,
            depletion_fraction_p=p_eff,
            root_zone_depletion_mm=None,
            remaining_available_water_mm=None,
            depletion_fraction_of_taw=None,
            stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
            initial_condition_source=initial_condition_source,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason="Root-zone depletion Dr is unavailable (missing valid initial condition or prior water balance).",
        )

    remaining = calculate_remaining_available_water_mm(taw_mm=taw_mm, depletion_mm=depletion_mm)
    stress = classify_stress_threshold(depletion_mm=depletion_mm, raw_mm=raw_mm, taw_mm=taw_mm)
    return RootZoneWaterState(
        date=target_date,
        crop_id=crop_id,
        rooting_depth_m=rooting_depth_m,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
        depletion_fraction_p=p_eff,
        root_zone_depletion_mm=depletion_mm,
        remaining_available_water_mm=remaining,
        depletion_fraction_of_taw=min(1.0, max(0.0, depletion_mm / taw_mm)),
        stress_threshold_status=stress,
        initial_condition_source=initial_condition_source,
        status=SoilWaterCalculationStatus.VALID,
        status_reason=None,
    )
