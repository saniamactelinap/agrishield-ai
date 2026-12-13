"""Daily root-zone effective rainfall, depletion accounting (FAO-56 Eq. 85 & 88), and initial state resolution."""

from datetime import date as dt_date
from datetime import datetime, timezone
import math
from typing import List, Optional

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.crop_coefficient import (
    CropCoefficientProfile,
    CropWaterCalculationStatus,
    PeriodCropWaterSummary,
)
from app.schemas.soil import ModelledSoilProfile
from app.schemas.soil_water import (
    CropRootingProfile,
    DailySoilWaterBalance,
    InitialConditionSourceType,
    InitialScenarioPreset,
    InitialSoilWaterCondition,
    PeriodSoilWaterSummary,
    SoilHydraulicProperties,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.services.soil_water.root_zone import (
    adjust_depletion_fraction_p,
    calculate_effective_rooting_depth,
    calculate_raw_mm,
    calculate_remaining_available_water_mm,
    calculate_taw_mm,
    classify_stress_threshold,
    integrate_root_zone_hydraulics,
)

EFFECTIVE_RAINFALL_METHOD = (
    "Storage-bounded root-zone retention (P_eff = P - RO - DP; FAO-56 Ch. 8 Eq. 85 & Eq. 88)"
)


def resolve_initial_soil_water_condition(
    *,
    taw_mm: float,
    field_capacity_m3_m3: float,
    wilting_point_m3_m3: float,
    rooting_depth_m: float,
    base_depletion_fraction_p: float,
    first_day_etc_mm: Optional[float] = None,
    initial_depletion_mm: Optional[float] = None,
    measured_vwc_m3_m3: Optional[float] = None,
    measured_source_name: Optional[str] = None,
    measured_timestamp: Optional[datetime] = None,
    initial_scenario: Optional[InitialScenarioPreset] = None,
    evaluated_at: Optional[datetime] = None,
) -> InitialSoilWaterCondition:
    """Resolve and validate initial root-zone depletion Dr,0 without silently inventing field capacity.

    Exactly one of:
      1. ``initial_depletion_mm`` (user-supplied depletion in mm)
      2. ``measured_vwc_m3_m3`` (sensor/lab VWC observation converted via 1000*(FC - VWC)*Zr)
      3. ``initial_scenario`` (explicit non-observational scenario assumption preset)
    must be supplied.
    """
    provided_count = sum(
        x is not None for x in (initial_depletion_mm, measured_vwc_m3_m3, initial_scenario)
    )
    if provided_count == 0:
        raise ValueError(
            "An explicit initial soil-water condition is required "
            "(provide initial_depletion_mm, measured_vwc_m3_m3, or initial_scenario); "
            "SoilGrids does not provide actual field moisture and field capacity is never silently assumed."
        )
    if provided_count > 1:
        raise ValueError(
            "Provide only one initial soil-water specification "
            "(initial_depletion_mm, measured_vwc_m3_m3, or initial_scenario)."
        )

    now_utc = evaluated_at or datetime.now(timezone.utc)

    if initial_depletion_mm is not None:
        if not math.isfinite(initial_depletion_mm):
            raise ValueError("initial_depletion_mm must be finite")
        if initial_depletion_mm < 0.0 or initial_depletion_mm > taw_mm + 1e-9:
            raise ValueError(
                f"initial_depletion_mm ({initial_depletion_mm:.2f} mm) must lie within "
                f"[0.0, TAW={taw_mm:.2f}] mm."
            )
        clamped_dr0 = min(taw_mm, max(0.0, initial_depletion_mm))
        return InitialSoilWaterCondition(
            source_type=InitialConditionSourceType.USER_INITIAL_DEPLETION,
            initial_depletion_mm=clamped_dr0,
            description=(
                f"User-supplied initial root-zone depletion Dr,0 = {clamped_dr0:.2f} mm "
                f"(out of initial TAW = {taw_mm:.2f} mm)."
            ),
            provenance=DataSourceMetadata(
                source_name="User-supplied initial root-zone depletion",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=now_utc,
                source_record_id="USER-INITIAL-DEPLETION",
            ),
        )

    if measured_vwc_m3_m3 is not None:
        if not math.isfinite(measured_vwc_m3_m3):
            raise ValueError("measured_vwc_m3_m3 must be finite")
        if (
            measured_vwc_m3_m3 < wilting_point_m3_m3 - 1e-9
            or measured_vwc_m3_m3 > field_capacity_m3_m3 + 1e-9
        ):
            raise ValueError(
                f"measured_vwc_m3_m3 ({measured_vwc_m3_m3:.4f} m³/m³) must lie within "
                f"[WP={wilting_point_m3_m3:.4f}, FC={field_capacity_m3_m3:.4f}] m³/m³."
            )
        dr0 = max(0.0, min(taw_mm, 1000.0 * (field_capacity_m3_m3 - measured_vwc_m3_m3) * rooting_depth_m))
        ts = measured_timestamp or now_utc
        if ts.tzinfo is None or ts.utcoffset() is None:
            raise ValueError("measured_timestamp must be timezone-aware when provided")
        return InitialSoilWaterCondition(
            source_type=InitialConditionSourceType.MEASURED_SOIL_MOISTURE,
            initial_depletion_mm=dr0,
            measured_vwc_m3_m3=measured_vwc_m3_m3,
            description=(
                f"Converted from observed VWC ({measured_vwc_m3_m3:.4f} m³/m³) using "
                f"Dr,0 = 1000 * (FC - VWC) * Zr ({rooting_depth_m:.2f} m) = {dr0:.2f} mm."
            ),
            provenance=DataSourceMetadata(
                source_name=measured_source_name or "Measured soil moisture input",
                source_type=DataSourceType.OBSERVED,
                retrieved_at=ts,
                source_record_id="OBSERVED-SOIL-VWC",
            ),
        )

    assert initial_scenario is not None
    if initial_scenario == InitialScenarioPreset.FIELD_CAPACITY:
        dr0 = 0.0
    elif initial_scenario == InitialScenarioPreset.HALF_TAW:
        dr0 = 0.5 * taw_mm
    elif initial_scenario == InitialScenarioPreset.AT_RAW_THRESHOLD:
        p_init = (
            adjust_depletion_fraction_p(base_p=base_depletion_fraction_p, etc_mm=first_day_etc_mm)
            if first_day_etc_mm is not None
            else base_depletion_fraction_p
        )
        dr0 = p_init * taw_mm
    else:
        raise ValueError(f"Unsupported initial_scenario: {initial_scenario}")

    return InitialSoilWaterCondition(
        source_type=InitialConditionSourceType.SCENARIO_ASSUMPTION,
        initial_depletion_mm=dr0,
        scenario_preset=initial_scenario,
        description=(
            f"Explicit scenario assumption '{initial_scenario.value}' (non-observational): "
            f"Dr,0 = {dr0:.2f} mm out of TAW = {taw_mm:.2f} mm."
        ),
        provenance=DataSourceMetadata(
            source_name=f"Explicit scenario assumption ({initial_scenario.value})",
            source_type=DataSourceType.ESTIMATED,
            retrieved_at=now_utc,
            source_record_id=f"SCENARIO-{initial_scenario.value.upper()}",
        ),
    )


def step_daily_soil_water_balance(
    *,
    target_date: dt_date,
    crop_id: str,
    rooting_depth_m: float,
    taw_mm: float,
    raw_mm: float,
    depletion_fraction_p: float,
    starting_depletion_mm: float,
    rainfall_mm: Optional[float],
    potential_etc_mm: Optional[float],
    runoff_mm: Optional[float] = None,
    capillary_rise_mm: Optional[float] = None,
    irrigation_mm: float = 0.0,
) -> DailySoilWaterBalance:
    """Advance root-zone depletion one day via FAO-56 Eq. 85 & Eq. 88 with strict mass conservation."""
    if not math.isfinite(starting_depletion_mm) or starting_depletion_mm < 0.0 or starting_depletion_mm > taw_mm + 1e-9:
        raise ValueError(
            f"starting_depletion_mm ({starting_depletion_mm}) must lie in [0, TAW={taw_mm}]; "
            "refusing to continue through invalid state."
        )

    if rainfall_mm is None or potential_etc_mm is None:
        missing_parts = []
        if rainfall_mm is None:
            missing_parts.append("rainfall")
        if potential_etc_mm is None:
            missing_parts.append("ETc")
        return DailySoilWaterBalance(
            date=target_date,
            crop_id=crop_id,
            rooting_depth_m=rooting_depth_m,
            taw_mm=taw_mm,
            raw_mm=raw_mm,
            depletion_fraction_p=depletion_fraction_p,
            rainfall_mm=rainfall_mm,
            potential_etc_mm=potential_etc_mm,
            starting_depletion_mm=starting_depletion_mm,
            stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
            status=SoilWaterCalculationStatus.UNAVAILABLE,
            status_reason=f"Required daily {', '.join(missing_parts)} missing; daily accounting skipped.",
            quality_flags=["MISSING_DAILY_FLUX_INPUTS"],
        )

    if not math.isfinite(rainfall_mm) or rainfall_mm < 0.0:
        raise ValueError(f"rainfall_mm must be finite and non-negative, got {rainfall_mm}")
    if not math.isfinite(potential_etc_mm) or potential_etc_mm < 0.0:
        raise ValueError(f"potential_etc_mm must be finite and non-negative, got {potential_etc_mm}")
    if not math.isfinite(irrigation_mm) or irrigation_mm < 0.0:
        raise ValueError(f"irrigation_mm must be finite and non-negative, got {irrigation_mm}")

    flags: List[str] = []

    if runoff_mm is not None:
        if not math.isfinite(runoff_mm) or runoff_mm < 0.0 or runoff_mm > rainfall_mm + 1e-9:
            raise ValueError(f"runoff_mm ({runoff_mm}) must be in [0, rainfall_mm={rainfall_mm}]")
        ro_val = min(rainfall_mm, runoff_mm)
        ro_modelled = True
    else:
        ro_val = 0.0
        ro_modelled = False
        flags.append("RUNOFF_SIMPLIFIED_ZERO_NO_CN_OR_SLOPE")

    if capillary_rise_mm is not None:
        if not math.isfinite(capillary_rise_mm) or capillary_rise_mm < 0.0:
            raise ValueError(f"capillary_rise_mm must be finite and non-negative, got {capillary_rise_mm}")
        cr_val = capillary_rise_mm
        cr_modelled = True
    else:
        cr_val = 0.0
        cr_modelled = False
        flags.append("CAPILLARY_RISE_SIMPLIFIED_ZERO_WATER_TABLE_UNKNOWN")

    if irrigation_mm > 0.0:
        flags.append("SIMULATED_IRRIGATION_APPLIED")

    infiltrated_rain = max(0.0, rainfall_mm - ro_val)
    tentative_dr = starting_depletion_mm - infiltrated_rain - irrigation_mm - cr_val + potential_etc_mm

    if tentative_dr < 0.0:
        dp_val = -tentative_dr
        ending_dr = 0.0
        unmet_etc = 0.0
        effective_etc = potential_etc_mm
        flags.append("DEEP_PERCOLATION_LOSS_FAO56_EQ88")
    elif tentative_dr > taw_mm:
        dp_val = 0.0
        unmet_etc = tentative_dr - taw_mm
        effective_etc = max(0.0, potential_etc_mm - unmet_etc)
        ending_dr = taw_mm
        flags.append("POTENTIAL_ETC_EXCEEDS_TAW_WATER_LIMITED_DEFICIT_ACCOUNTED")
    else:
        dp_val = 0.0
        unmet_etc = 0.0
        effective_etc = potential_etc_mm
        ending_dr = tentative_dr

    rain_lost_to_dp = min(infiltrated_rain, dp_val)
    effective_rain = max(0.0, infiltrated_rain - rain_lost_to_dp)
    net_water_input = (infiltrated_rain + irrigation_mm + cr_val) - (effective_etc + dp_val)

    # Mass conservation verification: ending_dr - starting_dr == effective_etc + dp_val + ro_val - rainfall_mm - irrigation_mm - cr_val
    actual_change = ending_dr - starting_depletion_mm
    flux_change = effective_etc + dp_val + ro_val - rainfall_mm - irrigation_mm - cr_val
    if abs(actual_change - flux_change) > 1e-6:
        raise AssertionError(
            f"Mass balance mismatch on {target_date}: dDr={actual_change:.8f} != fluxes={flux_change:.8f}"
        )

    remaining = calculate_remaining_available_water_mm(taw_mm=taw_mm, depletion_mm=ending_dr)
    stress_status = classify_stress_threshold(
        depletion_mm=ending_dr,
        raw_mm=raw_mm,
        taw_mm=taw_mm,
    )

    return DailySoilWaterBalance(
        date=target_date,
        crop_id=crop_id,
        rooting_depth_m=rooting_depth_m,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
        depletion_fraction_p=depletion_fraction_p,
        rainfall_mm=rainfall_mm,
        effective_rainfall_mm=effective_rain,
        runoff_mm=ro_val,
        runoff_modelled=ro_modelled,
        deep_percolation_mm=dp_val,
        capillary_rise_mm=cr_val,
        capillary_rise_modelled=cr_modelled,
        potential_etc_mm=potential_etc_mm,
        effective_etc_mm=effective_etc,
        unmet_atmospheric_etc_mm=unmet_etc,
        net_water_input_mm=net_water_input,
        starting_depletion_mm=starting_depletion_mm,
        ending_depletion_mm=ending_dr,
        remaining_available_water_mm=remaining,
        stress_threshold_status=stress_status,
        status=SoilWaterCalculationStatus.VALID,
        status_reason=None,
        quality_flags=flags,
    )


def _compute_period_soil_water_balance_with_inputs(
    *,
    crop_water: PeriodCropWaterSummary,
    soil_profile: Optional[ModelledSoilProfile],
    crop_profile: CropCoefficientProfile,
    rooting_profile: CropRootingProfile,
    override_hydraulics: Optional[SoilHydraulicProperties] = None,
    override_rooting_depth_m: Optional[float] = None,
    initial_depletion_mm: Optional[float] = None,
    measured_vwc_m3_m3: Optional[float] = None,
    measured_source_name: Optional[str] = None,
    measured_timestamp: Optional[datetime] = None,
    initial_scenario: Optional[InitialScenarioPreset] = None,
    calculated_at: Optional[datetime] = None,
) -> PeriodSoilWaterSummary:
    """Orchestrate multi-day root-zone water accounting using ETc, soil hydraulics, and rooting depth."""
    now_utc = calculated_at or datetime.now(timezone.utc)
    warnings: List[str] = []
    methods: List[str] = [
        "Saxton & Rawls (2006) Soil Water Characteristic Pedotransfer Function",
        "FAO-56 Chapter 8 Table 22 Rooting Depth & Eq. 83 Depletion Fraction p",
        EFFECTIVE_RAINFALL_METHOD,
    ]

    def _build_unavailable_period(
        flag: str,
        reason: str,
        *,
        hydraulics: Optional[SoilHydraulicProperties] = None,
        horizons: Optional[List[SoilHydraulicProperties]] = None,
    ) -> PeriodSoilWaterSummary:
        total_days = len(crop_water.daily_records)
        unavail_records = [
            DailySoilWaterBalance(
                date=rec.date,
                crop_id=crop_water.crop_id,
                rainfall_mm=rec.rainfall_mm,
                potential_etc_mm=rec.etc_mm if rec.status == CropWaterCalculationStatus.VALID else None,
                stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                status=SoilWaterCalculationStatus.UNAVAILABLE,
                status_reason=reason,
            )
            for rec in crop_water.daily_records
        ]
        return PeriodSoilWaterSummary(
            location=crop_water.location,
            crop_id=crop_water.crop_id,
            crop_name=crop_water.crop_name,
            planting_date=crop_water.planting_date,
            start_date=crop_water.start_date,
            end_date=crop_water.end_date,
            data_source_mode=crop_water.data_source_mode,
            valid_days=0,
            missing_days=total_days,
            completeness_pct=0.0,
            completeness_flag=flag,
            status_reason=reason,
            hydraulic_properties=hydraulics,
            horizon_hydraulics=horizons or [],
            rooting_profile=rooting_profile,
            daily_records=unavail_records,
            soil_source=(
                override_hydraulics.soil_input_provenance
                if override_hydraulics is not None
                else (soil_profile.source if soil_profile is not None else None)
            ),
            weather_source=crop_water.weather_source,
            kc_source=crop_water.kc_source,
            scientific_methods=methods,
            warnings=warnings,
            calculated_at=now_utc,
        )

    if not crop_water.daily_records:
        return _build_unavailable_period("UNAVAILABLE", "No daily crop-water records available.")

    # Resolve target maximum depth for soil integration so all horizons needed in the window are checked.
    daily_zr_list: List[Optional[float]] = []
    zr_reasons: List[str] = []
    for rec in crop_water.daily_records:
        zr, zr_note = calculate_effective_rooting_depth(
            rooting_profile=rooting_profile,
            crop_profile=crop_profile,
            target_date=rec.date,
            planting_date=crop_water.planting_date,
            override_rooting_depth_m=override_rooting_depth_m,
        )
        daily_zr_list.append(zr)
        zr_reasons.append(zr_note)

    valid_zrs = [z for z in daily_zr_list if z is not None]
    if not valid_zrs:
        reason = zr_reasons[0] if zr_reasons else "Planting date required to resolve rooting depth."
        return _build_unavailable_period("MISSING_CALENDAR", reason)

    max_window_zr = max(valid_zrs)
    if override_hydraulics is not None:
        if override_hydraulics.status != SoilWaterCalculationStatus.VALID:
            return _build_unavailable_period(
                "HYDRAULICS_UNAVAILABLE",
                override_hydraulics.status_reason or "User hydraulic override is unavailable.",
                hydraulics=override_hydraulics,
            )
        integrated_hydraulics = override_hydraulics
        horizon_hydraulics = [override_hydraulics]
        warnings.append("Using explicit user-supplied soil hydraulic properties (override).")
    else:
        if soil_profile is None:
            return _build_unavailable_period(
                "SOIL_PROFILE_UNAVAILABLE",
                "Modelled soil profile unavailable for hydraulic property estimation.",
            )
        integrated_hydraulics, horizon_hydraulics = integrate_root_zone_hydraulics(
            soil_profile, max_window_zr
        )
        if integrated_hydraulics.status != SoilWaterCalculationStatus.VALID:
            return _build_unavailable_period(
                "HYDRAULICS_UNAVAILABLE",
                integrated_hydraulics.status_reason or "Soil hydraulic properties unavailable.",
                hydraulics=integrated_hydraulics,
                horizons=horizon_hydraulics,
            )
        warnings.append(
            "SoilGrids properties are gridded modelled estimates (250 m) transformed via "
            "Saxton & Rawls (2006), not in-situ field measurements."
        )

    assert integrated_hydraulics.field_capacity_m3_m3 is not None
    assert integrated_hydraulics.wilting_point_m3_m3 is not None
    fc = integrated_hydraulics.field_capacity_m3_m3
    wp = integrated_hydraulics.wilting_point_m3_m3

    first_valid_idx = next((idx for idx, z in enumerate(daily_zr_list) if z is not None), None)
    assert first_valid_idx is not None
    first_zr = daily_zr_list[first_valid_idx]
    assert first_zr is not None
    first_taw = calculate_taw_mm(field_capacity_m3_m3=fc, wilting_point_m3_m3=wp, rooting_depth_m=first_zr)
    first_etc = (
        crop_water.daily_records[first_valid_idx].etc_mm
        if crop_water.daily_records[first_valid_idx].status == CropWaterCalculationStatus.VALID
        else None
    )

    try:
        initial_condition = resolve_initial_soil_water_condition(
            taw_mm=first_taw,
            field_capacity_m3_m3=fc,
            wilting_point_m3_m3=wp,
            rooting_depth_m=first_zr,
            base_depletion_fraction_p=rooting_profile.base_depletion_fraction_p,
            first_day_etc_mm=first_etc,
            initial_depletion_mm=initial_depletion_mm,
            measured_vwc_m3_m3=measured_vwc_m3_m3,
            measured_source_name=measured_source_name,
            measured_timestamp=measured_timestamp,
            initial_scenario=initial_scenario,
            evaluated_at=now_utc,
        )
    except ValueError as exc:
        return _build_unavailable_period(
            "MISSING_INITIAL_CONDITION",
            str(exc),
            hydraulics=integrated_hydraulics,
            horizons=horizon_hydraulics,
        )

    warnings.append(
        "Surface runoff and groundwater capillary rise are simplified to 0.0 mm when site "
        "Curve Number / slope and water-table depth observations are absent."
    )
    if crop_water.crop_id == "rice":
        warnings.append(
            "For rice, FAO-56 Table 22 p = 0.20 reflects saturated/puddled threshold assumptions; "
            "standing paddy ponding depth is not simulated."
        )

    daily_outputs: List[DailySoilWaterBalance] = []
    current_dr: Optional[float] = initial_condition.initial_depletion_mm
    sequential_broken = False
    break_reason = ""

    for idx, cw_rec in enumerate(crop_water.daily_records):
        zr = daily_zr_list[idx]
        etc_val = cw_rec.etc_mm if cw_rec.status == CropWaterCalculationStatus.VALID else None
        rain_val = cw_rec.rainfall_mm

        if sequential_broken or current_dr is None:
            daily_outputs.append(
                DailySoilWaterBalance(
                    date=cw_rec.date,
                    crop_id=crop_water.crop_id,
                    rooting_depth_m=zr,
                    rainfall_mm=rain_val,
                    potential_etc_mm=etc_val,
                    stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                    status=SoilWaterCalculationStatus.UNAVAILABLE,
                    status_reason=break_reason or "Sequential daily accounting halted by prior unavailable day.",
                    quality_flags=["SEQUENTIAL_CHAIN_INTERRUPTED"],
                )
            )
            continue

        if zr is None:
            daily_outputs.append(
                DailySoilWaterBalance(
                    date=cw_rec.date,
                    crop_id=crop_water.crop_id,
                    rainfall_mm=rain_val,
                    potential_etc_mm=etc_val,
                    stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                    status=SoilWaterCalculationStatus.UNAVAILABLE,
                    status_reason=zr_reasons[idx],
                    quality_flags=["ROOTING_DEPTH_UNAVAILABLE"],
                )
            )
            continue

        day_taw = calculate_taw_mm(field_capacity_m3_m3=fc, wilting_point_m3_m3=wp, rooting_depth_m=zr)
        if etc_val is None or rain_val is None:
            missing_parts = []
            if rain_val is None:
                missing_parts.append("rainfall")
            if etc_val is None:
                missing_parts.append("ETc")
            reason = f"Missing daily {', '.join(missing_parts)} prevents depletion continuity."
            daily_outputs.append(
                DailySoilWaterBalance(
                    date=cw_rec.date,
                    crop_id=crop_water.crop_id,
                    rooting_depth_m=zr,
                    taw_mm=day_taw,
                    rainfall_mm=rain_val,
                    potential_etc_mm=etc_val,
                    starting_depletion_mm=current_dr,
                    stress_threshold_status=SoilWaterStressStatus.UNAVAILABLE,
                    status=SoilWaterCalculationStatus.UNAVAILABLE,
                    status_reason=reason,
                    quality_flags=["MISSING_DAILY_FLUX_INPUTS"],
                )
            )
            sequential_broken = True
            break_reason = f"Previous day ({cw_rec.date.isoformat()}) failed accounting: {reason}"
            current_dr = None
            continue

        day_p = adjust_depletion_fraction_p(
            base_p=rooting_profile.base_depletion_fraction_p,
            etc_mm=etc_val,
        )
        day_raw = calculate_raw_mm(taw_mm=day_taw, depletion_fraction_p=day_p)

        step_res = step_daily_soil_water_balance(
            target_date=cw_rec.date,
            crop_id=crop_water.crop_id,
            rooting_depth_m=zr,
            taw_mm=day_taw,
            raw_mm=day_raw,
            depletion_fraction_p=day_p,
            starting_depletion_mm=current_dr,
            rainfall_mm=rain_val,
            potential_etc_mm=etc_val,
        )
        daily_outputs.append(step_res)
        current_dr = step_res.ending_depletion_mm

    valid_days_list = [d for d in daily_outputs if d.status == SoilWaterCalculationStatus.VALID]
    valid_days = len(valid_days_list)
    total_days = len(daily_outputs)
    missing_days = total_days - valid_days
    completeness_pct = (valid_days / total_days * 100.0) if total_days > 0 else 0.0

    if valid_days == total_days and total_days > 0:
        completeness_flag = "COMPLETE"
        status_reason = None
    elif valid_days > 0:
        completeness_flag = "PARTIAL"
        status_reason = f"{missing_days} of {total_days} days could not be evaluated in sequential soil water accounting."
    else:
        completeness_flag = "UNAVAILABLE"
        first_reason = next((d.status_reason for d in daily_outputs if d.status_reason), None)
        status_reason = first_reason or "No valid daily soil-water balance days evaluated."

    crossed_dates = [
        d.date
        for d in valid_days_list
        if d.stress_threshold_status == SoilWaterStressStatus.THRESHOLD_CROSSED
    ]

    last_valid = valid_days_list[-1] if valid_days_list else None
    return PeriodSoilWaterSummary(
        location=crop_water.location,
        crop_id=crop_water.crop_id,
        crop_name=crop_water.crop_name,
        planting_date=crop_water.planting_date,
        start_date=crop_water.start_date,
        end_date=crop_water.end_date,
        data_source_mode=crop_water.data_source_mode,
        valid_days=valid_days,
        missing_days=missing_days,
        completeness_pct=completeness_pct,
        completeness_flag=completeness_flag,
        status_reason=status_reason,
        initial_depletion_mm=initial_condition.initial_depletion_mm,
        final_depletion_mm=last_valid.ending_depletion_mm if last_valid else None,
        initial_condition=initial_condition,
        cumulative_rainfall_mm=sum(d.rainfall_mm for d in valid_days_list if d.rainfall_mm is not None)
        if valid_days_list
        else None,
        cumulative_effective_rainfall_mm=sum(
            d.effective_rainfall_mm for d in valid_days_list if d.effective_rainfall_mm is not None
        )
        if valid_days_list
        else None,
        cumulative_runoff_mm=sum(d.runoff_mm for d in valid_days_list if d.runoff_mm is not None)
        if valid_days_list
        else None,
        cumulative_deep_percolation_mm=sum(
            d.deep_percolation_mm for d in valid_days_list if d.deep_percolation_mm is not None
        )
        if valid_days_list
        else None,
        cumulative_etc_mm=sum(d.potential_etc_mm for d in valid_days_list if d.potential_etc_mm is not None)
        if valid_days_list
        else None,
        cumulative_effective_etc_mm=sum(
            d.effective_etc_mm for d in valid_days_list if d.effective_etc_mm is not None
        )
        if valid_days_list
        else None,
        cumulative_unmet_etc_mm=sum(
            d.unmet_atmospheric_etc_mm for d in valid_days_list if d.unmet_atmospheric_etc_mm is not None
        )
        if valid_days_list
        else None,
        final_taw_mm=last_valid.taw_mm if last_valid else None,
        final_raw_mm=last_valid.raw_mm if last_valid else None,
        final_remaining_available_water_mm=last_valid.remaining_available_water_mm if last_valid else None,
        stress_threshold_crossing_days=len(crossed_dates),
        potential_stress_crossed_dates=crossed_dates,
        hydraulic_properties=integrated_hydraulics,
        horizon_hydraulics=horizon_hydraulics,
        rooting_profile=rooting_profile,
        daily_records=daily_outputs,
        soil_source=integrated_hydraulics.soil_input_provenance,
        weather_source=crop_water.weather_source,
        kc_source=crop_water.kc_source,
        scientific_methods=methods,
        warnings=warnings,
        calculated_at=now_utc,
    )
