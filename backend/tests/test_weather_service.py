import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional
import pytest

from app.ingestion.base import BaseIngestionProvider, IngestionResult, ProviderStatus
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.weather import (
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.weather import WeatherForecastPoint, WeatherForecastSeries
from app.services.weather_service import WeatherService


class StubWeatherProvider(
    BaseIngestionProvider[WeatherForecastSeries, OpenMeteoForecastParameters]
):
    """Deterministic test double implementing BaseIngestionProvider for WeatherService."""

    def __init__(
        self,
        *,
        error_to_raise: Optional[Exception] = None,
        status_accessible: bool = True,
    ) -> None:
        self.error_to_raise = error_to_raise
        self.status_accessible = status_accessible
        self.captured_params: List[OpenMeteoForecastParameters] = []

    @property
    def provider_name(self) -> str:
        return "Open-Meteo"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.FORECAST

    async def verify_access(self) -> ProviderStatus:
        return ProviderStatus(
            provider_name=self.provider_name,
            is_accessible=self.status_accessible,
            checked_at=datetime.now(timezone.utc),
            response_time_ms=12.5,
            status_message="OK" if self.status_accessible else "Unavailable",
        )

    async def fetch_raw(self, params: OpenMeteoForecastParameters) -> Any:
        self.captured_params.append(params)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        return {"granularity": params.granularity.value, "days": params.forecast_days}

    def normalize(
        self,
        raw_data: Any,
        params: OpenMeteoForecastParameters,
    ) -> WeatherForecastSeries:
        now = datetime.now(timezone.utc)
        target = now + timedelta(days=1)
        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=now,
            source_record_id=f"open-meteo:{params.granularity.value}:10.7867,79.1378",
        )
        point = WeatherForecastPoint(
            forecast_generated_at=now,
            forecast_target_time=target,
            lead_time_hours=24,
            location=params.location,
            temp_min_c=23.5,
            temp_max_c=32.0,
            expected_rainfall_mm=4.5,
            rainfall_probability_pct=65.0,
            relative_humidity_pct=74.0,
            wind_speed_kmh=14.0,
            source=metadata,
        )
        return WeatherForecastSeries(
            series_id=f"open-meteo-{params.granularity.value}-stub",
            generated_at=now,
            location=params.location,
            points=[point],
            source=metadata,
        )


def test_service_defaults_to_open_meteo_provider():
    service = WeatherService()
    assert isinstance(service.provider, OpenMeteoForecastProvider)


def test_service_hourly_forecast_retrieval():
    provider = StubWeatherProvider()
    service = WeatherService(provider=provider)

    result = asyncio.run(
        service.get_forecast(
            latitude=10.7867,
            longitude=79.1378,
            granularity=ForecastGranularity.HOURLY,
            forecast_days=3,
        )
    )

    assert isinstance(result, IngestionResult)
    assert result.data.series_id == "open-meteo-hourly-stub"
    assert len(result.data.points) == 1
    assert result.data.source.source_name == "Open-Meteo"
    assert result.data.source.source_type == DataSourceType.FORECAST
    assert result.metadata.source_name == "Open-Meteo"
    assert result.metadata.source_type == DataSourceType.FORECAST


def test_service_daily_forecast_retrieval_and_parameter_construction():
    provider = StubWeatherProvider()
    service = WeatherService(provider=provider)

    result = asyncio.run(
        service.get_forecast(
            latitude=11.0168,
            longitude=76.9558,
            granularity=ForecastGranularity.DAILY,
            forecast_days=10,
            state_id="ST-TN",
            state_name="Tamil Nadu",
            district_id="DT-CBE",
            district_name="Coimbatore",
            block_id="BK-POL",
            block_name="Pollachi",
            lgd_code=5812,
        )
    )

    assert len(provider.captured_params) == 1
    sent = provider.captured_params[0]
    assert sent.granularity == ForecastGranularity.DAILY
    assert sent.forecast_days == 10
    assert sent.location.coordinates.latitude == 11.0168
    assert sent.location.coordinates.longitude == 76.9558
    assert sent.location.state_id == "ST-TN"
    assert sent.location.district_id == "DT-CBE"
    assert sent.location.block_id == "BK-POL"
    assert sent.location.lgd_code == 5812

    assert result.data.location.district_name == "Coimbatore"
    assert result.data.points[0].temp_min_c == 23.5
    assert result.data.points[0].temp_max_c == 32.0
    assert result.data.points[0].expected_rainfall_mm == 4.5


def test_service_defaults_unspecified_administrative_ids():
    provider = StubWeatherProvider()
    service = WeatherService(provider=provider)

    asyncio.run(service.get_forecast(latitude=10.7867, longitude=79.1378))

    sent = provider.captured_params[0]
    assert sent.location.state_id == WeatherService.DEFAULT_UNSPECIFIED_REGION_ID
    assert sent.location.district_id == WeatherService.DEFAULT_UNSPECIFIED_REGION_ID


def test_service_preserves_provenance_metadata():
    provider = StubWeatherProvider()
    service = WeatherService(provider=provider)

    result = asyncio.run(
        service.get_forecast(
            latitude=10.7867,
            longitude=79.1378,
            granularity=ForecastGranularity.DAILY,
        )
    )

    series = result.data
    assert series.source.source_name == "Open-Meteo"
    assert series.source.source_type == DataSourceType.FORECAST
    assert series.source.retrieved_at.tzinfo == timezone.utc
    assert series.source.source_record_id == "open-meteo:daily:10.7867,79.1378"
    assert series.points[0].source == series.source


@pytest.mark.parametrize(
    "error",
    [
        ProviderConnectionError("Upstream unreachable", provider_name="Open-Meteo"),
        ProviderRateLimitError(
            "Rate limit exceeded",
            provider_name="Open-Meteo",
            retry_after_seconds=60.0,
        ),
        ProviderAuthenticationError("Forbidden", provider_name="Open-Meteo"),
        DataExtractionError("Malformed JSON", provider_name="Open-Meteo"),
        SchemaNormalizationError("Invalid units", provider_name="Open-Meteo"),
    ],
)
def test_service_propagates_provider_failures_without_fallback(error):
    provider = StubWeatherProvider(error_to_raise=error)
    service = WeatherService(provider=provider)

    with pytest.raises(type(error)) as exc_info:
        asyncio.run(service.get_forecast(latitude=10.7867, longitude=79.1378))

    assert exc_info.value is error


def test_service_check_provider_status():
    provider = StubWeatherProvider(status_accessible=True)
    service = WeatherService(provider=provider)
    status = asyncio.run(service.check_provider_status())
    assert status.is_accessible is True
    assert status.provider_name == "Open-Meteo"
