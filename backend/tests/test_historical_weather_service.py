import asyncio
from datetime import date, datetime, timezone
from typing import Any, List, Optional
import pytest

from app.ingestion.base import BaseIngestionProvider, ProviderStatus
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.weather import (
    Era5Dataset,
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.weather import (
    HistoricalWeatherPoint,
    HistoricalWeatherSeries,
    WeatherForecastPoint,
    WeatherForecastSeries,
)
from app.services.weather_service import WeatherService


class StubEra5Provider(
    BaseIngestionProvider[HistoricalWeatherSeries, Era5Parameters]
):
    """Deterministic stub implementing BaseIngestionProvider for historical ERA5 tests."""

    def __init__(
        self,
        *,
        error_to_raise: Optional[Exception] = None,
        status_accessible: bool = True,
    ) -> None:
        self.error_to_raise = error_to_raise
        self.status_accessible = status_accessible
        self.captured_params: List[Era5Parameters] = []

    @property
    def provider_name(self) -> str:
        return "Open-Meteo"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.REANALYSIS

    @property
    def default_spatial_resolution_m(self) -> float:
        return 25000.0

    async def verify_access(self) -> ProviderStatus:
        return ProviderStatus(
            provider_name=self.provider_name,
            is_accessible=self.status_accessible,
            checked_at=datetime.now(timezone.utc),
            response_time_ms=14.2,
            status_message="ERA5 OK" if self.status_accessible else "Unavailable",
        )

    async def fetch_raw(self, params: Era5Parameters) -> Any:
        self.captured_params.append(params)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        return {
            "granularity": params.granularity.value,
            "start_date": params.start_date.isoformat(),
            "end_date": params.end_date.isoformat(),
        }

    def normalize(
        self,
        raw_data: Any,
        params: Era5Parameters,
    ) -> HistoricalWeatherSeries:
        now = datetime.now(timezone.utc)
        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=DataSourceType.REANALYSIS,
            retrieved_at=now,
            source_record_id=(
                f"open-meteo:{params.dataset.value}:{params.granularity.value}:10.7867,79.1378"
            ),
            spatial_resolution_m=25000.0,
            confidence_score=None,
        )
        point_ts = datetime(
            params.start_date.year,
            params.start_date.month,
            params.start_date.day,
            0,
            0,
            tzinfo=timezone.utc,
        )
        if params.granularity == Era5Granularity.HOURLY:
            point = HistoricalWeatherPoint(
                timestamp=point_ts,
                location=params.location,
                temperature_c=27.2,
                relative_humidity_pct=78.0,
                rainfall_mm=1.4,
                wind_speed_kmh=11.5,
                source=metadata,
            )
        else:
            point = HistoricalWeatherPoint(
                timestamp=point_ts,
                location=params.location,
                temp_min_c=22.4,
                temp_max_c=32.8,
                rainfall_mm=5.6,
                precipitation_hours=3.0,
                wind_speed_kmh=17.2,
                source=metadata,
            )

        return HistoricalWeatherSeries(
            series_id=f"open-meteo-{params.dataset.value}-{params.granularity.value}-stub",
            dataset=params.dataset.value.upper(),
            granularity=params.granularity.value,
            start_date=params.start_date,
            end_date=params.end_date,
            location=params.location,
            points=[point],
            source=metadata,
        )


class StubForecastProvider(
    BaseIngestionProvider[WeatherForecastSeries, OpenMeteoForecastParameters]
):
    """Minimal forecast stub verifying WeatherService forecast remains untouched."""

    @property
    def provider_name(self) -> str:
        return "Open-Meteo"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.FORECAST

    async def verify_access(self) -> ProviderStatus:
        return ProviderStatus(
            provider_name=self.provider_name,
            is_accessible=True,
            checked_at=datetime.now(timezone.utc),
        )

    async def fetch_raw(self, params: OpenMeteoForecastParameters) -> Any:
        return {}

    def normalize(
        self,
        raw_data: Any,
        params: OpenMeteoForecastParameters,
    ) -> WeatherForecastSeries:
        now = datetime.now(timezone.utc)
        target = datetime(now.year + 1, 1, 1, 0, 0, tzinfo=timezone.utc)
        meta = DataSourceMetadata(
            source_name="Open-Meteo",
            source_type=DataSourceType.FORECAST,
            retrieved_at=now,
        )
        return WeatherForecastSeries(
            series_id="forecast-stub",
            generated_at=now,
            location=params.location,
            points=[
                WeatherForecastPoint(
                    forecast_generated_at=now,
                    forecast_target_time=target,
                    lead_time_hours=24,
                    location=params.location,
                    temp_min_c=23.0,
                    temp_max_c=31.0,
                    expected_rainfall_mm=0.0,
                    source=meta,
                )
            ],
            source=meta,
        )


