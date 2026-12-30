"""Application service reconciling Step 12 irrigation demand against verified water supply."""

from datetime import date as dt_date
from datetime import datetime, timezone
from typing import List, Optional, Sequence

from app.schemas.irrigation import IrrigationMethod, IrrigationRecommendationResponse
from app.schemas.soil_water import InitialScenarioPreset
from app.schemas.water_balance import WaterBalanceDataSource
from app.schemas.water_supply import (
    WaterAllocationLimit,
    WaterDeliveryConstraint,
    WaterSource,
    WaterSupplyAssessment,
    WaterSupplyRecord,
)
from app.services.irrigation_service import IrrigationService
from app.services.water_supply.availability import evaluate_water_availability
from app.services.water_supply.reconciliation import (
    build_water_demand_from_irrigation,
    reconcile_demand_and_supply,
)
from app.services.water_supply.scenarios import generate_water_supply_scenarios
from app.services.water_supply.scheduler import build_daily_supply_schedule
from app.services.water_supply.source_registry import WaterSourceRegistry


class WaterSupplyService:
    """Application-level water availability and demand-supply constraint service."""

    def __init__(self, irrigation_service: Optional[IrrigationService] = None) -> None:
        self._irrigation_service = irrigation_service or IrrigationService()

    async def assess_water_supply(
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
        safety_margin_mm: float = 0.0,
        irrigated_area_ha: Optional[float] = None,
        sources: Optional[List[WaterSource]] = None,
        supply_records: Optional[List[WaterSupplyRecord]] = None,
        allocation_limits: Optional[List[WaterAllocationLimit]] = None,
        delivery_constraint: Optional[WaterDeliveryConstraint] = None,
        reduced_supply_factor: Optional[float] = None,
        hypothetical_allocation_cap_m3: Optional[float] = None,
        comparison_conveyance_efficiencies: Optional[Sequence[float]] = None,
        additional_supply_m3: Optional[float] = None,
        evaluation_time: Optional[datetime] = None,
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
        irrigation_recommendation: Optional[IrrigationRecommendationResponse] = None,
    ) -> WaterSupplyAssessment:
        """Assess whether explicitly supplied water sources and delivery limits satisfy irrigation demand."""
        now_utc = evaluation_time or datetime.now(timezone.utc)

        # Register and validate water sources & records upfront before upstream weather/soil calls
        registry = WaterSourceRegistry(sources=sources)
        for rec in supply_records or []:
            registry.validate_supply_record(rec)

        availability = evaluate_water_availability(
            registry=registry,
            start_date=start_date,
            end_date=end_date,
            supply_records=supply_records,
            allocation_limits=allocation_limits,
            delivery_constraint=delivery_constraint,
            evaluation_time=now_utc,
        )

        if irrigation_recommendation is None:
            resolved_irrigation = await self._irrigation_service.get_irrigation_recommendation(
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
                irrigation_method=irrigation_method,
                application_efficiency=application_efficiency,
                use_documented_method_efficiency=use_documented_method_efficiency,
                target_depletion_mm=target_depletion_mm,
                safety_margin_mm=safety_margin_mm,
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
            if irrigation_recommendation.data_source_mode != data_source_mode:
                raise ValueError(
                    f"Provided irrigation_recommendation mode ({irrigation_recommendation.data_source_mode.value}) "
                    f"does not match requested mode ({data_source_mode.value})."
                )
            resolved_irrigation = irrigation_recommendation

        demand = build_water_demand_from_irrigation(
            irrigation=resolved_irrigation,
            irrigated_area_ha=irrigated_area_ha,
            delivery_constraint=delivery_constraint,
        )
        deficit = reconcile_demand_and_supply(demand=demand, availability=availability)
        schedule_res = build_daily_supply_schedule(
            irrigation=resolved_irrigation,
            availability=availability,
            irrigated_area_ha=irrigated_area_ha,
            delivery_constraint=delivery_constraint,
        )
        scenarios = generate_water_supply_scenarios(
            irrigation=resolved_irrigation,
            demand=demand,
            availability=availability,
            deficit=deficit,
            registry=registry,
            start_date=start_date,
            end_date=end_date,
            supply_records=supply_records,
            allocation_limits=allocation_limits,
            delivery_constraint=delivery_constraint,
            irrigated_area_ha=irrigated_area_ha,
            reduced_supply_factor=reduced_supply_factor,
            hypothetical_allocation_cap_m3=hypothetical_allocation_cap_m3,
            comparison_conveyance_efficiencies=comparison_conveyance_efficiencies,
            additional_supply_m3=additional_supply_m3,
        )

        warnings = list(dict.fromkeys(resolved_irrigation.warnings + schedule_res.warnings))
        assumptions = list(resolved_irrigation.scientific_assumptions) + [
            "1 mm irrigation depth over 1 hectare (10,000 m²) equals 10 m³ water volume.",
            "Field application efficiency (e_a) and source-to-field conveyance efficiency (e_c) are separated without double-counting.",
            "Finite stored volumes are decremented sequentially without re-allocating consumed water across days.",
        ]

        return WaterSupplyAssessment(
            location=resolved_irrigation.location,
            crop_id=resolved_irrigation.crop_id,
            crop_name=resolved_irrigation.crop_name,
            planting_date=resolved_irrigation.planting_date,
            start_date=resolved_irrigation.start_date,
            end_date=resolved_irrigation.end_date,
            data_source_mode=resolved_irrigation.data_source_mode,
            demand=demand,
            sources=registry.list_sources(),
            supply_records=list(supply_records or []),
            allocation_limits=list(allocation_limits or []),
            delivery_constraint=delivery_constraint,
            verified_available_supply_m3=availability.verified_available_volume_m3,
            deficit=deficit,
            daily_schedule=schedule_res.daily_points,
            shortage_dates=schedule_res.shortage_dates,
            first_shortage_date=schedule_res.first_shortage_date,
            scenarios=scenarios,
            completeness_pct=schedule_res.completeness_pct,
            completeness_flag=schedule_res.completeness_flag,
            soil_source=resolved_irrigation.soil_source,
            weather_source=resolved_irrigation.weather_source,
            kc_source=resolved_irrigation.kc_source,
            warnings=warnings,
            scientific_assumptions=assumptions,
            calculated_at=now_utc,
        )
