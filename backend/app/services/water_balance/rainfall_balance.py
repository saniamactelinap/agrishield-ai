"""Atmospheric rainfall-minus-reference-ET0 balance calculator."""

from dataclasses import dataclass
from datetime import date as dt_date, timedelta
import math
from typing import Any, Dict, List, Optional, Sequence

from app.schemas.common import DataSourceMetadata
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyEt0Result,
    DailyRainfallBalance,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)


BALANCE_DECIMALS: int = 4
COMPLETENESS_DECIMALS: int = 2


@dataclass(frozen=True)
class DailyRainfallRecord:
    """Single day's rainfall measurement or prediction paired by calendar date."""

    date: dt_date
    rainfall_mm: Optional[float]


def _validate_non_negative_finite(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric, got {type(value).__name__}.")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value}.")
    if numeric < 0.0:
        raise ValueError(f"{name} cannot be negative, got {numeric}.")
    return numeric


def compute_daily_balance_record(
    *,
    target_date: dt_date,
    rainfall_mm: Optional[float],
    et0_result: Optional[DailyEt0Result],
) -> DailyRainfallBalance:
    """Compute a single day's atmospheric P - ET0 record without substituting zeros."""
    validated_rain = _validate_non_negative_finite(rainfall_mm, "rainfall_mm")
    et0_val = (
        et0_result.et0_mm
        if et0_result is not None and et0_result.status == WaterBalanceCalculationStatus.VALID
        else None
    )
    if et0_val is not None:
        _validate_non_negative_finite(et0_val, "et0_mm")

    if validated_rain is None and et0_val is None:
        reason = "Missing rainfall and unavailable ET0."
        if et0_result is not None and et0_result.input_completeness.missing_inputs:
            reason = (
                "Missing rainfall and incomplete ET0 inputs ("
                + ", ".join(et0_result.input_completeness.missing_inputs)
                + ")."
            )
        return DailyRainfallBalance(
            date=target_date,
            rainfall_mm=None,
            et0_mm=None,
            rainfall_minus_et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            status_reason=reason,
            et0_details=et0_result,
        )

    if validated_rain is None:
        return DailyRainfallBalance(
            date=target_date,
            rainfall_mm=None,
            et0_mm=round(et0_val, BALANCE_DECIMALS) if et0_val is not None else None,
            rainfall_minus_et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            status_reason="Missing daily rainfall value; cannot calculate balance.",
            et0_details=et0_result,
        )

    if et0_val is None:
        reason = "Daily ET0 unavailable; cannot calculate balance."
        if et0_result is not None and et0_result.input_completeness.missing_inputs:
            reason = (
                "Daily ET0 unavailable due to missing inputs: "
                + ", ".join(et0_result.input_completeness.missing_inputs)
                + "."
            )
        return DailyRainfallBalance(
            date=target_date,
            rainfall_mm=round(validated_rain, BALANCE_DECIMALS),
            et0_mm=None,
            rainfall_minus_et0_mm=None,
            status=WaterBalanceCalculationStatus.UNAVAILABLE,
            status_reason=reason,
            et0_details=et0_result,
        )

    daily_balance = validated_rain - et0_val
    return DailyRainfallBalance(
        date=target_date,
        rainfall_mm=round(validated_rain, BALANCE_DECIMALS),
        et0_mm=round(et0_val, BALANCE_DECIMALS),
        rainfall_minus_et0_mm=round(daily_balance, BALANCE_DECIMALS),
        status=WaterBalanceCalculationStatus.VALID,
        et0_details=et0_result,
    )


