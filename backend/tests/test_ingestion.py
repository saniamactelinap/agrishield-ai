import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
import pytest
from pydantic import ValidationError

from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import WeatherObservation
from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    IngestionResult,
    ProviderStatus,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)


@pytest.fixture
def sample_location_ref() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        state_name="Tamil Nadu",
        district_id="DT-TNJ",
        district_name="Thanjavur",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


# 1. Exception Hierarchy Tests
def test_ingestion_error_formatting():
    err_simple = IngestionError("Endpoint failure")
    assert str(err_simple) == "Endpoint failure"

    err_named = IngestionError("Connection timed out", provider_name="IMD-API")
    assert str(err_named) == "[IMD-API] Connection timed out"
    assert err_named.provider_name == "IMD-API"


def test_rate_limit_error_attributes():
    err = ProviderRateLimitError(
        message="Daily quota exceeded",
        provider_name="Sentinel-Hub",
        retry_after_seconds=3600.0,
        details={"quota_limit": 1000},
    )
    assert err.retry_after_seconds == 3600.0
    assert err.details["quota_limit"] == 1000
    assert isinstance(err, IngestionError)


def test_schema_normalization_error_attributes():
    raw_dict = {"temp": "not-a-number"}
    err = SchemaNormalizationError(
        message="Failed to parse temperature",
        provider_name="Open-Meteo",
        raw_payload=raw_dict,
        validation_errors=[{"loc": ["temp"], "msg": "value is not a valid float"}],
    )
    assert err.raw_payload == raw_dict
    assert len(err.validation_errors) == 1
    assert isinstance(err, IngestionError)


def test_other_ingestion_exceptions():
    assert issubclass(ProviderConnectionError, IngestionError)
    assert issubclass(ProviderAuthenticationError, IngestionError)
    assert issubclass(ProviderAccessVerificationError, IngestionError)
    assert issubclass(DataExtractionError, IngestionError)


# 2. Parameters & ProviderStatus Tests
def test_ingestion_parameters_both_timezone_aware(sample_location_ref):
    start = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)

    params = IngestionParameters(
        location=sample_location_ref,
        start_time=start,
        end_time=end,
        extra_params={"forecast_days": 2},
    )
    assert params.start_time == start
    assert params.end_time == end
    assert params.extra_params["forecast_days"] == 2


def test_ingestion_parameters_both_timezone_naive(sample_location_ref):
    start = datetime(2026, 11, 1, 10, 0)
    end = datetime(2026, 11, 3, 10, 0)

    params = IngestionParameters(
        location=sample_location_ref,
        start_time=start,
        end_time=end,
    )
    assert params.start_time == start
    assert params.end_time == end
    assert params.start_time.tzinfo is None
    assert params.end_time.tzinfo is None


def test_ingestion_parameters_mixed_timezone_awareness(sample_location_ref):
    aware_dt = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    naive_dt = datetime(2026, 11, 3, 10, 0)

    # Aware start, naive end
    with pytest.raises(ValidationError) as exc1:
        IngestionParameters(
            location=sample_location_ref,
            start_time=aware_dt,
            end_time=naive_dt,
        )
    assert "consistent timezone awareness" in str(exc1.value)

    # Naive start, aware end
    with pytest.raises(ValidationError) as exc2:
        IngestionParameters(
            location=sample_location_ref,
            start_time=naive_dt,
            end_time=aware_dt,
        )
    assert "consistent timezone awareness" in str(exc2.value)


def test_ingestion_parameters_invalid_time_range(sample_location_ref):
    start_aware = datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc)
    end_aware = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)

    # Inverted aware range
    with pytest.raises(ValidationError) as exc_aware:
        IngestionParameters(
            location=sample_location_ref,
            start_time=start_aware,
            end_time=end_aware,
        )
    assert "cannot precede start_time" in str(exc_aware.value)

    # Inverted naive range
    start_naive = datetime(2026, 11, 5, 10, 0)
    end_naive = datetime(2026, 11, 1, 10, 0)
    with pytest.raises(ValidationError) as exc_naive:
        IngestionParameters(
            location=sample_location_ref,
            start_time=start_naive,
            end_time=end_naive,
        )
    assert "cannot precede start_time" in str(exc_naive.value)


