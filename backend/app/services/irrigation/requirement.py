"""Net and gross irrigation requirement estimation relative to root-zone depletion target."""

from datetime import date as dt_date
from datetime import datetime, timezone
import math
from typing import Optional, Tuple

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.irrigation import (
    DOCUMENTED_METHOD_EFFICIENCY_REFERENCES,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationEfficiencySource,
    IrrigationMethod,
    IrrigationRequirement,
)


def resolve_application_efficiency(
    *,
    irrigation_method: Optional[IrrigationMethod] = None,
    application_efficiency: Optional[float] = None,
    use_documented_method_efficiency: bool = False,
    evaluated_at: Optional[datetime] = None,
) -> IrrigationEfficiency:
    """Resolve field application efficiency without silently inventing defaults.

    Note: Field application efficiency applies strictly to on-farm water application losses
    (distinct from upstream canal/distribution conveyance efficiency).
    """
    now_utc = evaluated_at or datetime.now(timezone.utc)

    if application_efficiency is not None:
        if (
            not math.isfinite(application_efficiency)
            or application_efficiency <= 0.0
            or application_efficiency > 1.0
        ):
            raise ValueError(
                f"application_efficiency must be finite and in (0, 1], got {application_efficiency}"
            )
        ref_note = "User-supplied field application efficiency (distinct from conveyance efficiency)."
        if irrigation_method is not None:
            meta_ref = DOCUMENTED_METHOD_EFFICIENCY_REFERENCES[irrigation_method]["reference"]
            ref_note = f"{ref_note} Selected method context: {meta_ref}."
        return IrrigationEfficiency(
            method=irrigation_method,
            efficiency_fraction=application_efficiency,
            source_type=IrrigationEfficiencySource.USER_PROVIDED,
            source_reference=ref_note,
            provenance=DataSourceMetadata(
                source_name="User-supplied field application efficiency",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=now_utc,
                source_record_id="USER-APP-EFFICIENCY",
            ),
            quality_flags=["FIELD_APPLICATION_EFFICIENCY_EXPLICIT"],
            status=IrrigationCalculationStatus.VALID,
        )

    if use_documented_method_efficiency and irrigation_method is not None:
        ref = DOCUMENTED_METHOD_EFFICIENCY_REFERENCES[irrigation_method]
        eff_val = float(ref["indicative_efficiency"])  # type: ignore[arg-type]
        citation = str(ref["reference"])
        return IrrigationEfficiency(
            method=irrigation_method,
            efficiency_fraction=eff_val,
            source_type=IrrigationEfficiencySource.DOCUMENTED_REFERENCE,
            source_reference=citation,
            provenance=DataSourceMetadata(
                source_name=citation,
                source_type=DataSourceType.DERIVED,
                retrieved_at=now_utc,
                source_record_id=f"FAO-EFF-{irrigation_method.value}",
            ),
            quality_flags=[
                "FAO_INDICATIVE_METHOD_EFFICIENCY_SCENARIO",
                "NOT_SITE_CALIBRATED_CONVEYANCE_EXCLUDED",
            ],
            status=IrrigationCalculationStatus.VALID,
        )

    method_hint = (
        f" (method '{irrigation_method.value}' provided without explicit efficiency)"
        if irrigation_method is not None
        else ""
    )
    return IrrigationEfficiency(
        method=irrigation_method,
        efficiency_fraction=None,
        source_type=IrrigationEfficiencySource.UNAVAILABLE,
        source_reference=None,
        provenance=None,
        quality_flags=["MISSING_APPLICATION_EFFICIENCY"],
        status=IrrigationCalculationStatus.UNAVAILABLE,
        status_reason=(
            f"Field application efficiency was not supplied{method_hint}; "
            "gross irrigation requirement cannot be computed without inventing default efficiencies."
        ),
    )


def calculate_gross_irrigation_depth(
    *,
    net_irrigation_mm: float,
    application_efficiency: float,
) -> Tuple[float, float]:
    """Compute gross irrigation requirement = net / efficiency and application loss = gross - net."""
    if not math.isfinite(net_irrigation_mm) or net_irrigation_mm < 0.0:
        raise ValueError(f"net_irrigation_mm must be finite and non-negative, got {net_irrigation_mm}")
    if (
        not math.isfinite(application_efficiency)
        or application_efficiency <= 0.0
        or application_efficiency > 1.0
    ):
        raise ValueError(
            f"application_efficiency must be finite and in (0, 1], got {application_efficiency}"
        )

    if net_irrigation_mm == 0.0:
        return 0.0, 0.0
    gross_mm = net_irrigation_mm / application_efficiency
    loss_mm = max(0.0, gross_mm - net_irrigation_mm)
    return gross_mm, loss_mm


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


def calculate_irrigation_requirement(
    *,
    target_date: dt_date,
    crop_id: str,
    current_depletion_mm: Optional[float],
    taw_mm: Optional[float],
    raw_mm: Optional[float],
    target_depletion_mm: Optional[float] = None,
    irrigation_method: Optional[IrrigationMethod] = None,
    application_efficiency: Optional[float] = None,
    use_documented_method_efficiency: bool = False,
    evaluated_at: Optional[datetime] = None,
) -> IrrigationRequirement:
    """Compute both net and gross irrigation requirements with explicit efficiency provenance."""
    now_utc = evaluated_at or datetime.now(timezone.utc)
    efficiency = resolve_application_efficiency(
        irrigation_method=irrigation_method,
        application_efficiency=application_efficiency,
        use_documented_method_efficiency=use_documented_method_efficiency,
        evaluated_at=now_utc,
    )
    net_req = calculate_net_irrigation_requirement(
        target_date=target_date,
        crop_id=crop_id,
        current_depletion_mm=current_depletion_mm,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
        target_depletion_mm=target_depletion_mm,
        evaluated_at=now_utc,
    )

    if net_req.status != IrrigationCalculationStatus.VALID or net_req.net_irrigation_mm is None:
        return net_req.model_copy(update={"efficiency": efficiency})

    if efficiency.status != IrrigationCalculationStatus.VALID or efficiency.efficiency_fraction is None:
        return net_req.model_copy(
            update={
                "efficiency": efficiency,
                "gross_irrigation_mm": None,
                "application_loss_mm": None,
                "gross_status": IrrigationCalculationStatus.UNAVAILABLE,
                "gross_unavailable_reason": efficiency.status_reason,
            }
        )

    gross_mm, loss_mm = calculate_gross_irrigation_depth(
        net_irrigation_mm=net_req.net_irrigation_mm,
        application_efficiency=efficiency.efficiency_fraction,
    )
    return net_req.model_copy(
        update={
            "efficiency": efficiency,
            "gross_irrigation_mm": gross_mm,
            "application_loss_mm": loss_mm,
            "gross_status": IrrigationCalculationStatus.VALID,
            "gross_unavailable_reason": None,
        }
    )
