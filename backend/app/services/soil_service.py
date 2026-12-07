"""Application-level soil intelligence service orchestrating modelled soil profile retrieval."""

from typing import Any, Dict, Optional, Sequence

from app.ingestion.base import BaseIngestionProvider, ProviderStatus
from app.ingestion.providers.soil import (
    SoilDepthCode,
    SoilGridsParameters,
    SoilGridsProvider,
    SoilPropertyCode,
    SoilStatValue,
)
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.soil import ModelledSoilProfile


class SoilService:
    """Service layer coordinating retrieval of modelled soil property profiles.

    Delegates external HTTP retrieval, unit normalization, and uncertainty
    packaging to the configured provider while preserving full provenance metadata.
    """

    DEFAULT_UNSPECIFIED_REGION_ID = "UNSPECIFIED"

    def __init__(
        self,
        provider: Optional[
            BaseIngestionProvider[ModelledSoilProfile, SoilGridsParameters]
        ] = None,
    ) -> None:
        self._provider: BaseIngestionProvider[
            ModelledSoilProfile, SoilGridsParameters
        ] = provider or SoilGridsProvider()

    @property
    def provider(
        self,
    ) -> BaseIngestionProvider[ModelledSoilProfile, SoilGridsParameters]:
        """Return the underlying soil data provider instance."""
        return self._provider

    def build_location_reference(
        self,
        latitude: float,
        longitude: float,
        *,
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
    ) -> LocationReference:
        """Construct a validated LocationReference from coordinates and optional metadata."""
        coordinates = GeoCoordinate(latitude=latitude, longitude=longitude)
        return LocationReference(
            state_id=state_id or self.DEFAULT_UNSPECIFIED_REGION_ID,
            state_name=state_name,
            district_id=district_id or self.DEFAULT_UNSPECIFIED_REGION_ID,
            district_name=district_name,
            block_id=block_id,
            block_name=block_name,
            village_id=village_id,
            village_name=village_name,
            lgd_code=lgd_code,
            coordinates=coordinates,
        )

    async def get_soil_profile(
        self,
        *,
        latitude: float,
        longitude: float,
        properties: Optional[Sequence[SoilPropertyCode]] = None,
        depths: Optional[Sequence[SoilDepthCode]] = None,
        values: Optional[Sequence[SoilStatValue]] = None,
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
    ) -> ModelledSoilProfile:
        """Retrieve a normalized modelled soil profile for a geographic coordinate."""
        location = self.build_location_reference(
            latitude=latitude,
            longitude=longitude,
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
        param_kwargs: Dict[str, Any] = {"location": location}
        if properties is not None:
            param_kwargs["properties"] = list(properties)
        if depths is not None:
            param_kwargs["depths"] = list(depths)
        if values is not None:
            param_kwargs["values"] = list(values)

        params = SoilGridsParameters(**param_kwargs)
        result = await self._provider.ingest(params, verify_first=verify_first)
        return result.data

    async def check_provider_status(self) -> ProviderStatus:
        """Verify upstream availability of the configured soil data provider."""
        return await self._provider.verify_access()
