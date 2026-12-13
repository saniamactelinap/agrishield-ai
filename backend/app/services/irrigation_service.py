"""Application service orchestrating root-zone irrigation requirement estimation, scheduling, and scenarios."""

from datetime import date as dt_date
from datetime import datetime, timezone
from typing import Optional, Sequence, Tuple

from app.schemas.irrigation import (
    IrrigationMethod,
    IrrigationRecommendationResponse,
    IrrigationTriggerStatus,
)
from app.schemas.soil_water import InitialScenarioPreset, PeriodSoilWaterSummary
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.irrigation.requirement import (
    calculate_irrigation_requirement,
    resolve_application_efficiency,
)
from app.services.irrigation.scenarios import generate_irrigation_scenarios
from app.services.irrigation.scheduler import build_irrigation_schedule
from app.services.irrigation.trigger import evaluate_irrigation_trigger
from app.services.soil_water_service import SoilWaterService


class IrrigationService:
    """Application-level irrigation decision-support service reusing SoilWaterService."""

    def __init__(self, soil_water_service: Optional[SoilWaterService] = None) -> None:
        self._soil_water_service = soil_water_service or SoilWaterService()

    async def get_irrigation_recommendation(
        self,
        *,
        latitude: float,
        longitude: float,
        crop_id: str,
        start_date: dt_date,
        end_date: dt_date,
        planting_date: Optional[dt_date] = None,
        expected_harvest_date: Optional[dt_date] = None,
        data_source_mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
        elevation_m: Optional[float] = None,
        initial_depletion_mm: Optional[float] = None,
        measured_vwc_m3_m3: Optional[float] = None,
        measured_source_name: Optional[str] = None,
        measured_timestamp: Optional[datetime] = None,
        initial_scenario: Optional[InitialScenarioPreset] = None,
        override_rooting_depth_m: Optional[float] = None,
        override_field_capacity_m3_m3: Optional[float] = None,
        override_wilting_point_m3_m3: Optional[float] = None,
        irrigation_method: Optional[IrrigationMethod] = None,
        application_efficiency: Optional[float] = None,
        use_documented_method_efficiency: bool = False,
        target_depletion_mm: Optional[float] = None,
        conservative_target_depletion_mm: Optional[float] = None,
        safety_margin_mm: float = 0.0,
        include_forecast_comparison: bool = True,
        comparison_efficiencies: Optional[Sequence[Tuple[Optional[IrrigationMethod], float]]] = None,
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
        soil_water_summary: Optional[PeriodSoilWaterSummary] = None,
    ) -> IrrigationRecommendationResponse:
        """Estimate root-zone trigger status, net/gross requirements, daily schedule, and scenarios.

        Delegates soil, weather, crop-water, and root-zone calculations to ``SoilWaterService``
        to eliminate redundant data fetching and preserve end-to-end scientific provenance.
        """
        now_utc = datetime.now(timezone.utc)

        # Validate efficiency inputs upfront before issuing network calls when invalid
        efficiency = resolve_application_efficiency(
            irrigation_method=irrigation_method,
            application_efficiency=application_efficiency,
            use_documented_method_efficiency=use_documented_method_efficiency,
            evaluated_at=now_utc,
        )

        if soil_water_summary is None:
            resolved_soil_water = await self._soil_water_service.get_soil_water_balance(
                latitude=latitude,
                longitude=longitude,
                crop_id=crop_id,
                start_date=start_date,
                end_date=end_date,
                planting_date=planting_date,
                expected_harvest_date=expected_harvest_date,
                data_source_mode=data_source_mode,
                elevation_m=elevation_m,
                initial_depletion_mm=initial_depletion_mm,
                measured_vwc_m3_m3=measured_vwc_m3_m3,
                measured_source_name=measured_source_name,
                measured_timestamp=measured_timestamp,
                initial_scenario=initial_scenario,
                override_rooting_depth_m=override_rooting_depth_m,
                override_field_capacity_m3_m3=override_field_capacity_m3_m3,
                override_wilting_point_m3_m3=override_wilting_point_m3_m3,
                state_id=state_id,
                state_name=state_name,
                district_id=district_id,
                district_name=district_name,
                block_id=block_id,
                block_name=block_name,
                village_id=village_id,
                village_name=village_name,
                lgd_code=lgd_code,
            )
        else:
            if soil_water_summary.data_source_mode != data_source_mode:
                raise ValueError(
                    f"Provided soil_water_summary mode ({soil_water_summary.data_source_mode.value}) "
                    f"does not match requested mode ({data_source_mode.value})."
                )
            resolved_soil_water = soil_water_summary

        # Build simulated daily schedule (also validates target_depletion_mm vs daily TAW bounds)
        schedule = build_irrigation_schedule(
            soil_water=resolved_soil_water,
            efficiency=efficiency,
            target_depletion_mm=target_depletion_mm,
            safety_margin_mm=safety_margin_mm,
            include_rainfall=True,
            evaluated_at=now_utc,
        )

        valid_soil_days = [
            rec for rec in resolved_soil_water.daily_records if rec.ending_depletion_mm is not None
        ]
        last_valid_day = valid_soil_days[-1] if valid_soil_days else None
        eval_date = last_valid_day.date if last_valid_day is not None else resolved_soil_water.end_date
        eval_dr = last_valid_day.ending_depletion_mm if last_valid_day is not None else None
        eval_taw = last_valid_day.taw_mm if last_valid_day is not None else None
        eval_raw = last_valid_day.raw_mm if last_valid_day is not None else None

        trigger = evaluate_irrigation_trigger(
            target_date=eval_date,
            crop_id=resolved_soil_water.crop_id,
            depletion_mm=eval_dr,
            raw_mm=eval_raw,
            taw_mm=eval_taw,
            safety_margin_mm=safety_margin_mm,
        )

        # Calculate immediate end-of-window replenishment requirement relative to target
        immediate_req = calculate_irrigation_requirement(
            target_date=eval_date,
            crop_id=resolved_soil_water.crop_id,
            current_depletion_mm=eval_dr,
            taw_mm=eval_taw,
            raw_mm=eval_raw,
            target_depletion_mm=target_depletion_mm,
            irrigation_method=irrigation_method,
            application_efficiency=application_efficiency,
            use_documented_method_efficiency=use_documented_method_efficiency,
            evaluated_at=now_utc,
        )

        # Build comparison scenarios only when valid schedule days exist (else empty list)
        scenarios = (
            generate_irrigation_scenarios(
                soil_water=resolved_soil_water,
                baseline_schedule=schedule,
                efficiency=efficiency,
                target_depletion_mm=target_depletion_mm,
                conservative_target_depletion_mm=conservative_target_depletion_mm,
                safety_margin_mm=safety_margin_mm,
                include_forecast_comparison=include_forecast_comparison,
                comparison_efficiencies=comparison_efficiencies,
                evaluated_at=now_utc,
            )
            if schedule.valid_days > 0
            else []
        )

        warnings = list(schedule.warnings)
        if trigger.status == IrrigationTriggerStatus.UNAVAILABLE:
            warnings.append(trigger.reason)
        if not resolved_soil_water.warnings:
            warnings.append(
                "Physical water supply availability, canal schedules, and pump capacity are not verified."
            )

        return IrrigationRecommendationResponse(
            location=resolved_soil_water.location,
            crop_id=resolved_soil_water.crop_id,
            crop_name=resolved_soil_water.crop_name,
            planting_date=resolved_soil_water.planting_date,
            start_date=resolved_soil_water.start_date,
            end_date=resolved_soil_water.end_date,
            data_source_mode=resolved_soil_water.data_source_mode,
            initial_condition=resolved_soil_water.initial_condition,
            hydraulic_properties=resolved_soil_water.hydraulic_properties,
            rooting_profile=resolved_soil_water.rooting_profile,
            current_depletion_mm=eval_dr,
            taw_mm=eval_taw,
            raw_mm=eval_raw,
            trigger_assessment=trigger,
            immediate_requirement=immediate_req,
            efficiency=efficiency,
            schedule=schedule,
            scenarios=scenarios,
            soil_source=resolved_soil_water.soil_source,
            weather_source=resolved_soil_water.weather_source,
            kc_source=resolved_soil_water.kc_source,
            completeness_pct=schedule.completeness_pct,
            completeness_flag=schedule.completeness_flag,
            status_reason=resolved_soil_water.status_reason,
            warnings=warnings,
            scientific_assumptions=list(schedule.scientific_assumptions),
            calculated_at=now_utc,
        )
