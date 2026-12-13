"""Transparent irrigation scenario comparison engine (no unvalidated optimality claims)."""

from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple

from app.schemas.irrigation import (
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationMethod,
    IrrigationScenario,
    IrrigationSchedule,
)
from app.schemas.soil_water import PeriodSoilWaterSummary
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.irrigation.requirement import resolve_application_efficiency
from app.services.irrigation.scheduler import build_irrigation_schedule


def _make_scenario(
    *,
    scenario_id: str,
    scenario_name: str,
    scenario_description: str,
    assumptions: List[str],
    rainfall_assumption: str,
    schedule: IrrigationSchedule,
    baseline_schedule: IrrigationSchedule,
    efficiency: Optional[IrrigationEfficiency],
    limitations: List[str],
    forecast_uncertainty_note: Optional[str] = None,
) -> IrrigationScenario:
    net = schedule.total_net_irrigation_mm
    gross = schedule.total_gross_irrigation_mm
    base_net = baseline_schedule.total_net_irrigation_mm
    base_gross = baseline_schedule.total_gross_irrigation_mm

    diff_net: Optional[float] = None
    saved_net: Optional[float] = None
    if net is not None and base_net is not None:
        diff_net = net - base_net
        saved_net = max(0.0, base_net - net)

    diff_gross: Optional[float] = None
    saved_gross: Optional[float] = None
    if gross is not None and base_gross is not None:
        diff_gross = gross - base_gross
        saved_gross = max(0.0, base_gross - gross)

    return IrrigationScenario(
        scenario_id=scenario_id,
        scenario_name=scenario_name,
        scenario_description=scenario_description,
        assumptions=assumptions,
        rainfall_assumption=rainfall_assumption,
        forecast_uncertainty_note=forecast_uncertainty_note,
        efficiency=efficiency,
        schedule=schedule,
        net_irrigation_mm=net,
        gross_irrigation_mm=gross,
        water_saved_net_mm=saved_net,
        water_saved_gross_mm=saved_gross,
        difference_from_baseline_net_mm=diff_net,
        difference_from_baseline_gross_mm=diff_gross,
        completeness_pct=schedule.completeness_pct,
        limitations=limitations,
    )