def calculate_period_rainfall_balance(
    *,
    assessment_id: str,
    location: LocationReference,
    data_source_mode: WaterBalanceDataSource,
    start_date: dt_date,
    end_date: dt_date,
    rainfall_records: Sequence[DailyRainfallRecord],
    et0_results: Sequence[DailyEt0Result],
    source: DataSourceMetadata,
) -> PeriodWaterBalance:
    """Aggregate daily atmospheric rainfall-minus-ET0 balances over [start_date, end_date]."""
    if end_date < start_date:
        raise ValueError(
            f"end_date ({end_date}) cannot precede start_date ({start_date})."
        )

    rain_by_date: Dict[dt_date, Optional[float]] = {}
    for rec in rainfall_records:
        if rec.date in rain_by_date:
            raise ValueError(f"Duplicate rainfall record for date {rec.date.isoformat()}.")
        if rec.date < start_date or rec.date > end_date:
            raise ValueError(
                f"Rainfall record date {rec.date.isoformat()} lies outside requested period "
                f"[{start_date.isoformat()}, {end_date.isoformat()}]."
            )
        rain_by_date[rec.date] = _validate_non_negative_finite(rec.rainfall_mm, "rainfall_mm")

    et0_by_date: Dict[dt_date, DailyEt0Result] = {}
    for et0_res in et0_results:
        if et0_res.date in et0_by_date:
            raise ValueError(f"Duplicate ET0 result for date {et0_res.date.isoformat()}.")
        if et0_res.date < start_date or et0_res.date > end_date:
            raise ValueError(
                f"ET0 result date {et0_res.date.isoformat()} lies outside requested period "
                f"[{start_date.isoformat()}, {end_date.isoformat()}]."
            )
        et0_by_date[et0_res.date] = et0_res

    total_days = (end_date - start_date).days + 1
    daily_records: List[DailyRainfallBalance] = []
    valid_rain_sum = 0.0
    valid_et0_sum = 0.0
    valid_balance_sum = 0.0
    valid_days = 0
    missing_days = 0
    quality_notes: List[str] = []

    for offset in range(total_days):
        current_date = start_date + timedelta(days=offset)
        rain_val = rain_by_date.get(current_date)
        et0_res = et0_by_date.get(current_date)

        daily_entry = compute_daily_balance_record(
            target_date=current_date,
            rainfall_mm=rain_val,
            et0_result=et0_res,
        )
        daily_records.append(daily_entry)

        if daily_entry.status == WaterBalanceCalculationStatus.VALID:
            assert rain_val is not None
            assert et0_res is not None and et0_res.et0_mm is not None
            valid_days += 1
            valid_rain_sum += rain_val
            valid_et0_sum += et0_res.et0_mm
            valid_balance_sum += rain_val - et0_res.et0_mm
        else:
            missing_days += 1

    completeness_pct = round((valid_days / total_days) * 100.0, COMPLETENESS_DECIMALS)
    is_complete = valid_days == total_days and missing_days == 0

    if valid_days == 0:
        total_rainfall_mm = None
        total_et0_mm = None
        cumulative_balance_mm = None
        quality_notes.append(
            f"Incomplete period: 0 of {total_days} requested days had complete rainfall and ET0 data; "
            "period totals are unavailable."
        )
    else:
        total_rainfall_mm = round(valid_rain_sum, BALANCE_DECIMALS)
        total_et0_mm = round(valid_et0_sum, BALANCE_DECIMALS)
        cumulative_balance_mm = round(valid_balance_sum, BALANCE_DECIMALS)
        if not is_complete:
            quality_notes.append(
                f"Incomplete period ({valid_days}/{total_days} valid days, "
                f"{completeness_pct:.2f}% completeness): aggregate totals sum valid days only and omit "
                f"{missing_days} missing/unavailable day(s)."
            )

    return PeriodWaterBalance(
        assessment_id=assessment_id,
        location=location,
        data_source_mode=data_source_mode,
        start_date=start_date,
        end_date=end_date,
        total_days=total_days,
        valid_days=valid_days,
        missing_days=missing_days,
        completeness_pct=completeness_pct,
        is_complete=is_complete,
        total_rainfall_mm=total_rainfall_mm,
        total_et0_mm=total_et0_mm,
        cumulative_balance_mm=cumulative_balance_mm,
        daily_records=daily_records,
        data_quality_notes=quality_notes,
        source=source,
    )
