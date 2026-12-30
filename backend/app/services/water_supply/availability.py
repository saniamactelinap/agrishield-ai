"""Supply calculation engine converting verified water sources, flows, and limits into usable supply."""

from dataclasses import dataclass, field
from datetime import date as dt_date
from datetime import datetime, timedelta, timezone
import math
from typing import Dict, List, Optional, Tuple

from app.schemas.water_supply import (
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeliveryConstraint,
    WaterSource,
    WaterSupplyRecord,
)
from app.services.water_supply.source_registry import WaterSourceRegistry

MM_PER_M3_PER_HA_FACTOR = 10.0  # 1 mm depth over 1 ha (10,000 m²) = 10 m³


def depth_mm_to_volume_m3(*, depth_mm: float, irrigated_area_ha: float) -> float:
    """Convert water depth (mm) over an irrigated area (ha) to volume (m³)."""
    if not math.isfinite(depth_mm) or depth_mm < 0.0:
        raise ValueError(f"depth_mm must be finite and non-negative, got {depth_mm}")
    if not math.isfinite(irrigated_area_ha) or irrigated_area_ha <= 0.0:
        raise ValueError(f"irrigated_area_ha must be finite and positive, got {irrigated_area_ha}")
    return depth_mm * MM_PER_M3_PER_HA_FACTOR * irrigated_area_ha


def volume_m3_to_depth_mm(*, volume_m3: float, irrigated_area_ha: float) -> float:
    """Convert water volume (m³) over an irrigated area (ha) to depth (mm)."""
    if not math.isfinite(volume_m3) or volume_m3 < 0.0:
        raise ValueError(f"volume_m3 must be finite and non-negative, got {volume_m3}")
    if not math.isfinite(irrigated_area_ha) or irrigated_area_ha <= 0.0:
        raise ValueError(f"irrigated_area_ha must be finite and positive, got {irrigated_area_ha}")
    return volume_m3 / (MM_PER_M3_PER_HA_FACTOR * irrigated_area_ha)


@dataclass
class VerifiedSourceAllocationUnit:
    """Validated supply capacity unit for one active source without double-counting."""

    source_id: str
    stored_pool_m3: Optional[float]  # Finite pool across period (None if purely flow-based)
    daily_flow_m3_day: float  # Continuous daily inflow rate (0.0 if purely stored)
    daily_operating_limit_m3_day: Optional[float]
    period_allocation_cap_m3: Optional[float]
    daily_allocation_limits: List[WaterAllocationLimit] = field(default_factory=list)


@dataclass
class AvailabilitySummary:
    """Aggregated verified supply availability result across sources and limits."""

    status: WaterAvailabilityStatus
    verified_available_volume_m3: Optional[float]
    verified_stored_volume_m3: float
    verified_period_flow_volume_m3: float
    source_units: List[VerifiedSourceAllocationUnit]
    global_allocation_limits: List[WaterAllocationLimit]
    expired_source_ids: List[str]
    unavailable_source_ids: List[str]
    warnings: List[str]
    status_reason: str


def _limit_active_on_date(limit: WaterAllocationLimit, day: dt_date) -> bool:
    if limit.effective_start_date is not None and day < limit.effective_start_date:
        return False
    if limit.effective_end_date is not None and day > limit.effective_end_date:
        return False
    return True


def _limit_overlaps_period(limit: WaterAllocationLimit, start_date: dt_date, end_date: dt_date) -> bool:
    if limit.effective_start_date is not None and limit.effective_start_date > end_date:
        return False
    if limit.effective_end_date is not None and limit.effective_end_date < start_date:
        return False
    return True


