import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.ingestion.base import IngestionResult, ProviderStatus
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
)
from app.schemas.common import DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import HistoricalWeatherSeries


@pytest.fixture
def sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        state_name="Tamil Nadu",
        district_id="DT-TNJ",
        district_name="Thanjavur",
        block_id="BK-BUD",
        block_name="Budalur",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


@pytest.fixture
def location_without_coords() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        state_name="Tamil Nadu",
        district_id="DT-TNJ",
        district_name="Thanjavur",
    )


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        OPEN_METEO_ARCHIVE_URL="https://archive-api.open-meteo.com/v1/archive",
        OPEN_METEO_CONNECT_TIMEOUT_SECONDS=2.0,
        OPEN_METEO_READ_TIMEOUT_SECONDS=5.0,
        OPEN_METEO_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def make_era5_hourly_payload(
    timestamps: List[str],
    utc_offset_seconds: int = 0,
    temps: Optional[List[Any]] = None,
    humidities: Optional[List[Any]] = None,
    precips: Optional[List[Any]] = None,
    winds: Optional[List[Any]] = None,
    include_optional: bool = True,
) -> Dict[str, Any]:
    n = len(timestamps)
    hourly: Dict[str, Any] = {
        "time": timestamps,
        "temperature_2m": temps if temps is not None else [26.5 + i for i in range(n)],
        "precipitation": precips if precips is not None else [0.2 * i for i in range(n)],
    }
    hourly_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m": "°C",
        "precipitation": "mm",
    }
    if include_optional:
        hourly["relative_humidity_2m"] = (
            humidities if humidities is not None else [74 + i for i in range(n)]
        )
        hourly["wind_speed_10m"] = (
            winds if winds is not None else [11.0 + i for i in range(n)]
        )
        hourly_units["relative_humidity_2m"] = "%"
        hourly_units["wind_speed_10m"] = "km/h"

    return {
        "latitude": 10.75,
        "longitude": 79.25,
        "generationtime_ms": 1.15,
        "utc_offset_seconds": utc_offset_seconds,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "hourly_units": hourly_units,
        "hourly": hourly,
    }


def make_era5_daily_payload(
    dates: List[str],
    utc_offset_seconds: int = 0,
    temp_maxs: Optional[List[Any]] = None,
    temp_mins: Optional[List[Any]] = None,
    precips: Optional[List[Any]] = None,
    precip_hours: Optional[List[Any]] = None,
    winds: Optional[List[Any]] = None,
    include_optional: bool = True,
) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_max": temp_maxs if temp_maxs is not None else [32.0 + i for i in range(n)],
        "temperature_2m_min": temp_mins if temp_mins is not None else [22.0 + i for i in range(n)],
        "precipitation_sum": precips if precips is not None else [3.0 + i for i in range(n)],
    }
    daily_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m_max": "°C",
        "temperature_2m_min": "°C",
        "precipitation_sum": "mm",
    }
    if include_optional:
        daily["precipitation_hours"] = (
            precip_hours if precip_hours is not None else [2.0 + i for i in range(n)]
        )
        daily["wind_speed_10m_max"] = (
            winds if winds is not None else [15.0 + i for i in range(n)]
        )
        daily_units["precipitation_hours"] = "hours"
        daily_units["wind_speed_10m_max"] = "km/h"

    return {
        "latitude": 10.75,
        "longitude": 79.25,
        "generationtime_ms": 0.92,
        "utc_offset_seconds": utc_offset_seconds,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "daily_units": daily_units,
        "daily": daily,
    }


