"""Root-zone irrigation trigger, requirement, scheduling, and scenario engine package."""

from app.services.irrigation.requirement import (
    calculate_gross_irrigation_depth,
    calculate_irrigation_requirement,
    calculate_net_irrigation_requirement,
    resolve_application_efficiency,
    resolve_target_depletion,
)
from app.services.irrigation.scenarios import generate_irrigation_scenarios
from app.services.irrigation.scheduler import build_irrigation_schedule
from app.services.irrigation.trigger import evaluate_irrigation_trigger

__all__ = [
    "evaluate_irrigation_trigger",
    "resolve_application_efficiency",
    "resolve_target_depletion",
    "calculate_net_irrigation_requirement",
    "calculate_gross_irrigation_depth",
    "calculate_irrigation_requirement",
    "build_irrigation_schedule",
    "generate_irrigation_scenarios",
]
