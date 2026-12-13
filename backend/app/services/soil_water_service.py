"""Application service orchestrating root-zone soil hydraulics, capacity, and water balance."""

from datetime import date as dt_date
from datetime import datetime, timezone
from typing import Optional

from app.data.crop_coefficients import CropCoefficientRegistry, get_default_registry
from app.data.crop_rooting import CropRootingRegistry, get_default_rooting_registry
from app.ingestion.providers.soil import SoilDepthCode, SoilPropertyCode
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.crop_coefficient import PeriodCropWaterSummary
from app.schemas.soil import ModelledSoilProfile
from app.schemas.soil_water import (
    InitialScenarioPreset,
    PeriodSoilWaterSummary,
    SoilHydraulicProperties,
    SoilWaterCalculationStatus,
)
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.crop_water_service import CropWaterService
from app.services.soil_service import SoilService
from app.services.soil_water.root_zone import calculate_effective_rooting_depth
from app.services.soil_water.water_accounting import (
    _compute_period_soil_water_balance_with_inputs,
)

REQUIRED_HYDRAULIC_SOIL_PROPERTIES = (
    SoilPropertyCode.CLAY,
    SoilPropertyCode.SAND,
    SoilPropertyCode.SILT,
    SoilPropertyCode.SOC,
    SoilPropertyCode.BDOD,
)

ALL_SOILGRIDS_DEPTHS = (
    SoilDepthCode.D0_5,
    SoilDepthCode.D5_15,
    SoilDepthCode.D15_30,
    SoilDepthCode.D30_60,
    SoilDepthCode.D60_100,
    SoilDepthCode.D100_200,
)


class SoilWaterService:
    """Application service coordinating SoilService, CropWaterService, rooting registry, and PTFs."""

    def __init__(
        self,
        soil_service: Optional[SoilService] = None,
        crop_water_service: Optional[CropWaterService] = None,
        rooting_registry: Optional[CropRootingRegistry] = None,
        kc_registry: Optional[CropCoefficientRegistry] = None,
    ) -> None:
        self._soil_service = soil_service or SoilService()
        self._crop_water_service = crop_water_service or CropWaterService()
        self._rooting_registry = rooting_registry or get_default_rooting_registry()
        self._kc_registry = kc_registry or get_default_registry()

    async def get_soil_water_balance(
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
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
        crop_water_summary: Optional[PeriodCropWaterSummary] = None,
        soil_profile: Optional[ModelledSoilProfile] = None,
    ) -> PeriodSoilWaterSummary:
        """Compute daily root-zone soil water balance and stress threshold crossings.

        Requires an explicit initial condition (``initial_depletion_mm``,
        ``measured_vwc_m3_m3``, or ``initial_scenario``). Never assumes field capacity
        silently or labels SoilGrids modelled properties as field observations.
        """
        if end_date < start_date:
            raise ValueError(f"end_date ({end_date}) cannot be earlier than start_date ({start_date})")

        provided_initial = sum(
            x is not None for x in (initial_depletion_mm, measured_vwc_m3_m3, initial_scenario)
        )
        if provided_initial == 0:
            raise ValueError(
                "An explicit initial soil-water condition is required "
                "(initial_depletion_mm, measured_vwc_m3_m3, or initial_scenario); "
                "field capacity is never silently assumed."
            )
        if provided_initial > 1:
            raise ValueError(
                "Specify at most one initial soil-water input "
                "(initial_depletion_mm, measured_vwc_m3_m3, or initial_scenario)."
            )

        if (override_field_capacity_m3_m3 is None) != (override_wilting_point_m3_m3 is None):
            raise ValueError(
                "Both override_field_capacity_m3_m3 and override_wilting_point_m3_m3 must be "
                "provided together when overriding soil hydraulic properties."
            )

        crop_profile = self._kc_registry.require_profile(crop_id)
        rooting_profile = self._rooting_registry.require_profile(crop_id)

        if crop_water_summary is None:
            resolved_crop_water = await self._crop_water_service.get_crop_water(
                latitude=latitude,
                longitude=longitude,
                crop_id=crop_profile.crop_id,
                start_date=start_date,
                end_date=end_date,
                planting_date=planting_date,
                expected_harvest_date=expected_harvest_date,
                data_source_mode=data_source_mode,
                elevation_m=elevation_m,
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
            if crop_water_summary.crop_id != crop_profile.crop_id:
                raise ValueError(
                    f"Provided crop_water_summary crop_id ('{crop_water_summary.crop_id}') "
                    f"does not match requested crop_id ('{crop_profile.crop_id}')."
                )
            if crop_water_summary.data_source_mode != data_source_mode:
                raise ValueError(
                    f"Provided crop_water_summary mode ({crop_water_summary.data_source_mode.value}) "
                    f"does not match requested mode ({data_source_mode.value})."
                )
            resolved_crop_water = crop_water_summary

        override_hydraulics: Optional[SoilHydraulicProperties] = None
        resolved_soil_profile: Optional[ModelledSoilProfile] = soil_profile

        if override_field_capacity_m3_m3 is not None and override_wilting_point_m3_m3 is not None:
            # Resolve max depth for override label consistency
            zrs = [
                calculate_effective_rooting_depth(
                    rooting_profile=rooting_profile,
                    crop_profile=crop_profile,
                    target_date=rec.date,
                    planting_date=resolved_crop_water.planting_date,
                    override_rooting_depth_m=override_rooting_depth_m,
                )[0]
                for rec in resolved_crop_water.daily_records
            ]
            max_zr = max([z for z in zrs if z is not None], default=rooting_profile.max_rooting_depth_m)
            bottom_cm = max_zr * 100.0
            override_hydraulics = SoilHydraulicProperties(
                depth_interval_label=f"0-{bottom_cm:g}cm",
                top_depth_cm=0.0,
                bottom_depth_cm=bottom_cm,
                field_capacity_m3_m3=override_field_capacity_m3_m3,
                wilting_point_m3_m3=override_wilting_point_m3_m3,
                available_water_capacity_m3_m3=override_field_capacity_m3_m3 - override_wilting_point_m3_m3,
                estimation_method="Explicit user-supplied hydraulic override",
                source_publication="User-provided FC/WP override values",
                soil_input_provenance=DataSourceMetadata(
                    source_name="User-supplied soil hydraulic override",
                    source_type=DataSourceType.ESTIMATED,
                    retrieved_at=datetime.now(timezone.utc),
                    source_record_id="USER-HYDRAULIC-OVERRIDE",
                ),
                quality_flags=["USER_SUPPLIED_HYDRAULIC_OVERRIDE"],
                is_user_override=True,
                status=SoilWaterCalculationStatus.VALID,
                status_reason=None,
            )
        elif resolved_soil_profile is None:
            resolved_soil_profile = await self._soil_service.get_soil_profile(
                latitude=latitude,
                longitude=longitude,
                properties=REQUIRED_HYDRAULIC_SOIL_PROPERTIES,
                depths=ALL_SOILGRIDS_DEPTHS,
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

        return _compute_period_soil_water_balance_with_inputs(
            crop_water=resolved_crop_water,
            soil_profile=resolved_soil_profile,
            crop_profile=crop_profile,
            rooting_profile=rooting_profile,
            override_hydraulics=override_hydraulics,
            override_rooting_depth_m=override_rooting_depth_m,
            initial_depletion_mm=initial_depletion_mm,
            measured_vwc_m3_m3=measured_vwc_m3_m3,
            measured_source_name=measured_source_name,
            measured_timestamp=measured_timestamp,
            initial_scenario=initial_scenario,
        )
