"""Demand-to-supply reconciliation separating field application efficiency from conveyance losses."""

from typing import Optional

from app.schemas.irrigation import IrrigationCalculationStatus, IrrigationRecommendationResponse
from app.schemas.water_supply import (
    WaterAvailabilityStatus,
    WaterDeficit,
    WaterDeliveryConstraint,
    WaterDemand,
)
from app.services.water_supply.availability import AvailabilitySummary, depth_mm_to_volume_m3


def build_water_demand_from_irrigation(
    *,
    irrigation: IrrigationRecommendationResponse,
    irrigated_area_ha: Optional[float],
    delivery_constraint: Optional[WaterDeliveryConstraint] = None,
) -> WaterDemand:
    """Bridge Step 12 IrrigationRecommendationResponse (mm) into volumetric source demand (m³).

    Strictly separates:
      - net_irrigation_mm (root-zone demand)
      - field_gross_irrigation_mm = net / field_application_efficiency
      - source_withdrawal_required_m3 = field_gross_irrigation_m3 / conveyance_efficiency

    Never applies field application efficiency twice. Leaves dependent metrics None when
    required area, field efficiency, or conveyance efficiency inputs are missing.
    """
    net_mm = irrigation.schedule.total_net_irrigation_mm
    gross_mm = irrigation.schedule.total_gross_irrigation_mm
    eff_fraction = (
        irrigation.efficiency.efficiency_fraction
        if irrigation.efficiency.status == IrrigationCalculationStatus.VALID
        else None
    )
    conveyance_eff = (
        delivery_constraint.conveyance_efficiency
        if delivery_constraint is not None
        else None
    )

    if net_mm is None:
        return WaterDemand(
            crop_id=irrigation.crop_id,
            start_date=irrigation.start_date,
            end_date=irrigation.end_date,
            irrigated_area_ha=irrigated_area_ha,
            irrigation_method=irrigation.efficiency.method,
            field_application_efficiency=eff_fraction,
            conveyance_efficiency=conveyance_eff,
            status_reason=irrigation.status_reason or "Net irrigation demand is unavailable.",
        )

    if irrigated_area_ha is None:
        return WaterDemand(
            crop_id=irrigation.crop_id,
            start_date=irrigation.start_date,
            end_date=irrigation.end_date,
            irrigated_area_ha=None,
            irrigation_method=irrigation.efficiency.method,
            field_application_efficiency=eff_fraction,
            net_irrigation_mm=net_mm,
            field_gross_irrigation_mm=gross_mm,
            conveyance_efficiency=conveyance_eff,
            status_reason="irrigated_area_ha is required to convert mm demand into m³ volumetric demand.",
        )

    net_m3 = depth_mm_to_volume_m3(depth_mm=net_mm, irrigated_area_ha=irrigated_area_ha)

    # Zero net demand requires zero gross and zero source withdrawal regardless of efficiencies
    if net_mm == 0.0:
        return WaterDemand(
            crop_id=irrigation.crop_id,
            start_date=irrigation.start_date,
            end_date=irrigation.end_date,
            irrigated_area_ha=irrigated_area_ha,
            irrigation_method=irrigation.efficiency.method,
            field_application_efficiency=eff_fraction,
            net_irrigation_mm=0.0,
            field_gross_irrigation_mm=0.0 if eff_fraction is not None else gross_mm,
            net_irrigation_m3=0.0,
            field_gross_irrigation_m3=0.0,
            conveyance_efficiency=conveyance_eff,
            conveyance_loss_m3=0.0,
            source_withdrawal_required_m3=0.0,
            status_reason=None,
        )

    if gross_mm is None:
        return WaterDemand(
            crop_id=irrigation.crop_id,
            start_date=irrigation.start_date,
            end_date=irrigation.end_date,
            irrigated_area_ha=irrigated_area_ha,
            irrigation_method=irrigation.efficiency.method,
            field_application_efficiency=None,
            net_irrigation_mm=net_mm,
            field_gross_irrigation_mm=None,
            net_irrigation_m3=net_m3,
            field_gross_irrigation_m3=None,
            conveyance_efficiency=conveyance_eff,
            status_reason=(
                "Field application efficiency was not supplied; cannot determine field gross "
                "requirement or source withdrawal."
            ),
        )

    field_gross_m3 = depth_mm_to_volume_m3(depth_mm=gross_mm, irrigated_area_ha=irrigated_area_ha)

    if conveyance_eff is None:
        return WaterDemand(
            crop_id=irrigation.crop_id,
            start_date=irrigation.start_date,
            end_date=irrigation.end_date,
            irrigated_area_ha=irrigated_area_ha,
            irrigation_method=irrigation.efficiency.method,
            field_application_efficiency=eff_fraction,
            net_irrigation_mm=net_mm,
            field_gross_irrigation_mm=gross_mm,
            net_irrigation_m3=net_m3,
            field_gross_irrigation_m3=field_gross_m3,
            conveyance_efficiency=None,
            conveyance_loss_m3=None,
            source_withdrawal_required_m3=None,
            status_reason=(
                "Conveyance efficiency (e_c) was not supplied; cannot compute source withdrawal "
                "or verify supply sufficiency."
            ),
        )

    source_withdrawal_m3 = field_gross_m3 / conveyance_eff
    conveyance_loss_m3 = max(0.0, source_withdrawal_m3 - field_gross_m3)

    return WaterDemand(
        crop_id=irrigation.crop_id,
        start_date=irrigation.start_date,
        end_date=irrigation.end_date,
        irrigated_area_ha=irrigated_area_ha,
        irrigation_method=irrigation.efficiency.method,
        field_application_efficiency=eff_fraction,
        net_irrigation_mm=net_mm,
        field_gross_irrigation_mm=gross_mm,
        net_irrigation_m3=net_m3,
        field_gross_irrigation_m3=field_gross_m3,
        conveyance_efficiency=conveyance_eff,
        conveyance_loss_m3=conveyance_loss_m3,
        source_withdrawal_required_m3=source_withdrawal_m3,
        status_reason=None,
    )


