"""Daily irrigation demand-to-supply scheduler preventing double allocation across finite pools."""

from dataclasses import dataclass
from datetime import date as dt_date
import math
from typing import Dict, List, Optional

from app.schemas.irrigation import IrrigationCalculationStatus, IrrigationRecommendationResponse
from app.schemas.water_supply import (
    DailyWaterSupplyPoint,
    WaterAvailabilityStatus,
    WaterDeliveryConstraint,
)
from app.services.water_supply.availability import (
    AvailabilitySummary,
    _limit_active_on_date,
    depth_mm_to_volume_m3,
)


@dataclass
class DailySupplyScheduleResult:
    """Result container from daily demand-to-supply reconciliation."""

    daily_points: List[DailyWaterSupplyPoint]
    shortage_dates: List[dt_date]
    first_shortage_date: Optional[dt_date]
    valid_days: int
    missing_days: int
    completeness_pct: float
    completeness_flag: str
    warnings: List[str]


def build_daily_supply_schedule(
    *,
    irrigation: IrrigationRecommendationResponse,
    availability: AvailabilitySummary,
    irrigated_area_ha: Optional[float],
    delivery_constraint: Optional[WaterDeliveryConstraint] = None,
) -> DailySupplyScheduleResult:
    """Reconcile daily irrigation demand against verified flows, finite pools, and allocation caps.

    Ensures:
      - Stored volumes are decremented as consumed (no double counting across days).
      - Daily allocation limits, operating limits, and delivery rate caps are respected.
      - Missing daily irrigation records remain explicitly UNAVAILABLE rather than zero-filled.
      - Does not simulate physical pump or canal gate actuation.
    """
    conveyance_eff = (
        delivery_constraint.conveyance_efficiency
        if delivery_constraint is not None
        else None
    )
    max_delivery_source_day: Optional[float] = None
    if (
        delivery_constraint is not None
        and delivery_constraint.max_delivery_rate_m3_day is not None
        and conveyance_eff is not None
    ):
        max_delivery_source_day = delivery_constraint.max_delivery_rate_m3_day / conveyance_eff

    # Initialize stateful remaining balances for finite stored pools and period caps
    remaining_stored: Dict[str, float] = {
        u.source_id: u.stored_pool_m3
        for u in availability.source_units
        if u.stored_pool_m3 is not None
    }
    remaining_unit_period: Dict[str, Optional[float]] = {
        u.source_id: u.period_allocation_cap_m3 for u in availability.source_units
    }
    global_period_caps = [
        lim.max_total_volume_m3
        for lim in availability.global_allocation_limits
        if lim.max_total_volume_m3 is not None
    ]
    remaining_global_period: Optional[float] = min(global_period_caps) if global_period_caps else None

    points: List[DailyWaterSupplyPoint] = []
    shortage_dates: List[dt_date] = []
    first_shortage: Optional[dt_date] = None
    warnings: List[str] = list(availability.warnings)

    for day_pt in irrigation.schedule.daily_records:
        if day_pt.status != IrrigationCalculationStatus.VALID:
            points.append(
                DailyWaterSupplyPoint(
                    date=day_pt.date,
                    net_demand_mm=day_pt.simulated_net_irrigation_mm,
                    field_gross_demand_mm=day_pt.simulated_gross_irrigation_mm,
                    remaining_stored_volume_m3=sum(remaining_stored.values()) if remaining_stored else None,
                    status=WaterAvailabilityStatus.UNAVAILABLE,
                    status_reason=day_pt.status_reason or "Daily irrigation demand unavailable.",
                    quality_flags=["MISSING_DAILY_IRRIGATION_SCHEDULE"],
                )
            )
            continue

        net_mm = day_pt.simulated_net_irrigation_mm or 0.0
        gross_mm = day_pt.simulated_gross_irrigation_mm

        if availability.status == WaterAvailabilityStatus.EXPIRED_DATA:
            points.append(
                DailyWaterSupplyPoint(
                    date=day_pt.date,
                    net_demand_mm=net_mm,
                    field_gross_demand_mm=gross_mm,
                    status=WaterAvailabilityStatus.EXPIRED_DATA,
                    status_reason=availability.status_reason,
                    quality_flags=["EXPIRED_SUPPLY_DATA"],
                )
            )
            continue

        # Resolve required source withdrawal on day d
        if net_mm == 0.0:
            required_m3: Optional[float] = 0.0
        elif gross_mm is None or irrigated_area_ha is None or conveyance_eff is None:
            required_m3 = None
        else:
            field_gross_m3 = depth_mm_to_volume_m3(depth_mm=gross_mm, irrigated_area_ha=irrigated_area_ha)
            required_m3 = field_gross_m3 / conveyance_eff

        if required_m3 is None:
            points.append(
                DailyWaterSupplyPoint(
                    date=day_pt.date,
                    net_demand_mm=net_mm,
                    field_gross_demand_mm=gross_mm,
                    remaining_stored_volume_m3=sum(remaining_stored.values()) if remaining_stored else None,
                    status=WaterAvailabilityStatus.UNAVAILABLE,
                    status_reason=(
                        "Cannot evaluate required source withdrawal (missing irrigated_area_ha, "
                        "application efficiency, or conveyance efficiency)."
                    ),
                    quality_flags=["MISSING_WITHDRAWAL_PARAMETERS"],
                )
            )
            continue

        if availability.status != WaterAvailabilityStatus.AVAILABLE and required_m3 > 0.0:
            points.append(
                DailyWaterSupplyPoint(
                    date=day_pt.date,
                    net_demand_mm=net_mm,
                    field_gross_demand_mm=gross_mm,
                    required_withdrawal_m3=required_m3,
                    status=WaterAvailabilityStatus.UNAVAILABLE,
                    status_reason=availability.status_reason,
                    quality_flags=["SUPPLY_UNAVAILABLE"],
                )
            )
            continue

        # Determine today's eligible withdrawal across sources (flow first, then stored pools)
        day_flags: List[str] = []
        eligible_flow_by_unit: Dict[str, float] = {}
        eligible_store_by_unit: Dict[str, float] = {}

        for unit in availability.source_units:
            unit_daily_caps = [
                lim.max_daily_volume_m3_day
                for lim in unit.daily_allocation_limits
                if lim.max_daily_volume_m3_day is not None and _limit_active_on_date(lim, day_pt.date)
            ]
            if unit.daily_operating_limit_m3_day is not None:
                unit_daily_caps.append(unit.daily_operating_limit_m3_day)

            unit_cap: float = min(unit_daily_caps) if unit_daily_caps else math.inf
            rem_per = remaining_unit_period[unit.source_id]
            if rem_per is not None:
                unit_cap = min(unit_cap, rem_per)

            flow_avail = min(unit.daily_flow_m3_day, unit_cap)
            rem_cap_after_flow = max(0.0, unit_cap - flow_avail) if math.isfinite(unit_cap) else math.inf
            store_rem = remaining_stored.get(unit.source_id, 0.0)
            store_avail = min(store_rem, rem_cap_after_flow)

            eligible_flow_by_unit[unit.source_id] = flow_avail
            eligible_store_by_unit[unit.source_id] = store_avail

        day_eligible_total = sum(eligible_flow_by_unit.values()) + sum(eligible_store_by_unit.values())

        # Apply active global daily allocation caps & delivery rate cap
        global_daily_caps = [
            lim.max_daily_volume_m3_day
            for lim in availability.global_allocation_limits
            if lim.max_daily_volume_m3_day is not None and _limit_active_on_date(lim, day_pt.date)
        ]
        if global_daily_caps:
            day_eligible_total = min(day_eligible_total, min(global_daily_caps))
            day_flags.append("GLOBAL_DAILY_ALLOCATION_CAP_APPLIED")
        if remaining_global_period is not None:
            day_eligible_total = min(day_eligible_total, remaining_global_period)
        if max_delivery_source_day is not None:
            day_eligible_total = min(day_eligible_total, max_delivery_source_day)
            day_flags.append("DELIVERY_RATE_CAP_APPLIED")

        # Allocate demand carefully: consume non-storable daily flows first, then finite stored pools
        allocated = min(required_m3, day_eligible_total)
        to_withdraw = allocated

        for unit in availability.source_units:
            if to_withdraw <= 1e-12:
                break
            take_flow = min(to_withdraw, eligible_flow_by_unit[unit.source_id])
            to_withdraw -= take_flow
            if remaining_unit_period[unit.source_id] is not None:
                remaining_unit_period[unit.source_id] = max(
                    0.0, (remaining_unit_period[unit.source_id] or 0.0) - take_flow
                )

        for unit in availability.source_units:
            if to_withdraw <= 1e-12:
                break
            take_store = min(to_withdraw, eligible_store_by_unit[unit.source_id])
            to_withdraw -= take_store
            if unit.source_id in remaining_stored:
                remaining_stored[unit.source_id] = max(0.0, remaining_stored[unit.source_id] - take_store)
            if remaining_unit_period[unit.source_id] is not None:
                remaining_unit_period[unit.source_id] = max(
                    0.0, (remaining_unit_period[unit.source_id] or 0.0) - take_store
                )

        if remaining_global_period is not None:
            remaining_global_period = max(0.0, remaining_global_period - allocated)

        shortage = max(0.0, required_m3 - allocated)
        rem_store_total = sum(remaining_stored.values()) if remaining_stored else None

        if required_m3 == 0.0 or shortage <= 1e-9:
            day_status = WaterAvailabilityStatus.SUFFICIENT
            reason = None
        elif allocated > 1e-9:
            day_status = WaterAvailabilityStatus.PARTIALLY_AVAILABLE
            reason = (
                f"Supply constraint shortfall of {shortage:.2f} m³ "
                f"(required {required_m3:.2f} m³, eligible {day_eligible_total:.2f} m³)."
            )
            shortage_dates.append(day_pt.date)
            if first_shortage is None:
                first_shortage = day_pt.date
            day_flags.append("DAILY_SUPPLY_SHORTFALL")
        else:
            day_status = WaterAvailabilityStatus.INSUFFICIENT
            reason = f"Zero eligible supply available against {required_m3:.2f} m³ demand."
            shortage_dates.append(day_pt.date)
            if first_shortage is None:
                first_shortage = day_pt.date
            day_flags.append("DAILY_SUPPLY_EXHAUSTED")

        points.append(
            DailyWaterSupplyPoint(
                date=day_pt.date,
                net_demand_mm=net_mm,
                field_gross_demand_mm=gross_mm,
                required_withdrawal_m3=required_m3,
                available_supply_m3=day_eligible_total if availability.status == WaterAvailabilityStatus.AVAILABLE else None,
                allocated_supply_m3=allocated,
                shortage_m3=shortage,
                remaining_stored_volume_m3=rem_store_total,
                status=day_status,
                status_reason=reason,
                quality_flags=day_flags,
            )
        )

    valid_days = sum(
        1
        for p in points
        if p.status
        in (
            WaterAvailabilityStatus.SUFFICIENT,
            WaterAvailabilityStatus.PARTIALLY_AVAILABLE,
            WaterAvailabilityStatus.INSUFFICIENT,
        )
    )
    total_days = len(points)
    missing_days = total_days - valid_days
    completeness_pct = (valid_days / total_days * 100.0) if total_days > 0 else 0.0
    if valid_days == total_days and total_days > 0:
        flag = "COMPLETE"
    elif valid_days > 0:
        flag = "PARTIAL"
    else:
        flag = "UNAVAILABLE"

    return DailySupplyScheduleResult(
        daily_points=points,
        shortage_dates=shortage_dates,
        first_shortage_date=first_shortage,
        valid_days=valid_days,
        missing_days=missing_days,
        completeness_pct=completeness_pct,
        completeness_flag=flag,
        warnings=warnings,
    )