def test_service_defaults_to_era5_historical_provider():
    service = WeatherService()
    assert isinstance(service.historical_provider, Era5HistoricalWeatherProvider)


def test_historical_service_hourly_request():
    era5_stub = StubEra5Provider()
    service = WeatherService(historical_provider=era5_stub)

    series = asyncio.run(
        service.get_historical_weather(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 7, 1),
            end_date=date(2024, 7, 2),
            granularity=Era5Granularity.HOURLY,
        )
    )

    assert isinstance(series, HistoricalWeatherSeries)
    assert series.granularity == "hourly"
    assert series.dataset == "ERA5"
    assert series.start_date == date(2024, 7, 1)
    assert series.end_date == date(2024, 7, 2)
    assert series.points[0].temperature_c == 27.2
    assert series.points[0].relative_humidity_pct == 78.0


def test_historical_service_daily_and_parameter_construction():
    era5_stub = StubEra5Provider()
    service = WeatherService(historical_provider=era5_stub)

    series = asyncio.run(
        service.get_historical_weather(
            latitude=11.0168,
            longitude=76.9558,
            start_date=date(2023, 10, 1),
            end_date=date(2023, 10, 15),
            granularity=Era5Granularity.DAILY,
            dataset=Era5Dataset.ERA5,
            state_id="ST-TN",
            state_name="Tamil Nadu",
            district_id="DT-CBE",
            district_name="Coimbatore",
            block_id="BK-POL",
            lgd_code=5812,
        )
    )

    assert len(era5_stub.captured_params) == 1
    sent = era5_stub.captured_params[0]
    assert isinstance(sent, Era5Parameters)
    assert sent.start_date == date(2023, 10, 1)
    assert sent.end_date == date(2023, 10, 15)
    assert sent.granularity == Era5Granularity.DAILY
    assert sent.dataset == Era5Dataset.ERA5
    assert sent.location.coordinates.latitude == 11.0168
    assert sent.location.coordinates.longitude == 76.9558
    assert sent.location.state_id == "ST-TN"
    assert sent.location.district_id == "DT-CBE"
    assert sent.location.block_id == "BK-POL"
    assert sent.location.lgd_code == 5812

    assert series.location.district_name == "Coimbatore"
    assert series.points[0].temp_min_c == 22.4
    assert series.points[0].temp_max_c == 32.8
    assert series.points[0].precipitation_hours == 3.0


def test_historical_service_preserves_reanalysis_provenance():
    era5_stub = StubEra5Provider()
    service = WeatherService(historical_provider=era5_stub)

    series = asyncio.run(
        service.get_historical_weather(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 7),
        )
    )

    assert series.source.source_name == "Open-Meteo"
    assert series.source.source_type == DataSourceType.REANALYSIS
    assert series.source.spatial_resolution_m == 25000.0
    assert series.source.confidence_score is None
    assert series.source.retrieved_at.tzinfo == timezone.utc
    assert series.points[0].source.source_type == DataSourceType.REANALYSIS


@pytest.mark.parametrize(
    "error",
    [
        ProviderConnectionError("Archive unreachable", provider_name="Open-Meteo"),
        ProviderRateLimitError(
            "Archive rate limit",
            provider_name="Open-Meteo",
            retry_after_seconds=30.0,
        ),
        ProviderAuthenticationError("Unauthorized", provider_name="Open-Meteo"),
        DataExtractionError("Invalid JSON from archive", provider_name="Open-Meteo"),
        SchemaNormalizationError("Missing precipitation_sum", provider_name="Open-Meteo"),
    ],
)
def test_historical_service_propagates_errors_without_fallback(error):
    era5_stub = StubEra5Provider(error_to_raise=error)
    service = WeatherService(historical_provider=era5_stub)

    with pytest.raises(type(error)) as exc_info:
        asyncio.run(
            service.get_historical_weather(
                latitude=10.7867,
                longitude=79.1378,
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 7),
            )
        )

    assert exc_info.value is error


def test_historical_and_forecast_methods_remain_independent():
    era5_stub = StubEra5Provider()
    forecast_stub = StubForecastProvider()
    service = WeatherService(provider=forecast_stub, historical_provider=era5_stub)

    forecast_result = asyncio.run(
        service.get_forecast(
            latitude=10.7867,
            longitude=79.1378,
            granularity=ForecastGranularity.DAILY,
        )
    )
    historical_series = asyncio.run(
        service.get_historical_weather(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 3),
        )
    )

    assert isinstance(forecast_result.data, WeatherForecastSeries)
    assert forecast_result.data.source.source_type == DataSourceType.FORECAST
    assert isinstance(historical_series, HistoricalWeatherSeries)
    assert historical_series.source.source_type == DataSourceType.REANALYSIS

    hist_status = asyncio.run(service.check_historical_provider_status())
    assert hist_status.is_accessible is True
