from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Generator, List
import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.routes.weather import get_weather_service
from app.core.config import Settings
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    OpenMeteoForecastProvider,
)
from app.main import app
from app.services.weather_service import WeatherService


@pytest.fixture(autouse=True)
def reset_dependency_overrides() -> Generator[None, None, None]:
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _test_settings() -> Settings:
    return Settings(
        OPEN_METEO_FORECAST_URL="https://api.open-meteo.com/v1/forecast",
        OPEN_METEO_ARCHIVE_URL="https://archive-api.open-meteo.com/v1/archive",
        OPEN_METEO_CONNECT_TIMEOUT_SECONDS=2.0,
        OPEN_METEO_READ_TIMEOUT_SECONDS=5.0,
        OPEN_METEO_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def _override_service_with_era5_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    transport = httpx.MockTransport(handler)
    era5_provider = Era5HistoricalWeatherProvider(
        transport=transport,
        app_settings=_test_settings(),
    )
    service = WeatherService(historical_provider=era5_provider)
    app.dependency_overrides[get_weather_service] = lambda: service


def _override_service_with_error(error: Exception) -> None:
    class FailingHistoricalWeatherService(WeatherService):
        async def get_historical_weather(self, **kwargs: Any) -> Any:
            raise error

    app.dependency_overrides[get_weather_service] = lambda: FailingHistoricalWeatherService()


def _make_era5_daily_json(dates: List[str]) -> Dict[str, Any]:
    n = len(dates)
    return {
        "latitude": 10.75,
        "longitude": 79.25,
        "generationtime_ms": 0.85,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_max": "°C",
            "temperature_2m_min": "°C",
            "precipitation_sum": "mm",
            "precipitation_hours": "hours",
            "wind_speed_10m_max": "km/h",
        },
        "daily": {
            "time": dates,
            "temperature_2m_max": [32.4 + i for i in range(n)],
            "temperature_2m_min": [22.1 + i for i in range(n)],
            "precipitation_sum": [1.5 + i for i in range(n)],
            "precipitation_hours": [2.0 + i for i in range(n)],
            "wind_speed_10m_max": [14.0 + i for i in range(n)],
        },
    }


def _make_era5_hourly_json(timestamps: List[str]) -> Dict[str, Any]:
    n = len(timestamps)
    return {
        "latitude": 10.75,
        "longitude": 79.25,
        "generationtime_ms": 0.72,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "relative_humidity_2m": "%",
            "precipitation": "mm",
            "wind_speed_10m": "km/h",
        },
        "hourly": {
            "time": timestamps,
            "temperature_2m": [26.8 + i for i in range(n)],
            "relative_humidity_2m": [78 - i for i in range(n)],
            "precipitation": [0.4 * i for i in range(n)],
            "wind_speed_10m": [11.2 + i for i in range(n)],
        },
    }


# 1. Successful Requests
def test_historical_daily_endpoint_success(client):
    payload = _make_era5_daily_json(["2024-01-01", "2024-01-02"])
    _override_service_with_era5_transport(lambda req: httpx.Response(200, json=payload))

    response = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "granularity": "daily",
            "state_id": "ST-TN",
            "district_id": "DT-TNJ",
            "district_name": "Thanjavur",
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["dataset"] == "ERA5"
    assert body["granularity"] == "daily"
    assert body["start_date"] == "2024-01-01"
    assert body["end_date"] == "2024-01-02"
    assert body["location"]["state_id"] == "ST-TN"
    assert body["location"]["district_id"] == "DT-TNJ"
    assert body["location"]["coordinates"]["latitude"] == pytest.approx(10.7867)
    assert body["location"]["coordinates"]["longitude"] == pytest.approx(79.1378)

    assert body["source"]["source_name"] == "Open-Meteo"
    assert body["source"]["source_type"] == "REANALYSIS"
    assert body["source"]["spatial_resolution_m"] == 25000.0
    assert body["source"]["confidence_score"] is None
    assert body["source"]["retrieved_at"] is not None

    assert len(body["points"]) == 2
    p0 = body["points"][0]
    assert p0["timestamp"] == "2024-01-01T00:00:00Z"
    assert p0["temp_max_c"] == 32.4
    assert p0["temp_min_c"] == 22.1
    assert p0["rainfall_mm"] == 1.5
    assert p0["precipitation_hours"] == 2.0
    assert p0["wind_speed_kmh"] == 14.0
    assert p0["source"]["source_type"] == "REANALYSIS"


def test_historical_hourly_endpoint_success(client):
    payload = _make_era5_hourly_json(["2024-06-01T00:00", "2024-06-01T01:00"])
    _override_service_with_era5_transport(lambda req: httpx.Response(200, json=payload))

    response = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "start_date": "2024-06-01",
            "end_date": "2024-06-01",
            "granularity": "hourly",
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["dataset"] == "ERA5"
    assert body["granularity"] == "hourly"
    assert body["start_date"] == "2024-06-01"
    assert body["end_date"] == "2024-06-01"
    assert body["location"]["state_id"] == "UNSPECIFIED"
    assert body["location"]["district_id"] == "UNSPECIFIED"
    assert body["source"]["source_type"] == "REANALYSIS"

    assert len(body["points"]) == 2
    p0 = body["points"][0]
    assert p0["timestamp"] == "2024-06-01T00:00:00Z"
    assert p0["temperature_c"] == 26.8
    assert p0["relative_humidity_pct"] == 78.0
    assert p0["rainfall_mm"] == 0.0
    assert p0["wind_speed_kmh"] == 11.2


