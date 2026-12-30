"""Transparent water availability, allocation, and conveyance comparison scenarios."""

from dataclasses import replace
from datetime import date as dt_date
import math
from typing import List, Optional, Sequence

from app.schemas.irrigation import IrrigationRecommendationResponse
from app.schemas.water_supply import (
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeficit,
    WaterDeliveryConstraint,
    WaterDemand,
    WaterSupplyRecord,
    WaterSupplyScenario,
)
from app.services.water_supply.availability import (
    AvailabilitySummary,
    evaluate_water_availability,
)
from app.services.water_supply.reconciliation import (
    build_water_demand_from_irrigation,
    reconcile_demand_and_supply,
)
from app.services.water_supply.source_registry import WaterSourceRegistry


def _scenario_from_deficit(
    *,
    scenario_id: str,
    scenario_name: str,
    scenario_description: str,
    assumptions: List[str],
    is_hypothetical: bool,
    deficit: WaterDeficit,
    limitations: List[str],
) -> WaterSupplyScenario:
    return WaterSupplyScenario(
        scenario_id=scenario_id,
        scenario_name=scenario_name,
        scenario_description=scenario_description,
        assumptions=assumptions,
        is_hypothetical=is_hypothetical,
        total_demand_withdrawal_m3=deficit.required_supply_m3,
        available_supply_m3=deficit.available_supply_m3,
        allocated_supply_m3=deficit.delivered_supply_m3,
        unmet_demand_m3=deficit.water_deficit_m3,
        supply_coverage_pct=deficit.supply_coverage_pct,
        remaining_water_m3=deficit.remaining_supply_after_demand_m3,
        status=deficit.status,
        limitations=limitations,
    )


