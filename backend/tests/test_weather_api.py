from datetime import datetime, timedelta, timezone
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
from app.ingestion.providers.weather import OpenMeteoForecastProvider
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
        OPEN_METEO_CONNECT_TIMEOUT_SECONDS=2.0,
        OPEN_METEO_READ_TIMEOUT_SECONDS=5.0,
        OPEN_METEO_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def _override_service_with_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    transport = httpx.MockTransport(handler)
    provider = OpenMeteoForecastProvider(
        transport=transport,
        app_settings=_test_settings(),
    )
    service = WeatherService(provider=provider)
    app.dependency_overrides[get_weather_service] = lambda: service


def _override_service_with_error(error: Exception) -> None:
    class FailingWeatherService(WeatherService):
        async def get_forecast(self, **kwargs: Any) -> Any:
            raise error

    app.dependency_overrides[get_weather_service] = lambda: FailingWeatherService()


def _make_daily_json(days: int = 2) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    dates: List[str] = [(now + timedelta(days=i + 1)).date().isoformat() for i in range(days)]
    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "generationtime_ms": 0.41,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
            "precipitation_probability_max": "%",
            "relative_humidity_2m_mean": "%",
            "wind_speed_10m_max": "km/h",
        },
        "daily": {
            "time": dates,
            "temperature_2m_min": [23.0 + i for i in range(days)],
            "temperature_2m_max": [32.5 + i for i in range(days)],
            "precipitation_sum": [1.5 + i for i in range(days)],
            "precipitation_probability_max": [40 + 5 * i for i in range(days)],
            "relative_humidity_2m_mean": [72 - i for i in range(days)],
            "wind_speed_10m_max": [14.5 + i for i in range(days)],
        },
    }


def _make_hourly_json(hours: int = 2) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    timestamps: List[str] = [
        (now + timedelta(hours=i + 2)).replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
        for i in range(hours)
    ]
    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "generationtime_ms": 0.35,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 58.0,
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "precipitation": "mm",
            "precipitation_probability": "%",
            "relative_humidity_2m": "%",
            "wind_speed_10m": "km/h",
        },
        "hourly": {
            "time": timestamps,
            "temperature_2m": [28.4 + i for i in range(hours)],
            "precipitation": [0.0 + 0.5 * i for i in range(hours)],
            "precipitation_probability": [20 + 10 * i for i in range(hours)],
            "relative_humidity_2m": [76 - i for i in range(hours)],
            "wind_speed_10m": [11.0 + i for i in range(hours)],
        },
    }


def test_daily_forecast_endpoint_success(client):
    payload = _make_daily_json(days=2)
    _override_service_with_transport(lambda req: httpx.Response(200, json=payload))

    response = client.get(
        "/api/weather/forecast",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "granularity": "daily",
            "forecast_days": 5,
            "state_id": "ST-TN",
            "district_id": "DT-TNJ",
            "district_name": "Thanjavur",
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["granularity"] == "daily"
    assert "series_id" in body
    assert "generated_at" in body
    assert "fetched_at" in body
    assert body["duration_ms"] >= 0.0

    # Location reference & coordinates
    assert body["location"]["state_id"] == "ST-TN"
    assert body["location"]["district_id"] == "DT-TNJ"
    assert body["location"]["district_name"] == "Thanjavur"
    assert body["location"]["coordinates"]["latitude"] == pytest.approx(10.7867)
    assert body["location"]["coordinates"]["longitude"] == pytest.approx(79.1378)

    # Provenance metadata
    assert body["source"]["source_name"] == "Open-Meteo"
    assert body["source"]["source_type"] == "FORECAST"
    assert body["source"]["retrieved_at"] is not None

    # Forecast points
    assert len(body["points"]) == 2
    pt = body["points"][0]
    assert pt["temp_min_c"] == 23.0
    assert pt["temp_max_c"] == 32.5
    assert pt["expected_rainfall_mm"] == 1.5
    assert pt["rainfall_probability_pct"] == 40.0
    assert pt["relative_humidity_pct"] == 72.0
    assert pt["wind_speed_kmh"] == 14.5


def test_hourly_forecast_endpoint_success(client):
    payload = _make_hourly_json(hours=3)
    _override_service_with_transport(lambda req: httpx.Response(200, json=payload))

    response = client.get(
        "/api/weather/forecast",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "granularity": "hourly",
            "forecast_days": 2,
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["granularity"] == "hourly"
    assert body["location"]["state_id"] == "UNSPECIFIED"
    assert body["location"]["district_id"] == "UNSPECIFIED"
    assert body["source"]["source_name"] == "Open-Meteo"
    assert body["source"]["source_type"] == "FORECAST"
    assert len(body["points"]) == 3
    assert body["points"][0]["temp_min_c"] == 28.4
    assert body["points"][0]["temp_max_c"] == 28.4


@pytest.mark.parametrize(
    "query_params",
    [
        {"longitude": 79.1378},  # Missing latitude
        {"latitude": 10.7867},  # Missing longitude
        {"latitude": -90.1, "longitude": 79.1378},  # Latitude below -90
        {"latitude": 90.1, "longitude": 79.1378},  # Latitude above 90
        {"latitude": 10.7867, "longitude": -180.1},  # Longitude below -180
        {"latitude": 10.7867, "longitude": 180.1},  # Longitude above 180
        {"latitude": 10.7867, "longitude": 79.1378, "granularity": "weekly"},  # Invalid granularity
        {"latitude": 10.7867, "longitude": 79.1378, "forecast_days": 0},  # Below min 1
        {"latitude": 10.7867, "longitude": 79.1378, "forecast_days": 17},  # Above max 16
    ],
)
def test_invalid_query_parameters_return_422(client, query_params):
    response = client.get("/api/weather/forecast", params=query_params)
    assert response.status_code == 422


def test_provider_connection_failure_returns_503(client):
    _override_service_with_error(
        ProviderConnectionError("Request to https://api.open-meteo.com timed out", provider_name="Open-Meteo")
    )

    response = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "unavailable" in detail.lower()
    assert "https://api.open-meteo.com" not in detail


def test_provider_rate_limit_returns_503_with_retry_after(client):
    _override_service_with_error(
        ProviderRateLimitError(
            "Open-Meteo rate limit exceeded",
            provider_name="Open-Meteo",
            retry_after_seconds=45.0,
        )
    )

    response = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )

    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "45"
    assert "rate limit" in response.json()["detail"].lower()


def test_provider_authentication_failure_returns_503(client):
    _override_service_with_error(
        ProviderAuthenticationError("Invalid secret token xyz", provider_name="Open-Meteo")
    )

    response = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "xyz" not in detail


@pytest.mark.parametrize(
    "error",
    [
        DataExtractionError("Upstream returned invalid JSON", provider_name="Open-Meteo"),
        SchemaNormalizationError("Incompatible unit °F", provider_name="Open-Meteo"),
    ],
)
def test_invalid_upstream_data_returns_502(client, error):
    _override_service_with_error(error)

    response = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )

    assert response.status_code == 502
    assert "invalid or incompatible data" in response.json()["detail"].lower()


def test_health_endpoint_and_openapi_registration(client):
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "healthy"

    openapi_resp = client.get("/api/openapi.json")
    assert openapi_resp.status_code == 200
    paths = openapi_resp.json()["paths"]
    assert "/api/health" in paths
    assert "/api/weather/forecast" in paths
