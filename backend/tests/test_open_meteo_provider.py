import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
import httpx
import pytest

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
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.schemas.common import DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import WeatherForecastSeries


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
        OPEN_METEO_FORECAST_URL="https://api.open-meteo.com/v1/forecast",
        OPEN_METEO_CONNECT_TIMEOUT_SECONDS=2.0,
        OPEN_METEO_READ_TIMEOUT_SECONDS=5.0,
        OPEN_METEO_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def make_hourly_payload(
    timestamps: List[str],
    utc_offset_seconds: int = 0,
    temps: Optional[List[Any]] = None,
    precips: Optional[List[Any]] = None,
    precip_probs: Optional[List[Any]] = None,
    humidities: Optional[List[Any]] = None,
    winds: Optional[List[Any]] = None,
    include_optional: bool = True,
) -> Dict[str, Any]:
    n = len(timestamps)
    hourly: Dict[str, Any] = {
        "time": timestamps,
        "temperature_2m": temps if temps is not None else [28.0 + i for i in range(n)],
        "precipitation": precips if precips is not None else [0.5 * i for i in range(n)],
    }
    hourly_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m": "°C",
        "precipitation": "mm",
    }
    if include_optional:
        hourly["precipitation_probability"] = (
            precip_probs if precip_probs is not None else [20 + 10 * i for i in range(n)]
        )
        hourly["relative_humidity_2m"] = (
            humidities if humidities is not None else [75 - i for i in range(n)]
        )
        hourly["wind_speed_10m"] = (
            winds if winds is not None else [10.0 + i for i in range(n)]
        )
        hourly_units["precipitation_probability"] = "%"
        hourly_units["relative_humidity_2m"] = "%"
        hourly_units["wind_speed_10m"] = "km/h"

    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "generationtime_ms": 0.42,
        "utc_offset_seconds": utc_offset_seconds,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "hourly_units": hourly_units,
        "hourly": hourly,
    }


def make_daily_payload(
    dates: List[str],
    utc_offset_seconds: int = 0,
    temp_mins: Optional[List[Any]] = None,
    temp_maxs: Optional[List[Any]] = None,
    precips: Optional[List[Any]] = None,
    precip_probs: Optional[List[Any]] = None,
    humidities: Optional[List[Any]] = None,
    winds: Optional[List[Any]] = None,
    include_optional: bool = True,
) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_min": temp_mins if temp_mins is not None else [23.0 + i for i in range(n)],
        "temperature_2m_max": temp_maxs if temp_maxs is not None else [32.0 + i for i in range(n)],
        "precipitation_sum": precips if precips is not None else [2.5 * i for i in range(n)],
    }
    daily_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m_min": "°C",
        "temperature_2m_max": "°C",
        "precipitation_sum": "mm",
    }
    if include_optional:
        daily["precipitation_probability_max"] = (
            precip_probs if precip_probs is not None else [30 + 10 * i for i in range(n)]
        )
        daily["relative_humidity_2m_mean"] = (
            humidities if humidities is not None else [70 + i for i in range(n)]
        )
        daily["wind_speed_10m_max"] = (
            winds if winds is not None else [14.0 + i for i in range(n)]
        )
        daily_units["precipitation_probability_max"] = "%"
        daily_units["relative_humidity_2m_mean"] = "%"
        daily_units["wind_speed_10m_max"] = "km/h"

    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "generationtime_ms": 0.55,
        "utc_offset_seconds": utc_offset_seconds,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "daily_units": daily_units,
        "daily": daily,
    }


class TrackingMockTransport(httpx.AsyncBaseTransport):
    """Async transport wrapper tracking request invocations and lifecycle closure."""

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


