"""FAO-56 root-zone irrigation trigger decision logic (Dr vs. RAW)."""

from datetime import date as dt_date
import math
from typing import List, Optional

from app.schemas.irrigation import IrrigationTriggerAssessment, IrrigationTriggerStatus


def evaluate_irrigation_trigger(
    *,
    target_date: dt_date,
    crop_id: str,
    depletion_mm: Optional[float],
    raw_mm: Optional[float],
    taw_mm: Optional[float],
    safety_margin_mm: float = 0.0,
) -> IrrigationTriggerAssessment:
    """Evaluate whether root-zone depletion exceeds Readily Available Water (RAW).

    - Primary rule (FAO-56 Chapter 8): trigger when Dr > max(0, RAW - safety_margin_mm).
    - Never relies on atmospheric (rainfall - ET0) deficit alone.
    - Returns UNAVAILABLE when required root-zone state inputs are missing.
    - Crossing the trigger threshold indicates potential water deficit onset, not visual proof of plant stress.
    """
    if not math.isfinite(safety_margin_mm) or safety_margin_mm < 0.0:
        raise ValueError(f"safety_margin_mm must be finite and non-negative, got {safety_margin_mm}")

    for label, val in (("depletion_mm", depletion_mm), ("raw_mm", raw_mm), ("taw_mm", taw_mm)):
        if val is not None and not math.isfinite(val):
            raise ValueError(f"{label} must be finite, got {val}")

    if taw_mm is not None and taw_mm <= 0.0:
        raise ValueError(f"taw_mm must be positive, got {taw_mm}")
    if raw_mm is not None and raw_mm <= 0.0:
        raise ValueError(f"raw_mm must be positive, got {raw_mm}")
    if taw_mm is not None and raw_mm is not None and raw_mm > taw_mm + 1e-9:
        raise ValueError(f"raw_mm ({raw_mm}) cannot exceed taw_mm ({taw_mm})")

    if depletion_mm is None or raw_mm is None or taw_mm is None:
        missing = []
        if depletion_mm is None:
            missing.append("root-zone depletion (Dr)")
        if raw_mm is None:
            missing.append("Readily Available Water (RAW)")
        if taw_mm is None:
            missing.append("Total Available Water (TAW)")
        return IrrigationTriggerAssessment(
            date=target_date,
            crop_id=crop_id,
            depletion_mm=depletion_mm,
            raw_mm=raw_mm,
            taw_mm=taw_mm,
            safety_margin_mm=safety_margin_mm,
            effective_threshold_mm=None,
            status=IrrigationTriggerStatus.UNAVAILABLE,
            threshold_margin_mm=None,
            reason=f"Cannot evaluate irrigation trigger: missing {', '.join(missing)}.",
            quality_flags=["MISSING_TRIGGER_INPUTS"],
        )

    if depletion_mm < 0.0 or depletion_mm > taw_mm + 1e-9:
        raise ValueError(
            f"depletion_mm ({depletion_mm}) must satisfy 0 <= Dr <= TAW ({taw_mm})"
        )
    if safety_margin_mm > raw_mm + 1e-9:
        raise ValueError(
            f"safety_margin_mm ({safety_margin_mm}) cannot exceed raw_mm ({raw_mm})"
        )

    effective_threshold = max(0.0, raw_mm - safety_margin_mm)
    margin = depletion_mm - effective_threshold
    flags: List[str] = ["ROOT_ZONE_RAW_TRIGGER_EVALUATED"]
    if safety_margin_mm > 0.0:
        flags.append("CONSERVATIVE_SAFETY_MARGIN_APPLIED")

    if margin > 1e-9:
        return IrrigationTriggerAssessment(
            date=target_date,
            crop_id=crop_id,
            depletion_mm=depletion_mm,
            raw_mm=raw_mm,
            taw_mm=taw_mm,
            safety_margin_mm=safety_margin_mm,
            effective_threshold_mm=effective_threshold,
            status=IrrigationTriggerStatus.IRRIGATION_TRIGGERED,
            threshold_margin_mm=margin,
            reason=(
                f"Root-zone depletion ({depletion_mm:.2f} mm) exceeds effective RAW threshold "
                f"({effective_threshold:.2f} mm) by {margin:.2f} mm. "
                "Modelled threshold trigger only; verify field moisture before irrigating."
            ),
            quality_flags=flags,
        )

    return IrrigationTriggerAssessment(
        date=target_date,
        crop_id=crop_id,
        depletion_mm=depletion_mm,
        raw_mm=raw_mm,
        taw_mm=taw_mm,
        safety_margin_mm=safety_margin_mm,
        effective_threshold_mm=effective_threshold,
        status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
        threshold_margin_mm=margin,
        reason=(
            f"Root-zone depletion ({depletion_mm:.2f} mm) remains at or below effective RAW "
            f"threshold ({effective_threshold:.2f} mm)."
        ),
        quality_flags=flags,
    )