class TrackingMockTransport(httpx.AsyncBaseTransport):
    """Async transport wrapper recording requests and cleanup."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self._inner = httpx.MockTransport(handler)
        self.requests: List[httpx.Request] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        self.closed = True
        await self._inner.aclose()


# 1. Parameter Validation Tests
def test_valid_hourly_and_daily_era5_parameters(sample_location):
    hourly = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 6, 1),
        end_date=date(2024, 6, 7),
        granularity=Era5Granularity.HOURLY,
        dataset=Era5Dataset.ERA5,
    )
    assert hourly.granularity == Era5Granularity.HOURLY
    assert hourly.dataset == Era5Dataset.ERA5

    daily = Era5Parameters(
        location=sample_location,
        start_date="2024-01-01",
        end_date="2024-01-31",
        granularity=Era5Granularity.DAILY,
    )
    assert daily.start_date == date(2024, 1, 1)
    assert daily.end_date == date(2024, 1, 31)
    assert daily.granularity == Era5Granularity.DAILY


def test_missing_coordinates_rejected_in_parameters(location_without_coords):
    with pytest.raises(ValidationError) as exc:
        Era5Parameters(
            location=location_without_coords,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 5),
        )
    assert "GeoCoordinate" in str(exc.value)


def test_invalid_coordinates_rejected():
    with pytest.raises(ValidationError):
        LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=95.0, longitude=79.1),
        )
    with pytest.raises(ValidationError):
        LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7, longitude=-185.0),
        )


@pytest.mark.parametrize(
    "bad_start,bad_end",
    [
        ("2024-13-45", "2024-12-31"),
        ("01-06-2024", "05-06-2024"),
        ("not-a-date", "2024-06-05"),
        (datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc), "2024-01-05"),
        (1704067200, "2024-01-05"),
    ],
)
def test_invalid_date_format_or_type_rejected(sample_location, bad_start, bad_end):
    with pytest.raises(ValidationError):
        Era5Parameters(
            location=sample_location,
            start_date=bad_start,
            end_date=bad_end,
        )


def test_start_date_after_end_date_and_pre_1940_rejected(sample_location):
    with pytest.raises(ValidationError) as exc_order:
        Era5Parameters(
            location=sample_location,
            start_date=date(2024, 5, 10),
            end_date=date(2024, 5, 1),
        )
    assert "cannot precede start_date" in str(exc_order.value)

    with pytest.raises(ValidationError) as exc_min:
        Era5Parameters(
            location=sample_location,
            start_date=date(1939, 12, 31),
            end_date=date(1940, 1, 5),
        )
    assert "1940-01-01" in str(exc_min.value)


def test_future_end_date_and_invalid_granularity_rejected(sample_location):
    future_date = datetime.now(timezone.utc).date() + timedelta(days=2)
    with pytest.raises(ValidationError) as exc_future:
        Era5Parameters(
            location=sample_location,
            start_date=date(2024, 1, 1),
            end_date=future_date,
        )
    assert "future" in str(exc_future.value).lower()

    with pytest.raises(ValidationError):
        Era5Parameters(
            location=sample_location,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 5),
            granularity="monthly",
        )


# 2. Successful Retrieval & Normalization Tests
def test_successful_hourly_era5_retrieval(sample_location, test_settings):
    payload = make_era5_hourly_payload(
        timestamps=["2024-07-01T00:00", "2024-07-01T01:00"],
        temps=[27.4, 26.8],
        humidities=[78.0, 81.0],
        precips=[0.0, 1.4],
        winds=[12.3, 14.1],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("https://archive-api.open-meteo.com/v1/archive")
        assert request.headers["User-Agent"] == test_settings.OPEN_METEO_USER_AGENT
        q = request.url.params
        assert float(q["latitude"]) == pytest.approx(10.7867)
        assert float(q["longitude"]) == pytest.approx(79.1378)
        assert q["start_date"] == "2024-07-01"
        assert q["end_date"] == "2024-07-01"
        assert q["models"] == "era5"
        assert q["temperature_unit"] == "celsius"
        assert q["wind_speed_unit"] == "kmh"
        assert q["precipitation_unit"] == "mm"
        assert q["timezone"] == "UTC"
        assert q["hourly"] == "temperature_2m,relative_humidity_2m,precipitation,wind_speed_10m"
        assert "daily" not in q
        return httpx.Response(200, json=payload)

    transport = TrackingMockTransport(handler)
    provider = Era5HistoricalWeatherProvider(transport=transport, app_settings=test_settings)
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 7, 1),
        end_date=date(2024, 7, 1),
        granularity=Era5Granularity.HOURLY,
    )

    result = asyncio.run(provider.ingest(params))
    assert isinstance(result, IngestionResult)
    series = result.data
    assert isinstance(series, HistoricalWeatherSeries)
    assert series.dataset == "ERA5"
    assert series.granularity == "hourly"
    assert series.location == sample_location
    assert series.source.source_name == "Open-Meteo"
    assert series.source.source_type == DataSourceType.REANALYSIS
    assert series.source.spatial_resolution_m == 25000.0
    assert series.source.confidence_score is None
    assert series.source.retrieved_at.tzinfo == timezone.utc

    assert len(series.points) == 2
    p0, p1 = series.points
    assert p0.timestamp == datetime(2024, 7, 1, 0, 0, tzinfo=timezone.utc)
    assert p0.temperature_c == 27.4
    assert p0.relative_humidity_pct == 78.0
    assert p0.rainfall_mm == 0.0
    assert p0.wind_speed_kmh == 12.3
    assert p0.source.source_type == DataSourceType.REANALYSIS

    assert p1.timestamp == datetime(2024, 7, 1, 1, 0, tzinfo=timezone.utc)
    assert p1.temperature_c == 26.8
    assert p1.rainfall_mm == 1.4
    assert transport.closed is True


def test_successful_daily_era5_retrieval_and_utc_offset(sample_location, test_settings):
    # Simulate non-zero offset (+19800s = +05:30) converted accurately to UTC
    payload = make_era5_daily_payload(
        dates=["2024-06-15", "2024-06-16"],
        utc_offset_seconds=19800,
        temp_maxs=[35.2, 34.0],
        temp_mins=[25.1, 24.6],
        precips=[0.0, 12.6],
        precip_hours=[0.0, 4.0],
        winds=[19.5, 22.1],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        assert q["models"] == "era5"
        assert q["timezone"] == "UTC"
        assert (
            q["daily"]
            == "temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_hours,wind_speed_10m_max"
        )
        assert "hourly" not in q
        return httpx.Response(200, json=payload)

    provider = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 6, 15),
        end_date=date(2024, 6, 16),
        granularity=Era5Granularity.DAILY,
    )

    result = asyncio.run(provider.ingest(params))
    series = result.data

    assert series.dataset == "ERA5"
    assert series.granularity == "daily"
    assert series.start_date == date(2024, 6, 15)
    assert series.end_date == date(2024, 6, 16)
    assert series.source.source_type == DataSourceType.REANALYSIS
    assert series.source.spatial_resolution_m == 25000.0
    assert len(series.points) == 2

    # 2024-06-15 00:00 +05:30 == 2024-06-14 18:30 UTC
    pt0 = series.points[0]
    assert pt0.timestamp == datetime(2024, 6, 14, 18, 30, tzinfo=timezone.utc)
    assert pt0.timestamp.tzinfo == timezone.utc
    assert pt0.temp_max_c == 35.2
    assert pt0.temp_min_c == 25.1
    assert pt0.rainfall_mm == 0.0
    assert pt0.precipitation_hours == 0.0
    assert pt0.wind_speed_kmh == 19.5

    pt1 = series.points[1]
    assert pt1.rainfall_mm == 12.6
    assert pt1.precipitation_hours == 4.0
    assert pt1.wind_speed_kmh == 22.1


# 3. Normalization Failure Tests
def test_missing_required_fields_raises(sample_location, test_settings):
    provider = Era5HistoricalWeatherProvider(app_settings=test_settings)
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 2),
        granularity=Era5Granularity.DAILY,
    )

    with pytest.raises(SchemaNormalizationError):
        provider.normalize({"utc_offset_seconds": 0, "daily_units": {}}, params)

    payload = make_era5_daily_payload(dates=["2024-01-01"])
    del payload["daily"]["precipitation_sum"]
    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(payload, params)
    assert "precipitation_sum" in str(exc.value)


@pytest.mark.parametrize(
    "granularity,missing_key",
    [
        (Era5Granularity.HOURLY, "temperature_2m"),
        (Era5Granularity.HOURLY, "precipitation"),
        (Era5Granularity.DAILY, "temperature_2m_max"),
        (Era5Granularity.DAILY, "temperature_2m_min"),
        (Era5Granularity.DAILY, "precipitation_sum"),
    ],
)
def test_null_required_values_rejected_not_zeroed(
    sample_location, test_settings, granularity, missing_key
):
    provider = Era5HistoricalWeatherProvider(app_settings=test_settings)
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 2, 1),
        end_date=date(2024, 2, 1),
        granularity=granularity,
    )

    if granularity == Era5Granularity.HOURLY:
        payload = make_era5_hourly_payload(timestamps=["2024-02-01T00:00"])
        payload["hourly"][missing_key] = [None]
    else:
        payload = make_era5_daily_payload(dates=["2024-02-01"])
        payload["daily"][missing_key] = [None]

    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(payload, params)
    assert missing_key in str(exc.value)


def test_optional_null_values_preserved_as_none(sample_location, test_settings):
    provider = Era5HistoricalWeatherProvider(app_settings=test_settings)

    hourly_params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 3, 1),
        end_date=date(2024, 3, 1),
        granularity=Era5Granularity.HOURLY,
    )
    hourly_payload = make_era5_hourly_payload(
        timestamps=["2024-03-01T06:00"],
        humidities=[None],
        winds=[None],
    )
    hourly_series = provider.normalize(hourly_payload, hourly_params)
    assert hourly_series.points[0].relative_humidity_pct is None
    assert hourly_series.points[0].wind_speed_kmh is None

    daily_params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 3, 1),
        end_date=date(2024, 3, 1),
        granularity=Era5Granularity.DAILY,
    )
    daily_payload = make_era5_daily_payload(
        dates=["2024-03-01"],
        precip_hours=[None],
        winds=[None],
    )
    daily_series = provider.normalize(daily_payload, daily_params)
    assert daily_series.points[0].precipitation_hours is None
    assert daily_series.points[0].wind_speed_kmh is None


def test_invalid_array_lengths_and_empty_result_raise(sample_location, test_settings):
    provider = Era5HistoricalWeatherProvider(app_settings=test_settings)
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 4, 1),
        end_date=date(2024, 4, 2),
        granularity=Era5Granularity.DAILY,
    )

    mismatched = make_era5_daily_payload(dates=["2024-04-01", "2024-04-02"])
    mismatched["daily"]["precipitation_sum"] = [1.0]
    with pytest.raises(SchemaNormalizationError) as exc_len:
        provider.normalize(mismatched, params)
    assert "Mismatched array lengths" in str(exc_len.value)

    empty = make_era5_daily_payload(dates=[])
    with pytest.raises(SchemaNormalizationError) as exc_empty:
        provider.normalize(empty, params)
    assert "no historical entries" in str(exc_empty.value)


def test_invalid_timestamps_units_and_api_error_payload_raise(sample_location, test_settings):
    provider = Era5HistoricalWeatherProvider(app_settings=test_settings)
    params_daily = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 5, 1),
        end_date=date(2024, 5, 1),
        granularity=Era5Granularity.DAILY,
    )
    params_hourly = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 5, 1),
        end_date=date(2024, 5, 1),
        granularity=Era5Granularity.HOURLY,
    )

    bad_time = make_era5_hourly_payload(timestamps=["not-iso-time"])
    with pytest.raises(SchemaNormalizationError):
        provider.normalize(bad_time, params_hourly)

    bad_date = make_era5_daily_payload(dates=["05/01/2024"])
    with pytest.raises(SchemaNormalizationError):
        provider.normalize(bad_date, params_daily)

    bad_unit = make_era5_daily_payload(dates=["2024-05-01"])
    bad_unit["daily_units"]["precipitation_hours"] = "seconds"
    with pytest.raises(SchemaNormalizationError) as exc_unit:
        provider.normalize(bad_unit, params_daily)
    assert "Incompatible unit" in str(exc_unit.value)

    with pytest.raises(SchemaNormalizationError):
        provider.normalize({"error": True, "reason": "Invalid date range"}, params_daily)


# 4. HTTP Failures & Access Verification Tests
def test_connection_error_and_read_timeout(sample_location, test_settings):
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 2),
    )

    provider_conn = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("Network down", request=req))
        ),
        app_settings=test_settings,
    )
    with pytest.raises(ProviderConnectionError):
        asyncio.run(provider_conn.fetch_raw(params))

    provider_timeout = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("Timed out", request=req))
        ),
        app_settings=test_settings,
    )
    with pytest.raises(ProviderConnectionError):
        asyncio.run(provider_timeout.fetch_raw(params))


@pytest.mark.parametrize(
    "status_code,expected_exc",
    [
        (400, DataExtractionError),
        (401, ProviderAuthenticationError),
        (403, ProviderAuthenticationError),
        (500, DataExtractionError),
    ],
)
def test_http_error_status_mapping(
    sample_location, test_settings, status_code, expected_exc
):
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code == 400:
            return httpx.Response(400, json={"error": True, "reason": "Invalid start_date"})
        return httpx.Response(status_code, text="Server error")

    provider = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 2),
    )

    with pytest.raises(expected_exc):
        asyncio.run(provider.fetch_raw(params))


def test_http_429_and_invalid_json(sample_location, test_settings):
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 2),
    )

    provider_429 = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(
            lambda req: httpx.Response(429, headers={"Retry-After": "30"})
        ),
        app_settings=test_settings,
    )
    with pytest.raises(ProviderRateLimitError) as exc_429:
        asyncio.run(provider_429.fetch_raw(params))
    assert exc_429.value.retry_after_seconds == 30.0

    provider_bad_json = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(lambda req: httpx.Response(200, content=b"not-json")),
        app_settings=test_settings,
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(provider_bad_json.fetch_raw(params))


def test_verify_access_success_and_failure(test_settings):
    probe_ok = make_era5_daily_payload(dates=["2020-01-01"])
    provider_ok = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(lambda req: httpx.Response(200, json=probe_ok)),
        app_settings=test_settings,
    )
    status_ok = asyncio.run(provider_ok.verify_access())
    assert isinstance(status_ok, ProviderStatus)
    assert status_ok.is_accessible is True
    assert status_ok.provider_name == "Open-Meteo"

    provider_fail = Era5HistoricalWeatherProvider(
        transport=TrackingMockTransport(lambda req: httpx.Response(503, text="Unavailable")),
        app_settings=test_settings,
    )
    status_fail = asyncio.run(provider_fail.verify_access())
    assert status_fail.is_accessible is False


# 5. Lifecycle Tests
def test_caller_owned_client_remains_open_and_managed_client_closes(
    sample_location, test_settings
):
    payload = make_era5_daily_payload(dates=["2024-08-01"])
    params = Era5Parameters(
        location=sample_location,
        start_date=date(2024, 8, 1),
        end_date=date(2024, 8, 1),
    )

    # Caller-owned client stays open after ingest
    transport_injected = TrackingMockTransport(lambda req: httpx.Response(200, json=payload))

    async def run_injected() -> bool:
        async with httpx.AsyncClient(transport=transport_injected) as client:
            provider = Era5HistoricalWeatherProvider(client=client, app_settings=test_settings)
            await provider.ingest(params)
            return client.is_closed

    assert asyncio.run(run_injected()) is False
    assert transport_injected.closed is True

    # Provider-managed client closes transport cleanly
    transport_managed = TrackingMockTransport(lambda req: httpx.Response(200, json=payload))
    provider_managed = Era5HistoricalWeatherProvider(
        transport=transport_managed, app_settings=test_settings
    )
    asyncio.run(provider_managed.ingest(params))
    assert transport_managed.closed is True