# 1. Successful API & Normalization Tests
def test_hourly_forecast_retrieval_and_normalization(sample_location, test_settings):
    now = datetime.now(timezone.utc)
    t1 = (now + timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    t2 = (now + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
    payload = make_hourly_payload(
        timestamps=[t1.strftime("%Y-%m-%dT%H:%M"), t2.strftime("%Y-%m-%dT%H:%M")],
        temps=[29.4, 30.1],
        precips=[0.0, 2.8],
        precip_probs=[15, 75],
        humidities=[78, 72],
        winds=[11.5, 14.0],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/forecast"
        assert request.headers["User-Agent"] == test_settings.OPEN_METEO_USER_AGENT
        q = request.url.params
        assert float(q["latitude"]) == pytest.approx(10.7867)
        assert float(q["longitude"]) == pytest.approx(79.1378)
        assert q["temperature_unit"] == "celsius"
        assert q["wind_speed_unit"] == "kmh"
        assert q["precipitation_unit"] == "mm"
        assert q["timezone"] == "UTC"
        assert "temperature_2m" in q["hourly"]
        assert "daily" not in q
        assert q["forecast_days"] == "3"
        return httpx.Response(200, json=payload)

    transport = TrackingMockTransport(handler)
    provider = OpenMeteoForecastProvider(transport=transport, app_settings=test_settings)
    params = OpenMeteoForecastParameters(
        location=sample_location,
        granularity=ForecastGranularity.HOURLY,
        forecast_days=3,
    )

    result = asyncio.run(provider.ingest(params))

    assert isinstance(result, IngestionResult)
    series = result.data
    assert isinstance(series, WeatherForecastSeries)
    assert len(series.points) == 2
    assert series.source.source_name == "Open-Meteo"
    assert series.source.source_type == DataSourceType.FORECAST
    assert series.source.spatial_resolution_m is None
    assert series.source.confidence_score is None
    assert series.generated_at.tzinfo == timezone.utc

    first, second = series.points
    assert first.forecast_target_time == t1
    assert first.forecast_target_time.tzinfo == timezone.utc
    assert first.temp_min_c == 29.4
    assert first.temp_max_c == 29.4  # Single hourly temp mapped without artificial spread
    assert first.expected_rainfall_mm == 0.0
    assert first.rainfall_probability_pct == 15.0
    assert first.relative_humidity_pct == 78.0
    assert first.wind_speed_kmh == 11.5
    assert first.source.source_type == DataSourceType.FORECAST

    assert second.forecast_target_time == t2
    assert second.temp_min_c == 30.1
    assert second.temp_max_c == 30.1
    assert second.expected_rainfall_mm == 2.8
    assert transport.closed is True


def test_daily_forecast_retrieval_and_normalization(sample_location, test_settings):
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date()
    d2 = (now + timedelta(days=2)).date()
    payload = make_daily_payload(
        dates=[d1.isoformat(), d2.isoformat()],
        temp_mins=[22.5, 23.1],
        temp_maxs=[33.2, 34.0],
        precips=[1.2, 8.4],
        precip_probs=[25, 80],
        humidities=[68, 74],
        winds=[16.0, 21.5],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        assert q["temperature_unit"] == "celsius"
        assert q["wind_speed_unit"] == "kmh"
        assert q["precipitation_unit"] == "mm"
        assert q["timezone"] == "UTC"
        assert "temperature_2m_min" in q["daily"]
        assert "temperature_2m_max" in q["daily"]
        assert "precipitation_sum" in q["daily"]
        assert "hourly" not in q
        assert q["start_date"] == d1.isoformat()
        assert q["end_date"] == d2.isoformat()
        return httpx.Response(200, json=payload)

    transport = TrackingMockTransport(handler)
    provider = OpenMeteoForecastProvider(transport=transport, app_settings=test_settings)
    params = OpenMeteoForecastParameters(
        location=sample_location,
        granularity=ForecastGranularity.DAILY,
        start_time=datetime(d1.year, d1.month, d1.day, 0, 0, tzinfo=timezone.utc),
        end_time=datetime(d2.year, d2.month, d2.day, 23, 59, tzinfo=timezone.utc),
    )

    result = asyncio.run(provider.ingest(params))
    series = result.data

    assert len(series.points) == 2
    assert series.points[0].forecast_target_time == datetime(
        d1.year, d1.month, d1.day, 0, 0, tzinfo=timezone.utc
    )
    assert series.points[0].temp_min_c == 22.5
    assert series.points[0].temp_max_c == 33.2
    assert series.points[0].expected_rainfall_mm == 1.2
    assert series.points[0].rainfall_probability_pct == 25.0
    assert series.points[0].relative_humidity_pct == 68.0
    assert series.points[0].wind_speed_kmh == 16.0
    assert series.points[0].lead_time_hours >= 0
    assert series.points[1].temp_min_c == 23.1
    assert series.points[1].temp_max_c == 34.0


# 2. Missing & Invalid Data Tests
def test_missing_coordinates_rejected_before_network(location_without_coords, test_settings):
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Network should not be contacted when coordinates are missing")

    transport = TrackingMockTransport(fail_if_called)
    provider = OpenMeteoForecastProvider(transport=transport, app_settings=test_settings)
    params = OpenMeteoForecastParameters(location=location_without_coords)

    with pytest.raises(DataExtractionError) as exc:
        asyncio.run(provider.fetch_raw(params))

    assert "GeoCoordinate" in str(exc.value)
    assert len(transport.requests) == 0


def test_missing_required_response_fields_raises(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    params = OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY)

    # Missing 'daily' block entirely
    with pytest.raises(SchemaNormalizationError):
        provider.normalize({"utc_offset_seconds": 0, "daily_units": {}}, params)

    # Missing required precipitation_sum field
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date().isoformat()
    payload = make_daily_payload(dates=[d1])
    del payload["daily"]["precipitation_sum"]
    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(payload, params)
    assert "precipitation_sum" in str(exc.value)


def test_missing_optional_values_preserved_as_none(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)
    future_hr = (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")

    # Hourly with explicit None entries
    hourly_payload = make_hourly_payload(
        timestamps=[future_hr],
        temps=[27.0],
        precips=[0.0],
        precip_probs=[None],
        humidities=[None],
        winds=[None],
    )
    hourly_series = provider.normalize(
        hourly_payload,
        OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.HOURLY),
    )
    pt_h = hourly_series.points[0]
    assert pt_h.rainfall_probability_pct is None
    assert pt_h.relative_humidity_pct is None
    assert pt_h.wind_speed_kmh is None

    # Daily with optional arrays omitted altogether
    future_day = (now + timedelta(days=1)).date().isoformat()
    daily_payload = make_daily_payload(dates=[future_day], include_optional=False)
    daily_series = provider.normalize(
        daily_payload,
        OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY),
    )
    pt_d = daily_series.points[0]
    assert pt_d.rainfall_probability_pct is None
    assert pt_d.relative_humidity_pct is None
    assert pt_d.wind_speed_kmh is None


@pytest.mark.parametrize(
    "granularity,override_key",
    [
        (ForecastGranularity.HOURLY, "temperature_2m"),
        (ForecastGranularity.HOURLY, "precipitation"),
        (ForecastGranularity.DAILY, "temperature_2m_min"),
        (ForecastGranularity.DAILY, "temperature_2m_max"),
        (ForecastGranularity.DAILY, "precipitation_sum"),
    ],
)
def test_null_required_values_rejected_not_zeroed(
    sample_location, test_settings, granularity, override_key
):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)
    params = OpenMeteoForecastParameters(location=sample_location, granularity=granularity)

    if granularity == ForecastGranularity.HOURLY:
        payload = make_hourly_payload(timestamps=[(now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")])
        payload["hourly"][override_key] = [None]
    else:
        payload = make_daily_payload(dates=[(now + timedelta(days=1)).date().isoformat()])
        payload["daily"][override_key] = [None]

    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(payload, params)
    assert override_key in str(exc.value)


def test_mismatched_array_lengths_raises(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date().isoformat()
    d2 = (now + timedelta(days=2)).date().isoformat()

    payload = make_daily_payload(dates=[d1, d2])
    payload["daily"]["precipitation_sum"] = [1.0]  # Length 1 vs 2

    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(
            payload,
            OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY),
        )
    assert "Mismatched array lengths" in str(exc.value)


@pytest.mark.parametrize(
    "unit_key,bad_unit",
    [
        ("temperature_2m_min", "°F"),
        ("precipitation_sum", "inch"),
        ("wind_speed_10m_max", "m/s"),
    ],
)
def test_invalid_units_raises(sample_location, test_settings, unit_key, bad_unit):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date().isoformat()

    payload = make_daily_payload(dates=[d1])
    payload["daily_units"][unit_key] = bad_unit

    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(
            payload,
            OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY),
        )
    assert "Incompatible unit" in str(exc.value)


def test_invalid_timestamps_and_temp_ranges_raise(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)

    # Invalid hourly ISO timestamp
    bad_time_payload = make_hourly_payload(timestamps=["not-a-timestamp"])
    with pytest.raises(SchemaNormalizationError):
        provider.normalize(
            bad_time_payload,
            OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.HOURLY),
        )

    # Invalid temperature range: min > max
    d1 = (now + timedelta(days=1)).date().isoformat()
    bad_temp_payload = make_daily_payload(
        dates=[d1],
        temp_mins=[36.0],
        temp_maxs=[25.0],
    )
    with pytest.raises(SchemaNormalizationError):
        provider.normalize(
            bad_temp_payload,
            OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY),
        )


def test_no_remaining_valid_forecast_points_raises(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)

    expired_hour = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
    payload = make_hourly_payload(timestamps=[expired_hour])

    with pytest.raises(SchemaNormalizationError) as exc:
        provider.normalize(
            payload,
            OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.HOURLY),
        )
    assert "No valid non-expired forecast periods" in str(exc.value)


# 3. Timestamp Filtering & UTC Conversion Tests
def test_expired_hourly_periods_filtered_and_future_retained(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)

    expired = (now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    future1 = (now + timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    future2 = (now + timedelta(hours=4)).replace(minute=0, second=0, microsecond=0)

    payload = make_hourly_payload(
        timestamps=[
            expired.strftime("%Y-%m-%dT%H:%M"),
            future1.strftime("%Y-%m-%dT%H:%M"),
            future2.strftime("%Y-%m-%dT%H:%M"),
        ],
        temps=[25.0, 27.0, 29.0],
        precips=[0.0, 0.2, 1.5],
    )

    series = provider.normalize(
        payload,
        OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.HOURLY),
    )

    assert len(series.points) == 2
    assert series.points[0].forecast_target_time == future1
    assert series.points[1].forecast_target_time == future2
    for pt in series.points:
        assert pt.forecast_target_time >= pt.forecast_generated_at
        assert pt.forecast_generated_at == series.generated_at


def test_current_day_expired_daily_period_filtered_without_shifting(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)

    # Today's calendar date at 00:00:00Z is already underway relative to intraday `now`
    today_date = now.date()
    tomorrow_date = (now + timedelta(days=1)).date()

    # Only check if we are past 00:00:00Z (practically always true in real/non-midnight ticks;
    # include yesterday as well to remain deterministic even at exact 00:00:00.000000 UTC).
    yesterday_date = (now - timedelta(days=1)).date()

    payload = make_daily_payload(
        dates=[yesterday_date.isoformat(), today_date.isoformat(), tomorrow_date.isoformat()],
        temp_mins=[20.0, 21.0, 22.0],
        temp_maxs=[30.0, 31.0, 32.0],
        precips=[0.0, 1.0, 2.0],
    )

    series = provider.normalize(
        payload,
        OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.DAILY),
    )

    # Tomorrow must always remain; yesterday and intraday today are filtered out
    target_dates = [pt.forecast_target_time for pt in series.points]
    expected_yesterday = datetime(
        yesterday_date.year, yesterday_date.month, yesterday_date.day, 0, 0, tzinfo=timezone.utc
    )
    expected_today = datetime(
        today_date.year, today_date.month, today_date.day, 0, 0, tzinfo=timezone.utc
    )
    expected_tomorrow = datetime(
        tomorrow_date.year, tomorrow_date.month, tomorrow_date.day, 0, 0, tzinfo=timezone.utc
    )
    assert expected_yesterday not in target_dates
    if now > expected_today:
        assert expected_today not in target_dates
    assert expected_tomorrow in target_dates
    assert all(pt.forecast_target_time >= pt.forecast_generated_at for pt in series.points)
    # Verify exact 00:00:00Z boundary (no artificial shifting to 23:59:59Z)
    tomorrow_pt = [pt for pt in series.points if pt.forecast_target_time == expected_tomorrow][0]
    assert tomorrow_pt.forecast_target_time.hour == 0
    assert tomorrow_pt.forecast_target_time.minute == 0
    assert tomorrow_pt.forecast_target_time.second == 0


def test_utc_offset_conversion_is_accurate(sample_location, test_settings):
    provider = OpenMeteoForecastProvider(app_settings=test_settings)
    now = datetime.now(timezone.utc)

    # Simulate Asia/Kolkata (+05:30 = +19800 seconds) source timestamps
    ist_tz = timezone(timedelta(seconds=19800))
    future_utc = (now + timedelta(hours=6)).replace(minute=30, second=0, microsecond=0)
    future_ist_str = future_utc.astimezone(ist_tz).strftime("%Y-%m-%dT%H:%M")

    payload = make_hourly_payload(
        timestamps=[future_ist_str],
        utc_offset_seconds=19800,
    )

    series = provider.normalize(
        payload,
        OpenMeteoForecastParameters(location=sample_location, granularity=ForecastGranularity.HOURLY),
    )

    pt = series.points[0]
    assert pt.forecast_target_time.tzinfo == timezone.utc
    assert pt.forecast_target_time.utcoffset() == timedelta(0)
    assert pt.forecast_target_time == future_utc


# 4. HTTP & Exception Mapping Tests
def test_connection_error_maps_to_provider_connection_error(sample_location, test_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS resolution failed", request=request)

    provider = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = OpenMeteoForecastParameters(location=sample_location)

    with pytest.raises(ProviderConnectionError):
        asyncio.run(provider.fetch_raw(params))


def test_timeout_maps_to_provider_connection_error(sample_location, test_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Read timed out", request=request)

    provider = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = OpenMeteoForecastParameters(location=sample_location)

    with pytest.raises(ProviderConnectionError):
        asyncio.run(provider.fetch_raw(params))


@pytest.mark.parametrize(
    "status_code,expected_exc",
    [
        (400, DataExtractionError),
        (401, ProviderAuthenticationError),
        (403, ProviderAuthenticationError),
        (500, DataExtractionError),
        (503, DataExtractionError),
    ],
)
def test_http_error_status_mapping(
    sample_location, test_settings, status_code, expected_exc
):
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code == 400:
            return httpx.Response(
                400,
                json={"error": True, "reason": "Invalid parameter value"},
            )
        return httpx.Response(status_code, text="Upstream failure")

    provider = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = OpenMeteoForecastParameters(location=sample_location)

    with pytest.raises(expected_exc) as exc:
        asyncio.run(provider.fetch_raw(params))

    if status_code == 400:
        assert "Invalid parameter value" in str(exc.value)


def test_http_429_preserves_retry_after(sample_location, test_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "45"})

    provider = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )
    params = OpenMeteoForecastParameters(location=sample_location)

    with pytest.raises(ProviderRateLimitError) as exc:
        asyncio.run(provider.fetch_raw(params))

    assert exc.value.retry_after_seconds == 45.0


def test_invalid_json_and_api_error_flag(sample_location, test_settings):
    # Invalid JSON body
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not json</html>")

    provider_bad_json = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(bad_json_handler),
        app_settings=test_settings,
    )
    params = OpenMeteoForecastParameters(location=sample_location)

    with pytest.raises(DataExtractionError) as exc_json:
        asyncio.run(provider_bad_json.fetch_raw(params))
    assert "invalid JSON" in str(exc_json.value)

    # HTTP 200 with Open-Meteo error payload
    def api_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": True, "reason": "Coordinate out of bounds"})

    provider_api_err = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(api_error_handler),
        app_settings=test_settings,
    )
    with pytest.raises(DataExtractionError) as exc_api:
        asyncio.run(provider_api_err.fetch_raw(params))
    assert "Coordinate out of bounds" in str(exc_api.value)