def generate_water_supply_scenarios(
    *,
    irrigation: IrrigationRecommendationResponse,
    demand: WaterDemand,
    availability: AvailabilitySummary,
    deficit: WaterDeficit,
    registry: WaterSourceRegistry,
    start_date: dt_date,
    end_date: dt_date,
    supply_records: Optional[List[WaterSupplyRecord]] = None,
    allocation_limits: Optional[List[WaterAllocationLimit]] = None,
    delivery_constraint: Optional[WaterDeliveryConstraint] = None,
    irrigated_area_ha: Optional[float] = None,
    reduced_supply_factor: Optional[float] = None,
    hypothetical_allocation_cap_m3: Optional[float] = None,
    comparison_conveyance_efficiencies: Optional[Sequence[float]] = None,
    additional_supply_m3: Optional[float] = None,
) -> List[WaterSupplyScenario]:
    """Generate explicitly labelled supply sensitivity scenarios without inventing unverified defaults."""
    scenarios: List[WaterSupplyScenario] = [
        _scenario_from_deficit(
            scenario_id="scenario_1_confirmed_supply",
            scenario_name="Confirmed Supply Baseline",
            scenario_description="Reconciles source withdrawal demand strictly against verified non-expired supply.",
            assumptions=[
                "Uses verified active sources and supplied allocation/delivery constraints without extrapolation.",
                "Conveyance and field application efficiencies are kept strictly separate.",
            ],
            is_hypothetical=False,
            deficit=deficit,
            limitations=[
                "Decision-support baseline only; does not verify instantaneous canal pressure or pump uptime.",
            ],
        )
    ]

    # Scenario 2: Hypothetical reduced supply sensitivity
    if reduced_supply_factor is not None:
        if not math.isfinite(reduced_supply_factor) or reduced_supply_factor <= 0.0 or reduced_supply_factor >= 1.0:
            raise ValueError(
                f"reduced_supply_factor must be finite in (0, 1), got {reduced_supply_factor}"
            )
        if (
            availability.status == WaterAvailabilityStatus.AVAILABLE
            and availability.verified_available_volume_m3 is not None
        ):
            reduced_avail = replace(
                availability,
                verified_available_volume_m3=availability.verified_available_volume_m3 * reduced_supply_factor,
            )
            reduced_deficit = reconcile_demand_and_supply(demand=demand, availability=reduced_avail)
            scenarios.append(
                _scenario_from_deficit(
                    scenario_id="scenario_2_reduced_supply",
                    scenario_name=f"Reduced Supply Sensitivity ({reduced_supply_factor * 100:.0f}% of Verified)",
                    scenario_description=(
                        f"Hypothetical curtailment testing {reduced_supply_factor * 100:.0f}% of confirmed supply."
                    ),
                    assumptions=[
                        f"Hypothetical reduction multiplier {reduced_supply_factor:.2f} applied to verified supply.",
                    ],
                    is_hypothetical=True,
                    deficit=reduced_deficit,
                    limitations=["Hypothetical drought/curtailment sensitivity scenario, not a forecast."],
                )
            )

    # Scenario 3: Allocation-constrained comparison
    if allocation_limits:
        unconstrained_avail = evaluate_water_availability(
            registry=registry,
            start_date=start_date,
            end_date=end_date,
            supply_records=supply_records,
            allocation_limits=[],
            delivery_constraint=delivery_constraint,
        )
        unconstrained_def = reconcile_demand_and_supply(demand=demand, availability=unconstrained_avail)
        scenarios.append(
            _scenario_from_deficit(
                scenario_id="scenario_3_unconstrained_physical_comparison",
                scenario_name="Physical Supply Without Allocation Caps (Comparison)",
                scenario_description=(
                    "Compares verified physical supply before applying legal/rotational allocation limits."
                ),
                assumptions=[
                    "Hypothetically removes WaterAllocationLimit caps to isolate policy vs. physical scarcity.",
                ],
                is_hypothetical=True,
                deficit=unconstrained_def,
                limitations=["Legal/rotational allocation rules cannot actually be bypassed."],
            )
        )
    elif (
        hypothetical_allocation_cap_m3 is not None
        and availability.status == WaterAvailabilityStatus.AVAILABLE
        and availability.verified_available_volume_m3 is not None
    ):
        if not math.isfinite(hypothetical_allocation_cap_m3) or hypothetical_allocation_cap_m3 < 0.0:
            raise ValueError("hypothetical_allocation_cap_m3 must be finite and non-negative")
        capped_avail = replace(
            availability,
            verified_available_volume_m3=min(
                availability.verified_available_volume_m3,
                hypothetical_allocation_cap_m3,
            ),
        )
        capped_def = reconcile_demand_and_supply(demand=demand, availability=capped_avail)
        scenarios.append(
            _scenario_from_deficit(
                scenario_id="scenario_3_allocation_constrained",
                scenario_name=f"Allocation Cap Sensitivity ({hypothetical_allocation_cap_m3:.0f} m³)",
                scenario_description="Evaluates demand feasibility under an explicit hypothetical allocation ceiling.",
                assumptions=[f"Hypothetical period cap of {hypothetical_allocation_cap_m3:.2f} m³ applied."],
                is_hypothetical=True,
                deficit=capped_def,
                limitations=["Hypothetical policy limit; check Water Resources Department permits."],
            )
        )

    # Scenario 4: Conveyance-efficiency comparison
    if comparison_conveyance_efficiencies:
        for idx, ec in enumerate(comparison_conveyance_efficiencies, start=1):
            if not math.isfinite(ec) or ec <= 0.0 or ec > 1.0:
                raise ValueError(f"Comparison conveyance efficiency must be in (0, 1], got {ec}")
            comp_constraint = WaterDeliveryConstraint(
                conveyance_efficiency=ec,
                max_delivery_rate_m3_day=(
                    delivery_constraint.max_delivery_rate_m3_day if delivery_constraint else None
                ),
                efficiency_source_reference=f"Explicit hypothetical conveyance efficiency e_c={ec:.2f}",
            )
            comp_demand = build_water_demand_from_irrigation(
                irrigation=irrigation,
                irrigated_area_ha=irrigated_area_ha,
                delivery_constraint=comp_constraint,
            )
            comp_def = reconcile_demand_and_supply(demand=comp_demand, availability=availability)
            scenarios.append(
                _scenario_from_deficit(
                    scenario_id=f"scenario_4_conveyance_eff_{idx}",
                    scenario_name=f"Conveyance Efficiency Sensitivity (e_c={ec:.2f})",
                    scenario_description=f"Recalculates source withdrawal at hypothetical conveyance efficiency {ec:.2f}.",
                    assumptions=[
                        f"Conveyance efficiency set hypothetically to {ec:.2f}; field application efficiency unchanged.",
                    ],
                    is_hypothetical=True,
                    deficit=comp_def,
                    limitations=["Hypothetical lining/piping efficiency sensitivity only."],
                )
            )

    # Scenario 5: Additional hypothetical supply
    if additional_supply_m3 is not None:
        if not math.isfinite(additional_supply_m3) or additional_supply_m3 < 0.0:
            raise ValueError(f"additional_supply_m3 must be finite and non-negative, got {additional_supply_m3}")
        base_vol = (
            availability.verified_available_volume_m3
            if availability.verified_available_volume_m3 is not None
            else 0.0
        )
        aug_avail = replace(
            availability,
            status=WaterAvailabilityStatus.AVAILABLE,
            verified_available_volume_m3=base_vol + additional_supply_m3,
        )
        aug_def = reconcile_demand_and_supply(demand=demand, availability=aug_avail)
        scenarios.append(
            _scenario_from_deficit(
                scenario_id="scenario_5_additional_supply",
                scenario_name=f"Supplemental Supply Scenario (+{additional_supply_m3:.0f} m³)",
                scenario_description="Evaluates feasibility if explicitly specified supplemental water is secured.",
                assumptions=[
                    f"Adds {additional_supply_m3:.2f} m³ hypothetical supplemental supply above verified baseline.",
                ],
                is_hypothetical=True,
                deficit=aug_def,
                limitations=["Supplemental volume is unverified and must not be assumed physically obtainable."],
            )
        )

    return scenarios
