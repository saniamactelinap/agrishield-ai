"""FAO-56 single crop evapotranspiration (ETc = Kc * ET0) calculation engine."""

from datetime import date as dt_date
from datetime import datetime, timezone
import math
from typing import List, Optional

from app.schemas.common import DataSourceMetadata
from app.schemas.crop_coefficient import (
    CropCoefficientProfile,
    CropGrowthCalendar,
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    DailyCropEvapotranspiration,
    PeriodCropWaterSummary,
)
from app.schemas.water_balance import PeriodWaterBalance, WaterBalanceCalculationStatus
from app.services.crop_water.kc import build_crop_calendar, calculate_daily_kc


def calculate_daily_etc(
    *,
    target_date: dt_date,
    et0_mm: Optional[float],
    daily_kc: DailyCropCoefficient,
    weather_source: DataSourceMetadata,
    crop_id: Optional[str] = None,
    kc_source: Optional[DataSourceMetadata] = None,
    rainfall_mm: Optional[float] = None,
    et0_unavailable_reason: Optional[str] = None,
) -> DailyCropEvapotranspiration:
    """Calculate single-day crop evapotranspiration (ETc = Kc * ET0).

    Requires matching dates and (when specified) matching crop identifiers between the
    ET0 input and the daily Kc record. Never substitutes zero for missing ET0 or missing Kc.
    """
    if daily_kc.date != target_date:
        raise ValueError(
            f"Date mismatch between target ET0 date ({target_date.isoformat()}) "
            f"and daily Kc date ({daily_kc.date.isoformat()})."
        )
    if crop_id is not None:
        normalized_crop = crop_id.strip().lower()
        if not normalized_crop:
            raise ValueError("crop_id must not be blank when specified.")
        if daily_kc.crop_id.strip().lower() != normalized_crop:
            raise ValueError(
                f"Crop mismatch: expected crop_id '{normalized_crop}', "
                f"got daily Kc for '{daily_kc.crop_id}'."
            )
    if et0_mm is not None:
        if not math.isfinite(et0_mm):
            raise ValueError("et0_mm must be finite when provided")
        if et0_mm < 0.0:
            raise ValueError(f"et0_mm cannot be negative: {et0_mm}")

    if rainfall_mm is not None:
        if not math.isfinite(rainfall_mm):
            raise ValueError("rainfall_mm must be finite when provided")
        if rainfall_mm < 0.0:
            raise ValueError(f"rainfall_mm cannot be negative: {rainfall_mm}")

    if et0_mm is None:
        reasons = [et0_unavailable_reason or "Daily reference evapotranspiration (ET0) is unavailable."]
        if daily_kc.status == CropWaterCalculationStatus.UNAVAILABLE and daily_kc.status_reason:
            reasons.append(daily_kc.status_reason)
        return DailyCropEvapotranspiration(
            date=target_date,
            crop_id=daily_kc.crop_id,
            growth_stage=daily_kc.growth_stage,
            et0_mm=None,
            kc_value=daily_kc.kc_value,
            etc_mm=None,
            rainfall_mm=rainfall_mm,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason=" ".join(reasons),
            kc_details=daily_kc,
            weather_source=weather_source,
            kc_source=kc_source,
        )

    if daily_kc.status == CropWaterCalculationStatus.UNAVAILABLE or daily_kc.kc_value is None:
        return DailyCropEvapotranspiration(
            date=target_date,
            crop_id=daily_kc.crop_id,
            growth_stage=None,
            et0_mm=et0_mm,
            kc_value=None,
            etc_mm=None,
            rainfall_mm=rainfall_mm,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason=daily_kc.status_reason or "Daily crop coefficient (Kc) is unavailable.",
            kc_details=daily_kc,
            weather_source=weather_source,
            kc_source=kc_source,
        )

    etc_mm = daily_kc.kc_value * et0_mm
    return DailyCropEvapotranspiration(
        date=target_date,
        crop_id=daily_kc.crop_id,
        growth_stage=daily_kc.growth_stage,
        et0_mm=et0_mm,
        kc_value=daily_kc.kc_value,
        etc_mm=etc_mm,
        rainfall_mm=rainfall_mm,
        status=CropWaterCalculationStatus.VALID,
        status_reason=None,
        kc_details=daily_kc,
        weather_source=weather_source,
        kc_source=kc_source,
    )