def reconcile_demand_and_supply(
    *,
    demand: WaterDemand,
    availability: AvailabilitySummary,
) -> WaterDeficit:
    """Reconcile source withdrawal demand against verified available supply without guessing."""
    required = demand.source_withdrawal_required_m3
    available = availability.verified_available_volume_m3

    if availability.status == WaterAvailabilityStatus.EXPIRED_DATA:
        return WaterDeficit(
            status=WaterAvailabilityStatus.EXPIRED_DATA,
            required_supply_m3=required,
            available_supply_m3=None,
            status_reason=availability.status_reason,
        )

    if required is None:
        return WaterDeficit(
            status=WaterAvailabilityStatus.UNAVAILABLE,
            required_supply_m3=None,
            available_supply_m3=available,
            status_reason=demand.status_reason
            or "Required source withdrawal could not be verified from demand and efficiency inputs.",
        )

    if required == 0.0:
        return WaterDeficit(
            status=WaterAvailabilityStatus.SUFFICIENT,
            required_supply_m3=0.0,
            available_supply_m3=available,
            delivered_supply_m3=0.0,
            water_deficit_m3=0.0,
            unmet_demand_pct=0.0,
            supply_coverage_pct=100.0,
            remaining_supply_after_demand_m3=available,
            status_reason="Zero irrigation demand required over the assessment period.",
        )

    if availability.status != WaterAvailabilityStatus.AVAILABLE or available is None:
        return WaterDeficit(
            status=WaterAvailabilityStatus.UNAVAILABLE,
            required_supply_m3=required,
            available_supply_m3=None,
            status_reason=availability.status_reason,
        )

    delivered = min(required, available)
    deficit = max(0.0, required - available)
    unmet_pct = (deficit / required) * 100.0
    coverage_pct = (delivered / required) * 100.0
    remaining = max(0.0, available - required)

    if deficit <= 1e-9:
        status = WaterAvailabilityStatus.SUFFICIENT
        reason = (
            f"Verified water supply ({available:.2f} m³) covers required source withdrawal "
            f"({required:.2f} m³); remaining balance = {remaining:.2f} m³."
        )
    elif delivered > 1e-9:
        status = WaterAvailabilityStatus.PARTIALLY_AVAILABLE
        reason = (
            f"Verified water supply ({available:.2f} m³) satisfies {coverage_pct:.1f}% of required "
            f"withdrawal ({required:.2f} m³); deficit = {deficit:.2f} m³."
        )
    else:
        status = WaterAvailabilityStatus.INSUFFICIENT
        reason = (
            f"Verified available supply is 0.00 m³ against required withdrawal ({required:.2f} m³); "
            f"unmet deficit = {deficit:.2f} m³."
        )

    return WaterDeficit(
        status=status,
        required_supply_m3=required,
        available_supply_m3=available,
        delivered_supply_m3=delivered,
        water_deficit_m3=deficit,
        unmet_demand_pct=unmet_pct,
        supply_coverage_pct=coverage_pct,
        remaining_supply_after_demand_m3=remaining,
        status_reason=reason,
    )
