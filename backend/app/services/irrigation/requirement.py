"""Net irrigation requirement estimation relative to root-zone depletion target."""

from datetime import date as dt_date
from datetime import datetime, timezone
import math
from typing import Optional, Tuple

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.irrigation import (
    IrrigationCalculationStatus,
    IrrigationRequirement,
)


def resolve_target_depletion(
    *,
    target_depletion_mm: Optional[float],
    raw_mm: Optional[float],
    taw_mm: Optional[float],
) -> Tuple[Optional[float], str]:
    """Resolve and validate replenishment target depletion Dr_target in [0, TAW].

    Never silently defaults to field capacity (0.0 mm). When omitted, uses the
    documented RAW threshold policy (Dr_target = RAW) when RAW is available.
    """
    if target_depletion_mm is not None:
        if not math.isfinite(target_depletion_mm) or target_depletion_mm < 0.0:
            raise ValueError(
                f"target_depletion_mm must be finite and non-negative, got {target_depletion_mm}"
            )
        if taw_mm is not None and target_depletion_mm > taw_mm + 1e-9:
            raise ValueError(
                f"target_depletion_mm ({target_depletion_mm:.2f} mm) cannot exceed TAW ({taw_mm:.2f} mm)."
            )
        clamped = min(taw_mm, target_depletion_mm) if taw_mm is not None else target_depletion_mm
        return clamped, "User-configured target depletion (explicit policy)"

    if raw_mm is not None:
        return raw_mm, "Default management target: Readily Available Water threshold (RAW)"

    return None, "Target depletion unavailable because neither explicit target nor RAW is available."


def calculate_net_irrigation_requirement(
    *,
    target_date: dt_date,
    crop_id: str,
    current_depletion_mm: Optional[float],
    taw_mm: Optional[float],
    raw_mm: Optional[float],
    target_depletion_mm: Optional[float] = None,
    evaluated_at: Optional[datetime] = None,
) -> IrrigationRequirement:
    """Calculate net irrigation requirement = max(0, Dr_current - Dr_target) in mm."""
    now_utc = evaluated_at or datetime.now(timezone.utc)
    if taw_mm is not None and (not math.isfinite(taw_mm) or taw_mm <= 0.0):
        raise ValueError(f"taw_mm must be finite and positive, got {taw_mm}")
    if raw_mm is not None and (not math.isfinite(raw_mm) or raw_mm <= 0.0):
        raise ValueError(f"raw_mm must be finite and positive, got {raw_mm}")
    if current_depletion_mm is not None:
        if not math.isfinite(current_depletion_mm) or current_depletion_mm < 0.0:
            raise ValueError(f"current_depletion_mm must be finite and non-negative, got {current_depletion_mm}")
        if taw_mm is not None and current_depletion_mm > taw_mm + 1e-9:
            raise ValueError(
                f"current_depletion_mm ({current_depletion_mm}) cannot exceed TAW ({taw_mm})"
            )

    resolved_target, target_source = resolve_target_depletion(
        target_depletion_mm=target_depletion_mm,
        raw_mm=raw_mm,
        taw_mm=taw_mm,
    )

    provenance = DataSourceMetadata(
        source_name="AgriShield FAO-56 Root-Zone Irrigation Engine",
        source_type=DataSourceType.DERIVED,
        retrieved_at=now_utc,
        source_record_id="IRR-REQ-NET",
    )

    if current_depletion_mm is None or taw_mm is None or resolved_target is None:
        missing = []
        if current_depletion_mm is None:
            missing.append("current root-zone depletion")
        if taw_mm is None:
            missing.append("TAW")
        if resolved_target is None:
            missing.append("target depletion / RAW")
        return IrrigationRequirement(
            date=target_date,
            crop_id=crop_id,
            net_irrigation_mm=None,
            gross_irrigation_mm=None,
            application_loss_mm=None,
            current_depletion_mm=current_depletion_mm,
            target_depletion_mm=resolved_target,
            target_source=target_source,
            taw_mm=taw_mm,
            raw_mm=raw_mm,
            status=IrrigationCalculationStatus.UNAVAILABLE,
            gross_status=IrrigationCalculationStatus.UNAVAILABLE,
            status_reason=f"Cannot compute net irrigation requirement: missing {', '.join(missing)}.",
            gross_unavailable_reason="Gross requirement unavailable because net requirement is unavailable.",
            provenance=provenance,
        )

    net_mm = max(0.0, current_depletion_mm - resolved_target)
    return IrrigationRequirement(
        date=target_date,
        crop_id=crop_id,
        net_irrigation_mm=net_mm,
        gross_irrigation_mm=None,
        application_loss_mm=None,
        current_depletion_mm=current_depletion_mm,
        target_depletion_mm=resolved_target,
        target_source=target_source,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
        status=IrrigationCalculationStatus.VALID,
        gross_status=IrrigationCalculationStatus.UNAVAILABLE,
        status_reason=None,
        gross_unavailable_reason="Application efficiency not yet evaluated or supplied.",
        provenance=provenance,
    )