def evaluate_water_availability(
    *,
    registry: WaterSourceRegistry,
    start_date: dt_date,
    end_date: dt_date,
    supply_records: Optional[List[WaterSupplyRecord]] = None,
    allocation_limits: Optional[List[WaterAllocationLimit]] = None,
    delivery_constraint: Optional[WaterDeliveryConstraint] = None,
    evaluation_time: Optional[datetime] = None,
) -> AvailabilitySummary:
    """Compute verified available supply in m³ strictly from valid, non-expired inputs.

    - Distinguishes finite stored pools (m³) from daily discharge flows (m³/day).
    - Applies source operating limits and daily/total WaterAllocationLimit rules.
    - Rejects/excludes expired or unverified/theoretical records; never fabricates supply.
    """
    if end_date < start_date:
        raise ValueError(f"end_date ({end_date}) cannot precede start_date ({start_date})")

    now_utc = evaluation_time or datetime.now(timezone.utc)
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("evaluation_time must be timezone-aware")

    num_days = (end_date - start_date).days + 1
    dates = [start_date + timedelta(days=i) for i in range(num_days)]

    records = supply_records or []
    limits = allocation_limits or []
    warnings: List[str] = []

    # Validate all records against registry first
    records_by_source: Dict[str, List[WaterSupplyRecord]] = {}
    for rec in records:
        registry.validate_supply_record(rec)
        records_by_source.setdefault(rec.source_id.strip(), []).append(rec)

    # Validate allocation limit references when tied to a specific source_id
    source_limits: Dict[str, List[WaterAllocationLimit]] = {}
    global_limits: List[WaterAllocationLimit] = []
    for lim in limits:
        if not _limit_overlaps_period(lim, start_date, end_date):
            continue
        if lim.source_id is not None:
            registry.require(lim.source_id)
            source_limits.setdefault(lim.source_id.strip(), []).append(lim)
        else:
            global_limits.append(lim)

    registered_sources = registry.list_sources()
    if not registered_sources and not records:
        return AvailabilitySummary(
            status=WaterAvailabilityStatus.UNAVAILABLE,
            verified_available_volume_m3=None,
            verified_stored_volume_m3=0.0,
            verified_period_flow_volume_m3=0.0,
            source_units=[],
            global_allocation_limits=global_limits,
            expired_source_ids=[],
            unavailable_source_ids=[],
            warnings=["No water sources or supply observations were provided."],
            status_reason="Water supply is unavailable because no verified sources or supply records were supplied.",
        )

    units: List[VerifiedSourceAllocationUnit] = []
    expired_ids: List[str] = []
    unavailable_ids: List[str] = []

    for src in registered_sources:
        src_recs = records_by_source.get(src.source_id, [])
        src_lims = source_limits.get(src.source_id, [])

        if src.is_theoretical_only:
            unavailable_ids.append(src.source_id)
            warnings.append(
                f"Source '{src.source_id}' is marked theoretical-only and excluded from verified extractable supply."
            )
            continue

        if src_recs:
            # Prefer latest valid record; track expired records explicitly
            ordered_recs = sorted(src_recs, key=lambda r: r.observed_at, reverse=True)
            chosen_rec: Optional[WaterSupplyRecord] = None
            saw_expired = False
            for rec in ordered_recs:
                is_expired = rec.availability_status == WaterAvailabilityStatus.EXPIRED_DATA or (
                    rec.valid_until is not None and now_utc > rec.valid_until
                )
                if is_expired:
                    saw_expired = True
                    continue
                if rec.availability_status in (
                    WaterAvailabilityStatus.AVAILABLE,
                    WaterAvailabilityStatus.SUFFICIENT,
                    WaterAvailabilityStatus.PARTIALLY_AVAILABLE,
                ):
                    chosen_rec = rec
                    break

            if chosen_rec is None:
                if saw_expired:
                    expired_ids.append(src.source_id)
                    warnings.append(f"Supply records for source '{src.source_id}' are expired.")
                else:
                    unavailable_ids.append(src.source_id)
                    warnings.append(f"Supply records for source '{src.source_id}' report UNAVAILABLE/INSUFFICIENT.")
                continue

            if chosen_rec.available_volume_m3 is None and chosen_rec.daily_flow_m3_day is None:
                unavailable_ids.append(src.source_id)
                warnings.append(
                    f"Supply record '{chosen_rec.record_id}' for '{src.source_id}' lacks both volume and flow quantities."
                )
                continue

            pool_val = chosen_rec.available_volume_m3
            flow_val = chosen_rec.daily_flow_m3_day or 0.0
            op_lim = chosen_rec.operating_limit_m3_day
        else:
            if src.availability_status == WaterAvailabilityStatus.EXPIRED_DATA:
                expired_ids.append(src.source_id)
                warnings.append(f"Source '{src.source_id}' has EXPIRED_DATA status.")
                continue
            if src.availability_status != WaterAvailabilityStatus.AVAILABLE:
                unavailable_ids.append(src.source_id)
                warnings.append(
                    f"Source '{src.source_id}' has status {src.availability_status.value} and contributes no verified supply."
                )
                continue
            pool_val = src.current_available_volume_m3
            flow_val = src.daily_flow_rate_m3_day or 0.0
            op_lim = None

        period_caps = [lim.max_total_volume_m3 for lim in src_lims if lim.max_total_volume_m3 is not None]
        period_cap = min(period_caps) if period_caps else None

        units.append(
            VerifiedSourceAllocationUnit(
                source_id=src.source_id,
                stored_pool_m3=pool_val,
                daily_flow_m3_day=flow_val,
                daily_operating_limit_m3_day=op_lim,
                period_allocation_cap_m3=period_cap,
                daily_allocation_limits=src_lims,
            )
        )

    if not units:
        if expired_ids and not unavailable_ids:
            return AvailabilitySummary(
                status=WaterAvailabilityStatus.EXPIRED_DATA,
                verified_available_volume_m3=None,
                verified_stored_volume_m3=0.0,
                verified_period_flow_volume_m3=0.0,
                source_units=[],
                global_allocation_limits=global_limits,
                expired_source_ids=expired_ids,
                unavailable_source_ids=unavailable_ids,
                warnings=warnings,
                status_reason=f"All supply data expired for sources: {', '.join(expired_ids)}.",
            )
        return AvailabilitySummary(
            status=WaterAvailabilityStatus.UNAVAILABLE,
            verified_available_volume_m3=None,
            verified_stored_volume_m3=0.0,
            verified_period_flow_volume_m3=0.0,
            source_units=[],
            global_allocation_limits=global_limits,
            expired_source_ids=expired_ids,
            unavailable_source_ids=unavailable_ids,
            warnings=warnings,
            status_reason="No verified active water supply is available across registered sources.",
        )

    # Calculate maximum period yield per unit respecting stored finite pools, daily flows, and limits
    total_stored = 0.0
    total_flow_yield = 0.0
    total_unit_yield = 0.0

    for unit in units:
        daily_flow_total = 0.0
        daily_stored_withdrawal_cap = 0.0
        for day in dates:
            day_alloc_caps = [
                lim.max_daily_volume_m3_day
                for lim in unit.daily_allocation_limits
                if lim.max_daily_volume_m3_day is not None and _limit_active_on_date(lim, day)
            ]
            day_cap = min(day_alloc_caps) if day_alloc_caps else None
            if unit.daily_operating_limit_m3_day is not None:
                day_cap = (
                    min(day_cap, unit.daily_operating_limit_m3_day)
                    if day_cap is not None
                    else unit.daily_operating_limit_m3_day
                )

            day_flow = unit.daily_flow_m3_day
            if day_cap is not None:
                day_flow = min(day_flow, day_cap)
            daily_flow_total += day_flow

            if unit.stored_pool_m3 is not None:
                if day_cap is not None:
                    daily_stored_withdrawal_cap += max(0.0, day_cap - day_flow)
                else:
                    daily_stored_withdrawal_cap = math.inf

        stored_usable = (
            min(unit.stored_pool_m3, daily_stored_withdrawal_cap)
            if unit.stored_pool_m3 is not None
            else 0.0
        )
        raw_unit_yield = stored_usable + daily_flow_total
        if unit.period_allocation_cap_m3 is not None and raw_unit_yield > unit.period_allocation_cap_m3:
            capped_yield = unit.period_allocation_cap_m3
            ratio = capped_yield / raw_unit_yield if raw_unit_yield > 0 else 0.0
            stored_usable *= ratio
            daily_flow_total *= ratio
            unit_yield = capped_yield
        else:
            unit_yield = raw_unit_yield

        total_stored += stored_usable
        total_flow_yield += daily_flow_total
        total_unit_yield += unit_yield

    # Apply global daily and period WaterAllocationLimit constraints across all sources
    global_period_caps = [
        lim.max_total_volume_m3 for lim in global_limits if lim.max_total_volume_m3 is not None
    ]
    effective_total = total_unit_yield
    if global_period_caps:
        effective_total = min(effective_total, min(global_period_caps))

    # Apply global daily allocation cap sum over period when specified
    if any(lim.max_daily_volume_m3_day is not None for lim in global_limits):
        global_daily_sum = 0.0
        for day in dates:
            day_globals = [
                lim.max_daily_volume_m3_day
                for lim in global_limits
                if lim.max_daily_volume_m3_day is not None and _limit_active_on_date(lim, day)
            ]
            global_daily_sum += min(day_globals) if day_globals else math.inf
        if math.isfinite(global_daily_sum):
            effective_total = min(effective_total, global_daily_sum)

    # Apply physical field-edge delivery rate ceiling if conveyance efficiency converts source -> field
    if (
        delivery_constraint is not None
        and delivery_constraint.max_delivery_rate_m3_day is not None
        and delivery_constraint.conveyance_efficiency is not None
    ):
        max_source_from_delivery = (
            delivery_constraint.max_delivery_rate_m3_day * num_days
        ) / delivery_constraint.conveyance_efficiency
        effective_total = min(effective_total, max_source_from_delivery)

    status = WaterAvailabilityStatus.AVAILABLE
    reason = f"Verified active supply across {len(units)} source(s): {effective_total:.2f} m³."
    if expired_ids or unavailable_ids:
        warnings.append(
            f"Excluded sources due to expiry/unavailability: expired={expired_ids}, unavailable={unavailable_ids}."
        )

    return AvailabilitySummary(
        status=status,
        verified_available_volume_m3=effective_total,
        verified_stored_volume_m3=total_stored,
        verified_period_flow_volume_m3=total_flow_yield,
        source_units=units,
        global_allocation_limits=global_limits,
        expired_source_ids=expired_ids,
        unavailable_source_ids=unavailable_ids,
        warnings=warnings,
        status_reason=reason,
    )