# 5. Access Verification Tests
def test_verify_access_success(test_settings):
    probe_payload = make_hourly_payload(timestamps=["2026-12-06T12:00"])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["forecast_days"] == "1"
        return httpx.Response(200, json=probe_payload)

    provider = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(handler),
        app_settings=test_settings,
    )

    status = asyncio.run(provider.verify_access())
    assert isinstance(status, ProviderStatus)
    assert status.provider_name == "Open-Meteo"
    assert status.is_accessible is True
    assert status.response_time_ms is not None and status.response_time_ms >= 0.0
    assert status.checked_at.tzinfo == timezone.utc


def test_verify_access_failed_connection_and_http_error(test_settings):
    def conn_fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    provider_conn = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(conn_fail_handler),
        app_settings=test_settings,
    )
    status_conn = asyncio.run(provider_conn.verify_access())
    assert status_conn.is_accessible is False
    assert "Open-Meteo" in status_conn.status_message

    def http_fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    provider_http = OpenMeteoForecastProvider(
        transport=TrackingMockTransport(http_fail_handler),
        app_settings=test_settings,
    )
    status_http = asyncio.run(provider_http.verify_access())
    assert status_http.is_accessible is False
    assert "503" in status_http.status_message


# 6. Provider Lifecycle Tests
def test_injected_client_is_reused_and_not_closed_by_provider(sample_location, test_settings):
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date().isoformat()
    payload = make_daily_payload(dates=[d1])

    transport = TrackingMockTransport(lambda req: httpx.Response(200, json=payload))

    async def run_with_injected_client() -> tuple[IngestionResult[WeatherForecastSeries], bool]:
        async with httpx.AsyncClient(transport=transport) as client:
            provider = OpenMeteoForecastProvider(client=client, app_settings=test_settings)
            res = await provider.ingest(OpenMeteoForecastParameters(location=sample_location))
            return res, client.is_closed

    result, closed_after_ingest = asyncio.run(run_with_injected_client())
    assert closed_after_ingest is False  # Provider did not close caller-owned client
    assert transport.closed is True  # Caller's async with closed it afterwards
    assert len(result.data.points) == 1
    assert len(transport.requests) == 1


def test_managed_client_cleans_up_transport(sample_location, test_settings):
    now = datetime.now(timezone.utc)
    d1 = (now + timedelta(days=1)).date().isoformat()
    payload = make_daily_payload(dates=[d1])

    transport = TrackingMockTransport(lambda req: httpx.Response(200, json=payload))
    provider = OpenMeteoForecastProvider(transport=transport, app_settings=test_settings)

    result = asyncio.run(provider.ingest(OpenMeteoForecastParameters(location=sample_location)))
    assert len(result.data.points) == 1
    assert transport.closed is True  # Managed AsyncClient exited and closed transport