def test_provider_status_contract():
    status = ProviderStatus(
        provider_name="IMD-Telemetry",
        is_accessible=True,
        checked_at=datetime.now(timezone.utc),
        response_time_ms=120.5,
        status_message="Ready",
    )
    assert status.is_accessible is True
    assert status.response_time_ms == 120.5


# 3. BaseIngestionProvider Lifecycle Tests with a Concrete Implementation
class MockWeatherProvider(BaseIngestionProvider[WeatherObservation, IngestionParameters]):
    """Concrete provider subclass used to verify the interface lifecycle."""

    def __init__(self, accessible: bool = True, should_fail_network: bool = False):
        self._accessible = accessible
        self._should_fail_network = should_fail_network

    @property
    def provider_name(self) -> str:
        return "TestWeatherService"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.OBSERVED

    @property
    def default_spatial_resolution_m(self) -> float:
        return 500.0

    async def verify_access(self) -> ProviderStatus:
        if not self._accessible:
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=False,
                checked_at=datetime.now(timezone.utc),
                status_message="API key authentication failed",
            )
        return ProviderStatus(
            provider_name=self.provider_name,
            is_accessible=True,
            checked_at=datetime.now(timezone.utc),
            response_time_ms=45.0,
            status_message="Operational",
        )

    async def fetch_raw(self, params: IngestionParameters) -> Dict[str, Any]:
        if self._should_fail_network:
            raise ProviderConnectionError(
                message="Upstream gateway unreachable",
                provider_name=self.provider_name,
            )
        return {
            "station_id": "STN-401",
            "t": 32.5,
            "rh": 65.0,
            "rain": 14.2,
        }

    def normalize(self, raw_data: Dict[str, Any], params: IngestionParameters) -> WeatherObservation:
        if "t" not in raw_data:
            raise SchemaNormalizationError(
                message="Missing temperature key",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        metadata = self.build_metadata(
            source_record_id=raw_data.get("station_id"),
            confidence_score=0.95,
        )

        return WeatherObservation(
            observation_id=f"OBS-{raw_data['station_id']}",
            timestamp=datetime.now(timezone.utc),
            location=params.location,
            temperature_c=float(raw_data["t"]),
            relative_humidity_pct=float(raw_data["rh"]),
            rainfall_mm=float(raw_data["rain"]),
            source=metadata,
        )


def test_provider_successful_ingestion(sample_location_ref):
    provider = MockWeatherProvider(accessible=True)
    params = IngestionParameters(location=sample_location_ref)

    # Ingest with pre-flight check
    result = asyncio.run(provider.ingest(params, verify_first=True))

    assert isinstance(result, IngestionResult)
    assert isinstance(result.data, WeatherObservation)
    assert result.data.temperature_c == 32.5
    assert result.data.rainfall_mm == 14.2
    assert result.metadata.source_name == "TestWeatherService"
    assert result.metadata.source_type == DataSourceType.OBSERVED
    assert result.metadata.spatial_resolution_m == 500.0
    assert result.duration_ms >= 0.0


def test_provider_preflight_verification_failure(sample_location_ref):
    provider = MockWeatherProvider(accessible=False)
    params = IngestionParameters(location=sample_location_ref)

    # Should raise ProviderAccessVerificationError without attempting fetch_raw
    with pytest.raises(ProviderAccessVerificationError) as exc:
        asyncio.run(provider.ingest(params, verify_first=True))

    assert "Pre-flight verification failed" in str(exc.value)
    assert exc.value.provider_name == "TestWeatherService"


def test_provider_network_failure(sample_location_ref):
    provider = MockWeatherProvider(accessible=True, should_fail_network=True)
    params = IngestionParameters(location=sample_location_ref)

    with pytest.raises(ProviderConnectionError) as exc:
        asyncio.run(provider.ingest(params))

    assert "Upstream gateway unreachable" in str(exc.value)


def test_provider_normalization_failure(sample_location_ref):
    class BrokenNormalizationProvider(MockWeatherProvider):
        def normalize(self, raw_data: Any, params: IngestionParameters) -> WeatherObservation:
            raise SchemaNormalizationError(
                message="Invalid payload structure",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

    provider = BrokenNormalizationProvider(accessible=True)
    params = IngestionParameters(location=sample_location_ref)

    with pytest.raises(SchemaNormalizationError) as exc:
        asyncio.run(provider.ingest(params))

    assert exc.value.raw_payload == {"station_id": "STN-401", "t": 32.5, "rh": 65.0, "rain": 14.2}

