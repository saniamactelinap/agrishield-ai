"""Application service orchestrating FAO-56 single crop coefficient (Kc) and ETc calculations."""

from datetime import date as dt_date
from typing import Optional

from app.data.crop_coefficients import (
    CropCoefficientRegistry,
    get_default_registry,
)
from app.schemas.crop_coefficient import PeriodCropWaterSummary
from app.schemas.water_balance import PeriodWaterBalance, WaterBalanceDataSource
from app.services.crop_water.etc import calculate_period_crop_water
from app.services.water_balance_service import WaterBalanceService


class CropWaterService:
    """Application-level service combining crop coefficient registry, daily Kc, and ET0."""

    def __init__(
        self,
        water_balance_service: Optional[WaterBalanceService] = None,
        registry: Optional[CropCoefficientRegistry] = None,
    ) -> None:
        """Initialize service with optional dependency-injected WaterBalanceService and registry."""
        self._water_balance_service = water_balance_service or WaterBalanceService()
        self._registry = registry or get_default_registry()

    @property
    def registry(self) -> CropCoefficientRegistry:
        """Return the active crop coefficient registry."""
        return self._registry

    async def get_crop_water(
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
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
        verify_first: bool = False,
        water_balance: Optional[PeriodWaterBalance] = None,
    ) -> PeriodCropWaterSummary:
        """Calculate daily and period crop evapotranspiration (ETc = Kc * ET0).

        - Validates that ``crop_id`` resolves to a sourced FAO-56 profile in the registry
          before issuing any weather/ET0 request (raises ``UnsupportedCropError`` otherwise).
        - Reuses an already-fetched ``water_balance`` when supplied, otherwise delegates
          ET0 and meteorological provenance retrieval to ``WaterBalanceService``.
        - Preserves missing-calendar uncertainty when ``planting_date`` is omitted by returning
          an explicit ``MISSING_CALENDAR`` summary with preserved ET0 values.
        """
        if end_date < start_date:
            raise ValueError(f"end_date ({end_date}) cannot be earlier than start_date ({start_date})")
        if planting_date is not None and expected_harvest_date is not None and expected_harvest_date < planting_date:
            raise ValueError(
                f"expected_harvest_date ({expected_harvest_date}) cannot be earlier than planting_date ({planting_date})"
            )

        profile = self._registry.require_profile(crop_id)

        if water_balance is None:
            resolved_water_balance = await self._water_balance_service.get_water_balance(
                latitude=latitude,
                longitude=longitude,
                start_date=start_date,
                end_date=end_date,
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
                verify_first=verify_first,
            )
        else:
            if water_balance.data_source_mode != data_source_mode:
                raise ValueError(
                    f"Provided water_balance data_source_mode ({water_balance.data_source_mode.value}) "
                    f"does not match requested mode ({data_source_mode.value})"
                )
            if water_balance.start_date != start_date or water_balance.end_date != end_date:
                raise ValueError(
                    f"Provided water_balance range ({water_balance.start_date} to {water_balance.end_date}) "
                    f"does not match requested range ({start_date} to {end_date})"
                )
            resolved_water_balance = water_balance

        return calculate_period_crop_water(
            water_balance=resolved_water_balance,
            crop_id=profile.crop_id,
            profile=profile,
            planting_date=planting_date,
            expected_harvest_date=expected_harvest_date,
        )