# 2. Request Validation Tests
def test_historical_validation_rejects_invalid_and_future_queries(client):
    future_str = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    invalid_cases = [
        {"longitude": 79.13, "start_date": "2024-01-01", "end_date": "2024-01-05"},  # missing lat
        {"latitude": 10.78, "start_date": "2024-01-01", "end_date": "2024-01-05"},  # missing lon
        {"latitude": -91.0, "longitude": 79.13, "start_date": "2024-01-01", "end_date": "2024-01-05"},
        {"latitude": 91.0, "longitude": 79.13, "start_date": "2024-01-01", "end_date": "2024-01-05"},
        {"latitude": 10.78, "longitude": -181.0, "start_date": "2024-01-01", "end_date": "2024-01-05"},
        {"latitude": 10.78, "longitude": 181.0, "start_date": "2024-01-01", "end_date": "2024-01-05"},
        {"latitude": 10.78, "longitude": 79.13, "end_date": "2024-01-05"},  # missing start_date
        {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-01-01"},  # missing end_date
        {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-13-45", "end_date": "2024-01-05"},
        {"latitude": 10.78, "longitude": 79.13, "start_date": "01-01-2024", "end_date": "2024-01-05"},
        {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-05-10", "end_date": "2024-05-01"},
        {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-01-01", "end_date": future_str},
        {
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
            "granularity": "monthly",
        },
        {"latitude": 10.78, "longitude": 79.13, "start_date": "1939-12-31", "end_date": "1940-01-05"},
    ]

    for params in invalid_cases:
        resp = client.get("/api/weather/historical", params=params)
        assert resp.status_code == 422, f"Expected 422 for {params}, got {resp.status_code}"


# 3. Error Handling Tests
def test_historical_connection_and_timeout_errors_return_503(client):
    _override_service_with_era5_transport(
        lambda req: (_ for _ in ()).throw(
            httpx.ConnectError("https://archive-api.open-meteo.com unreachable", request=req)
        )
    )
    resp_conn = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_conn.status_code == 503
    assert "archive-api.open-meteo.com" not in resp_conn.json()["detail"]

    _override_service_with_era5_transport(
        lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("Read timed out", request=req))
    )
    resp_timeout = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_timeout.status_code == 503
    assert "unavailable" in resp_timeout.json()["detail"].lower()


def test_historical_rate_limit_and_auth_failures_return_503(client):
    _override_service_with_error(
        ProviderRateLimitError(
            "Rate limit hit",
            provider_name="Open-Meteo",
            retry_after_seconds=90.0,
        )
    )
    resp_429 = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_429.status_code == 503
    assert resp_429.headers.get("Retry-After") == "90"

    _override_service_with_error(
        ProviderAuthenticationError("Invalid secret_token_123", provider_name="Open-Meteo")
    )
    resp_auth = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_auth.status_code == 503
    assert "secret_token_123" not in resp_auth.json()["detail"]


def test_historical_invalid_upstream_and_empty_result_return_502(client):
    # Empty ERA5 response arrays -> SchemaNormalizationError -> 502
    _override_service_with_era5_transport(
        lambda req: httpx.Response(200, json=_make_era5_daily_json([]))
    )
    resp_empty = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_empty.status_code == 502

    # Extraction / normalization error propagation
    _override_service_with_error(
        DataExtractionError("Corrupt upstream payload", provider_name="Open-Meteo")
    )
    resp_err = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.78,
            "longitude": 79.13,
            "start_date": "2024-01-01",
            "end_date": "2024-01-05",
        },
    )
    assert resp_err.status_code == 502


# 4. Regression Checks
def test_forecast_health_and_openapi_regression(client):
    # Verify forecast endpoint still works independently
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).date().isoformat()
    forecast_json = {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
        },
        "daily": {
            "time": [tomorrow],
            "temperature_2m_min": [23.0],
            "temperature_2m_max": [31.5],
            "precipitation_sum": [1.0],
        },
    }
    forecast_provider = OpenMeteoForecastProvider(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=forecast_json)),
        app_settings=_test_settings(),
    )
    app.dependency_overrides[get_weather_service] = lambda: WeatherService(
        provider=forecast_provider
    )
    forecast_resp = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )
    assert forecast_resp.status_code == 200
    assert forecast_resp.json()["source"]["source_type"] == "FORECAST"

    # Health check
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "healthy"

    # OpenAPI includes both weather endpoints
    openapi_resp = client.get("/api/openapi.json")
    assert openapi_resp.status_code == 200
    paths = openapi_resp.json()["paths"]
    assert "/api/health" in paths
    assert "/api/weather/forecast" in paths
    assert "/api/weather/historical" in paths