def generate_irrigation_scenarios(
    *,
    soil_water: PeriodSoilWaterSummary,
    baseline_schedule: IrrigationSchedule,
    efficiency: Optional[IrrigationEfficiency] = None,
    target_depletion_mm: Optional[float] = None,
    conservative_target_depletion_mm: Optional[float] = None,
    safety_margin_mm: float = 0.0,
    include_forecast_comparison: bool = True,
    comparison_efficiencies: Optional[Sequence[Tuple[Optional[IrrigationMethod], float]]] = None,
    evaluated_at: Optional[datetime] = None,
) -> List[IrrigationScenario]:
    """Generate comparative irrigation scenarios relative to a RAW-triggered baseline.

    Scenario A: Baseline RAW threshold replenishment.
    Scenario B: Explicit conservative target replenishment (when supplied).
    Scenario C: Zero-rainfall vs weather-rainfall comparison (highlights forecast/rainfall reliance).
    Scenario D: Application-efficiency comparisons (only for explicitly supplied efficiencies).
    """
    now_utc = evaluated_at or datetime.now(timezone.utc)
    is_forecast = soil_water.data_source_mode == WaterBalanceDataSource.FORECAST
    rain_label = (
        f"Uses Open-Meteo FORECAST rainfall ({soil_water.weather_source.source_name})"
        if is_forecast
        else f"Uses historical {soil_water.weather_source.source_type.value} rainfall ({soil_water.weather_source.source_name})"
    )
    forecast_note = (
        "Forecast rainfall is uncertain and must not be treated as guaranteed observed precipitation."
        if is_forecast
        else None
    )

    # Ensure Scenario A baseline always represents replenishment to RAW threshold for clean cross-comparison
    if target_depletion_mm is None:
        raw_baseline_schedule = baseline_schedule
    else:
        raw_baseline_schedule = build_irrigation_schedule(
            soil_water=soil_water,
            efficiency=efficiency,
            target_depletion_mm=None,
            safety_margin_mm=safety_margin_mm,
            include_rainfall=True,
            evaluated_at=now_utc,
        )

    scenarios: List[IrrigationScenario] = [
        _make_scenario(
            scenario_id="scenario_a_raw_replenishment",
            scenario_name="Replenishment to RAW Threshold",
            scenario_description=(
                "Baseline schedule triggering irrigation when Dr > RAW and replenishing to the daily RAW threshold."
            ),
            assumptions=list(raw_baseline_schedule.scientific_assumptions),
            rainfall_assumption=rain_label,
            forecast_uncertainty_note=forecast_note,
            efficiency=efficiency,
            schedule=raw_baseline_schedule,
            baseline_schedule=raw_baseline_schedule,
            limitations=[
                "Does not verify local water-supply availability or canal/pump delivery constraints.",
                "Modelled threshold policy; not guaranteed optimal for yield or economic return.",
            ],
        )
    ]

    # Scenario B: Explicit target replenishment (either conservative override or caller target)
    explicit_target = (
        conservative_target_depletion_mm
        if conservative_target_depletion_mm is not None
        else target_depletion_mm
    )
    if explicit_target is not None:
        sched_b = (
            baseline_schedule
            if (target_depletion_mm == explicit_target and conservative_target_depletion_mm is None)
            else build_irrigation_schedule(
                soil_water=soil_water,
                efficiency=efficiency,
                target_depletion_mm=explicit_target,
                safety_margin_mm=safety_margin_mm,
                include_rainfall=True,
                evaluated_at=now_utc,
            )
        )
        scenarios.append(
            _make_scenario(
                scenario_id="scenario_b_target_replenishment",
                scenario_name=f"Configured Target Replenishment ({explicit_target:.1f} mm)",
                scenario_description=(
                    f"Replenishes triggered root-zone depletion down to Dr_target = {explicit_target:.2f} mm."
                ),
                assumptions=list(sched_b.scientific_assumptions),
                rainfall_assumption=rain_label,
                forecast_uncertainty_note=forecast_note,
                efficiency=efficiency,
                schedule=sched_b,
                baseline_schedule=raw_baseline_schedule,
                limitations=[
                    "Lower target depletion increases single-event volume and buffers subsequent dry days, "
                    "not accounting for field drainage or water-supply caps.",
                ],
            )
        )

    # Scenario C: No-rainfall stress-test vs weather-informed schedule
    if include_forecast_comparison:
        sched_no_rain = build_irrigation_schedule(
            soil_water=soil_water,
            efficiency=efficiency,
            target_depletion_mm=target_depletion_mm,
            safety_margin_mm=safety_margin_mm,
            include_rainfall=False,
            evaluated_at=now_utc,
        )
        scenarios.append(
            _make_scenario(
                scenario_id="scenario_c_zero_rainfall_contingency",
                scenario_name="Zero-Rainfall Contingency (Rain-Excluded)",
                scenario_description=(
                    "Conservative contingency assuming zero precipitation (ignores forecast/period rainfall) "
                    "compared against the weather-informed RAW baseline."
                ),
                assumptions=list(sched_no_rain.scientific_assumptions),
                rainfall_assumption="Assumes 0.0 mm rainfall throughout period (contingency comparison)",
                forecast_uncertainty_note=(
                    "Quantifies reliance on forecast rainfall by isolating irrigation needed if forecasted rain fails."
                    if is_forecast
                    else "Isolates rainfall contribution over the historical period."
                ),
                efficiency=efficiency,
                schedule=sched_no_rain,
                baseline_schedule=raw_baseline_schedule,
                limitations=[
                    "Represents upper-bound dry-weather demand if zero rain occurs; ignores localized convective storms.",
                ],
            )
        )

    # Scenario D: Application-efficiency comparisons ONLY for explicitly supplied efficiencies
    if comparison_efficiencies:
        for idx, (comp_method, comp_eff_val) in enumerate(comparison_efficiencies, start=1):
            comp_eff = resolve_application_efficiency(
                irrigation_method=comp_method,
                application_efficiency=comp_eff_val,
                evaluated_at=now_utc,
            )
            if comp_eff.status != IrrigationCalculationStatus.VALID:
                continue
            sched_eff = build_irrigation_schedule(
                soil_water=soil_water,
                efficiency=comp_eff,
                target_depletion_mm=target_depletion_mm,
                safety_margin_mm=safety_margin_mm,
                include_rainfall=True,
                evaluated_at=now_utc,
            )
            method_tag = comp_method.value.lower() if comp_method is not None else "custom"
            scenarios.append(
                _make_scenario(
                    scenario_id=f"scenario_d_efficiency_{idx}_{method_tag}",
                    scenario_name=f"Efficiency Comparison ({method_tag.title()} e_a={comp_eff_val:.2f})",
                    scenario_description=(
                        f"Evaluates gross field application under supplied efficiency e_a={comp_eff_val:.2f}."
                    ),
                    assumptions=list(sched_eff.scientific_assumptions)
                    + [f"Field application efficiency explicitly supplied as {comp_eff_val:.2f}."],
                    rainfall_assumption=rain_label,
                    forecast_uncertainty_note=forecast_note,
                    efficiency=comp_eff,
                    schedule=sched_eff,
                    baseline_schedule=raw_baseline_schedule,
                    limitations=[
                        "Gross savings reflect field application losses only; upstream conveyance efficiency is excluded.",
                    ],
                )
            )

    return scenarios
