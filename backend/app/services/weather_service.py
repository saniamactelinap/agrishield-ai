"""Application-level weather service orchestrating forecast retrieval."""

from typing import Optional

from app.ingestion.base import BaseIngestionProvider, IngestionResult, ProviderStatus
from app.ingestion.providers.weather import (
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import WeatherForecastSeries


class WeatherService:
    """Service layer coordinating agricultural weather forecast retrieval.

    Delegates external HTTP retrieval, unit checks, and UTC normalization to
    the configured forecast provider while preserving full provenance metadata.
    """

    DEFAULT_UNSPECIFIED_REGION_ID = "UNSPECIFIED"

    def __init__(
        self,
        provider: Optional[
            BaseIngestionProvider[WeatherForecastSeries, OpenMeteoForecastParameters]
        ] = None,
    ) -> None:
        self._provider: BaseIngestionProvider[
            WeatherForecastSeries, OpenMeteoForecastParameters
        ] = provider or OpenMeteoForecastProvider()

    @property
    def provider(
        self,
    ) -> BaseIngestionProvider[WeatherForecastSeries, OpenMeteoForecastParameters]:
        """Return the underlying weather forecast provider instance."""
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

    async def get_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        granularity: ForecastGranularity = ForecastGranularity.DAILY,
        forecast_days: int = 7,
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
    ) -> IngestionResult[WeatherForecastSeries]:
        """Retrieve normalized weather forecasts and provenance for a coordinate point."""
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
        params = OpenMeteoForecastParameters(
            location=location,
            granularity=granularity,
            forecast_days=forecast_days,
        )
        return await self._provider.ingest(params, verify_first=verify_first)

    async def check_provider_status(self) -> ProviderStatus:
        """Verify upstream availability of the configured weather provider."""
        return await self._provider.verify_access()
