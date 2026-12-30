"""Water source registry, supply availability, reconciliation, scheduler, and scenario modules."""

from app.services.water_supply.availability import (
    MM_PER_M3_PER_HA_FACTOR,
    AvailabilitySummary,
    VerifiedSourceAllocationUnit,
    depth_mm_to_volume_m3,
    evaluate_water_availability,
    volume_m3_to_depth_mm,
)
from app.services.water_supply.reconciliation import (
    build_water_demand_from_irrigation,
    reconcile_demand_and_supply,
)
from app.services.water_supply.scenarios import generate_water_supply_scenarios
from app.services.water_supply.scheduler import (
    DailySupplyScheduleResult,
    build_daily_supply_schedule,
)
from app.services.water_supply.source_registry import (
    WaterSourceRegistry,
    WaterSourceRegistryError,
)

__all__ = [
    "MM_PER_M3_PER_HA_FACTOR",
    "WaterSourceRegistry",
    "WaterSourceRegistryError",
    "VerifiedSourceAllocationUnit",
    "AvailabilitySummary",
    "depth_mm_to_volume_m3",
    "volume_m3_to_depth_mm",
    "evaluate_water_availability",
    "build_water_demand_from_irrigation",
    "reconcile_demand_and_supply",
    "DailySupplyScheduleResult",
    "build_daily_supply_schedule",
    "generate_water_supply_scenarios",
]
