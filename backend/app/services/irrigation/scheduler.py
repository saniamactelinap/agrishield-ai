"""Daily root-zone irrigation simulation scheduler reusing Step 11 water accounting."""

from datetime import date as dt_date
from datetime import datetime, timezone
import math
from typing import List, Optional

from app.schemas.common import DataSourceType
from app.schemas.irrigation import (
    DailyIrrigationSchedulePoint,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationSchedule,
    IrrigationTriggerStatus,
)
from app.schemas.soil_water import PeriodSoilWaterSummary, SoilWaterCalculationStatus
from app.services.irrigation.requirement import (
    calculate_gross_irrigation_depth,
    calculate_net_irrigation_requirement,
)
from app.services.irrigation.trigger import evaluate_irrigation_trigger
from app.services.soil_water.water_accounting import step_daily_soil_water_balance


def build_irrigation_schedule(
    *,
    soil_water: PeriodSoilWaterSummary,
    efficiency: Optional[IrrigationEfficiency] = None,
    target_depletion_mm: Optional[float] = None,
    safety_margin_mm: float = 0.0,
    include_rainfall: bool = True,
    evaluated_at: Optional[datetime] = None,
) -> IrrigationSchedule:
    """Simulate daily depletion, trigger checks, and replenishment across a PeriodSoilWaterSummary.

    Reuses Step 11's FAO-56 daily water accounting (`step_daily_soil_water_balance`) directly,
    tracking simulated irrigation separately from observed/forecast weather inputs.
    """
    if not math.isfinite(safety_margin_mm) or safety_margin_mm < 0.0:
        raise ValueError(f"safety_margin_mm must be finite and non-negative, got {safety_margin_mm}")
    if target_depletion_mm is not None and (
        not math.isfinite(target_depletion_mm) or target_depletion_mm < 0.0
    ):
        raise ValueError(
            f"target_depletion_mm must be finite and non-negative, got {target_depletion_mm}"
        )

    now_utc = evaluated_at or datetime.now(timezone.utc)
    weather_source_type = soil_water.weather_source.source_type
    warnings = list(soil_water.warnings)
    assumptions: List[str] = [
        "Trigger condition evaluates daily pre-irrigation depletion Dr against RAW (Dr > max(0, RAW - safety_margin)).",
        "Simulated irrigation events are modelled scenario actions rather than verified field applications or water-supply guarantees.",
    ]
    if target_depletion_mm is not None:
        target_desc = "User-configured target depletion (explicit policy)"
        assumptions.append(
            f"Replenishment target fixed at Dr_target = {target_depletion_mm:.2f} mm (rather than defaulting to field capacity)."
        )
    else:
        target_desc = "Default management target: Readily Available Water threshold (RAW)"
        assumptions.append(
            "Replenishment target defaults to each day's RAW threshold (conservative non-FC replenishment)."
        )

    if not include_rainfall:
        assumptions.append(
            "Precipitation excluded (set to 0.0 mm in this zero-rain comparison scenario only)."
        )
    elif weather_source_type == DataSourceType.FORECAST:
        warnings.append(
            f"Schedule incorporates {soil_water.weather_source.source_name} FORECAST rainfall; "
            "forecast precipitation is uncertain and not an observed field measurement."
        )

    if efficiency is None or efficiency.status != IrrigationCalculationStatus.VALID:
        warnings.append(
            "Application efficiency unavailable; simulated gross irrigation depths and application losses remain unavailable."
        )

    points: List[DailyIrrigationSchedulePoint] = []
    planned_dates: List[dt_date] = []
    sim_dr: Optional[float] = soil_water.initial_depletion_mm
    sequential_broken = sim_dr is None
    break_reason = (
        soil_water.status_reason
        or "Initial soil-water depletion unavailable; sequential scheduling cannot proceed."
    )

    eff_fraction = (
        efficiency.efficiency_fraction
        if efficiency is not None and efficiency.status == IrrigationCalculationStatus.VALID
        else None
    )

    for rec in soil_water.daily_records:
        point_rain_type = DataSourceType.ESTIMATED if not include_rainfall else weather_source_type

        if sequential_broken or sim_dr is None:
            points.append(
                DailyIrrigationSchedulePoint(
                    date=rec.date,
                    crop_id=rec.crop_id,
                    rooting_depth_m=rec.rooting_depth_m,
                    taw_mm=rec.taw_mm,
                    raw_mm=rec.raw_mm,
                    rainfall_mm=rec.rainfall_mm,
                    rainfall_source_type=point_rain_type,
                    effective_rainfall_mm=None,
                    potential_etc_mm=rec.potential_etc_mm,
                    trigger_status=IrrigationTriggerStatus.UNAVAILABLE,
                    irrigation_event_planned=False,
                    status=IrrigationCalculationStatus.UNAVAILABLE,
                    status_reason=break_reason,
                    quality_flags=["SEQUENTIAL_SCHEDULE_INTERRUPTED"],
                )
            )
            continue

        if (
            rec.status != SoilWaterCalculationStatus.VALID
            or rec.rooting_depth_m is None
            or rec.taw_mm is None
            or rec.raw_mm is None
            or rec.depletion_fraction_p is None
            or rec.rainfall_mm is None
            or rec.potential_etc_mm is None
        ):
            reason = rec.status_reason or f"Missing required daily soil/weather inputs on {rec.date.isoformat()}."
            points.append(
                DailyIrrigationSchedulePoint(
                    date=rec.date,
                    crop_id=rec.crop_id,
                    rooting_depth_m=rec.rooting_depth_m,
                    taw_mm=rec.taw_mm,
                    raw_mm=rec.raw_mm,
                    rainfall_mm=rec.rainfall_mm,
                    rainfall_source_type=point_rain_type,
                    potential_etc_mm=rec.potential_etc_mm,
                    starting_depletion_mm=sim_dr,
                    trigger_status=IrrigationTriggerStatus.UNAVAILABLE,
                    irrigation_event_planned=False,
                    status=IrrigationCalculationStatus.UNAVAILABLE,
                    status_reason=reason,
                    quality_flags=["MISSING_DAILY_SCHEDULING_INPUTS"],
                )
            )
            sequential_broken = True
            break_reason = f"Scheduling halted after unavailable inputs on {rec.date.isoformat()}: {reason}"
            sim_dr = None
            continue

        # Validate explicit target_depletion_mm against today's TAW before stepping
        if target_depletion_mm is not None and target_depletion_mm > rec.taw_mm + 1e-9:
            raise ValueError(
                f"target_depletion_mm ({target_depletion_mm:.2f} mm) exceeds root-zone TAW "
                f"({rec.taw_mm:.2f} mm) on {rec.date.isoformat()}."
            )

        day_rain = 0.0 if not include_rainfall else rec.rainfall_mm
        runoff_in = rec.runoff_mm if (include_rainfall and rec.runoff_modelled) else None
        cr_in = rec.capillary_rise_mm if rec.capillary_rise_modelled else None

        # Pre-irrigation root-zone update via Step 11 accounting
        pre_step = step_daily_soil_water_balance(
            target_date=rec.date,
            crop_id=rec.crop_id,
            rooting_depth_m=rec.rooting_depth_m,
            taw_mm=rec.taw_mm,
            raw_mm=rec.raw_mm,
            depletion_fraction_p=rec.depletion_fraction_p,
            starting_depletion_mm=sim_dr,
            rainfall_mm=day_rain,
            potential_etc_mm=rec.potential_etc_mm,
            runoff_mm=runoff_in,
            capillary_rise_mm=cr_in,
            irrigation_mm=0.0,
        )
        assert pre_step.ending_depletion_mm is not None

        pre_dr = pre_step.ending_depletion_mm
        trigger = evaluate_irrigation_trigger(
            target_date=rec.date,
            crop_id=rec.crop_id,
            depletion_mm=pre_dr,
            raw_mm=rec.raw_mm,
            taw_mm=rec.taw_mm,
            safety_margin_mm=safety_margin_mm,
        )

        day_flags = list(pre_step.quality_flags)
        if not include_rainfall:
            day_flags.append("ZERO_RAINFALL_ASSUMPTION_SCENARIO")
        elif weather_source_type == DataSourceType.FORECAST:
            day_flags.append("FORECAST_RAINFALL_INPUT")

        net_applied = 0.0
        gross_applied: Optional[float] = 0.0 if eff_fraction is not None else None
        loss_applied: Optional[float] = 0.0 if eff_fraction is not None else None
        planned = False
        post_step = pre_step

        if trigger.status == IrrigationTriggerStatus.IRRIGATION_TRIGGERED:
            req = calculate_net_irrigation_requirement(
                target_date=rec.date,
                crop_id=rec.crop_id,
                current_depletion_mm=pre_dr,
                taw_mm=rec.taw_mm,
                raw_mm=rec.raw_mm,
                target_depletion_mm=target_depletion_mm,
                evaluated_at=now_utc,
            )
            net_applied = req.net_irrigation_mm or 0.0
            if net_applied > 0.0:
                planned = True
                planned_dates.append(rec.date)
                post_step = step_daily_soil_water_balance(
                    target_date=rec.date,
                    crop_id=rec.crop_id,
                    rooting_depth_m=rec.rooting_depth_m,
                    taw_mm=rec.taw_mm,
                    raw_mm=rec.raw_mm,
                    depletion_fraction_p=rec.depletion_fraction_p,
                    starting_depletion_mm=sim_dr,
                    rainfall_mm=day_rain,
                    potential_etc_mm=rec.potential_etc_mm,
                    runoff_mm=runoff_in,
                    capillary_rise_mm=cr_in,
                    irrigation_mm=net_applied,
                )
                day_flags.append("SIMULATED_IRRIGATION_EVENT")
                if eff_fraction is not None:
                    gross_applied, loss_applied = calculate_gross_irrigation_depth(
                        net_irrigation_mm=net_applied,
                        application_efficiency=eff_fraction,
                    )

        points.append(
            DailyIrrigationSchedulePoint(
                date=rec.date,
                crop_id=rec.crop_id,
                rooting_depth_m=rec.rooting_depth_m,
                taw_mm=rec.taw_mm,
                raw_mm=rec.raw_mm,
                rainfall_mm=day_rain,
                rainfall_source_type=point_rain_type,
                effective_rainfall_mm=post_step.effective_rainfall_mm,
                potential_etc_mm=rec.potential_etc_mm,
                starting_depletion_mm=sim_dr,
                pre_irrigation_depletion_mm=pre_dr,
                trigger_status=trigger.status,
                irrigation_event_planned=planned,
                simulated_net_irrigation_mm=net_applied,
                simulated_gross_irrigation_mm=gross_applied,
                simulated_application_loss_mm=loss_applied,
                ending_depletion_mm=post_step.ending_depletion_mm,
                remaining_available_water_mm=post_step.remaining_available_water_mm,
                status=IrrigationCalculationStatus.VALID,
                status_reason=None,
                quality_flags=day_flags,
            )
        )
        sim_dr = post_step.ending_depletion_mm

    valid_pts = [p for p in points if p.status == IrrigationCalculationStatus.VALID]
    valid_days = len(valid_pts)
    total_days = len(points)
    missing_days = total_days - valid_days
    completeness_pct = (valid_days / total_days * 100.0) if total_days > 0 else 0.0

    if valid_days == total_days and total_days > 0:
        completeness_flag = "COMPLETE"
    elif valid_days > 0:
        completeness_flag = "PARTIAL"
    else:
        completeness_flag = "UNAVAILABLE"

    total_net = sum(p.simulated_net_irrigation_mm for p in valid_pts if p.simulated_net_irrigation_mm is not None) if valid_pts else None
    total_gross = (
        sum(p.simulated_gross_irrigation_mm for p in valid_pts if p.simulated_gross_irrigation_mm is not None)
        if (valid_pts and eff_fraction is not None)
        else None
    )
    total_loss = (
        sum(p.simulated_application_loss_mm for p in valid_pts if p.simulated_application_loss_mm is not None)
        if (valid_pts and eff_fraction is not None)
        else None
    )

    return IrrigationSchedule(
        start_date=soil_water.start_date,
        end_date=soil_water.end_date,
        potential_irrigation_dates=planned_dates,
        trigger_threshold_description=(
            f"Depletion > RAW - {safety_margin_mm:.2f} mm"
            if safety_margin_mm > 0.0
            else "Depletion > RAW (Readily Available Water)"
        ),
        target_depletion_mm=target_depletion_mm,
        target_depletion_source=target_desc,
        daily_records=points,
        total_net_irrigation_mm=total_net,
        total_gross_irrigation_mm=total_gross,
        total_application_loss_mm=total_loss,
        total_rainfall_mm=sum(p.rainfall_mm for p in valid_pts if p.rainfall_mm is not None) if valid_pts else None,
        total_effective_rainfall_mm=sum(
            p.effective_rainfall_mm for p in valid_pts if p.effective_rainfall_mm is not None
        )
        if valid_pts
        else None,
        total_etc_mm=sum(p.potential_etc_mm for p in valid_pts if p.potential_etc_mm is not None) if valid_pts else None,
        valid_days=valid_days,
        missing_days=missing_days,
        completeness_pct=completeness_pct,
        completeness_flag=completeness_flag,
        warnings=warnings,
        scientific_assumptions=assumptions,
    )