def calculate_period_crop_water(
    *,
    water_balance: PeriodWaterBalance,
    crop_id: str,
    profile: Optional[CropCoefficientProfile],
    planting_date: Optional[dt_date],
    expected_harvest_date: Optional[dt_date] = None,
    unsupported_reason: Optional[str] = None,
    calculated_at: Optional[datetime] = None,
) -> PeriodCropWaterSummary:
    """Compute chronological daily ETc and completeness-tracked period summary from ET0 results."""
    now_utc = calculated_at or datetime.now(timezone.utc)
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("calculated_at must be timezone-aware")

    daily_records: List[DailyCropEvapotranspiration] = []
    kc_source = profile.source if profile is not None else None
    calendar: Optional[CropGrowthCalendar] = None

    if profile is not None:
        calendar = build_crop_calendar(
            profile,
            planting_date,
            reference_date=water_balance.end_date,
            expected_harvest_date=expected_harvest_date,
        )
        effective_harvest = calendar.expected_harvest_date
    else:
        effective_harvest = expected_harvest_date

    for wb_day in water_balance.daily_records:
        et0_mm = wb_day.et0_mm if wb_day.status == WaterBalanceCalculationStatus.VALID else None
        if profile is None:
            reason = unsupported_reason or f"No verified crop coefficient profile for '{crop_id}'."
            daily_records.append(
                DailyCropEvapotranspiration(
                    date=wb_day.date,
                    crop_id=crop_id,
                    growth_stage=None,
                    et0_mm=et0_mm,
                    kc_value=None,
                    etc_mm=None,
                    rainfall_mm=wb_day.rainfall_mm,
                    status=CropWaterCalculationStatus.UNAVAILABLE,
                    status_reason=reason,
                    kc_details=None,
                    weather_source=water_balance.source,
                    kc_source=None,
                )
            )
            continue

        daily_kc = calculate_daily_kc(
            profile,
            wb_day.date,
            planting_date,
            expected_harvest_date=expected_harvest_date,
        )
        daily_records.append(
            calculate_daily_etc(
                target_date=wb_day.date,
                et0_mm=et0_mm,
                daily_kc=daily_kc,
                weather_source=water_balance.source,
                crop_id=profile.crop_id,
                kc_source=kc_source,
                rainfall_mm=wb_day.rainfall_mm,
                et0_unavailable_reason=wb_day.status_reason,
            )
        )

    valid_records = [rec for rec in daily_records if rec.status == CropWaterCalculationStatus.VALID]
    valid_days = len(valid_records)
    total_days = len(daily_records)
    unavailable_days = total_days - valid_days
    completeness_pct = (valid_days / total_days * 100.0) if total_days > 0 else 0.0

    total_etc_mm = sum(rec.etc_mm for rec in valid_records if rec.etc_mm is not None) if valid_days > 0 else None
    total_et0_mm = sum(rec.et0_mm for rec in valid_records if rec.et0_mm is not None) if valid_days > 0 else None
    rainfall_values = [rec.rainfall_mm for rec in daily_records if rec.rainfall_mm is not None]
    total_rainfall_mm = sum(rainfall_values) if rainfall_values else None

    status_reason: Optional[str] = None
    if profile is None:
        completeness_flag = "UNSUPPORTED_CROP"
        status_reason = unsupported_reason or f"Unsupported crop '{crop_id}'."
    elif planting_date is None:
        completeness_flag = "MISSING_CALENDAR"
        status_reason = "Planting date is required to resolve crop growth stages and daily Kc."
    elif total_days > 0 and valid_days == total_days:
        completeness_flag = "COMPLETE"
    elif valid_days > 0:
        completeness_flag = "PARTIAL"
        status_reason = (
            f"{unavailable_days} of {total_days} days could not be evaluated for ETc "
            "(missing ET0 inputs or dates outside crop calendar)."
        )
    else:
        completeness_flag = "UNAVAILABLE"
        first_reason = next((rec.status_reason for rec in daily_records if rec.status_reason), None)
        status_reason = first_reason or "No valid daily ETc values could be calculated for the requested period."

    return PeriodCropWaterSummary(
        location=water_balance.location,
        crop_id=profile.crop_id if profile is not None else crop_id.strip().lower() or crop_id,
        crop_name=profile.crop_name if profile is not None else None,
        crop_variety=profile.crop_variety if profile is not None else None,
        planting_date=planting_date,
        expected_harvest_date=effective_harvest,
        start_date=water_balance.start_date,
        end_date=water_balance.end_date,
        data_source_mode=water_balance.data_source_mode,
        crop_profile=profile,
        crop_calendar=calendar,
        daily_records=daily_records,
        total_et0_mm=total_et0_mm,
        total_etc_mm=total_etc_mm,
        total_rainfall_mm=total_rainfall_mm,
        valid_days=valid_days,
        unavailable_days=unavailable_days,
        completeness_pct=completeness_pct,
        completeness_flag=completeness_flag,
        status_reason=status_reason,
        weather_source=water_balance.source,
        kc_source=kc_source,
        calculated_at=now_utc,
    )
