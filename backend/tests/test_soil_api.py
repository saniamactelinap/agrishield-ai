from datetime import datetime, timezone
from typing import Any, Callable, Dict, Generator, List
import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.routes.soil import get_soil_service
from app.api.routes.weather import get_weather_service
from app.core.config import Settings
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.soil import SoilGridsProvider
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    OpenMeteoForecastProvider,
)
from app.main import app
from app.services.soil_service import SoilService
from app.services.weather_service import WeatherService


@pytest.fixture(autouse=True)
def reset_dependency_overrides() -> Generator[None, None, None]:
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _soil_test_settings() -> Settings:
    return Settings(
        SOILGRIDS_API_URL="https://rest.isric.org/soilgrids/v2.0",
        SOILGRIDS_CONNECT_TIMEOUT_SECONDS=2.0,
        SOILGRIDS_READ_TIMEOUT_SECONDS=10.0,
        SOILGRIDS_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def _override_soil_service_with_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    transport = httpx.MockTransport(handler)
    provider = SoilGridsProvider(
        transport=transport,
        app_settings=_soil_test_settings(),
    )
    service = SoilService(provider=provider)
    app.dependency_overrides[get_soil_service] = lambda: service


def _override_soil_service_with_error(error: Exception) -> None:
    class FailingSoilService(SoilService):
        async def get_soil_profile(self, **kwargs: Any) -> Any:
            raise error

    app.dependency_overrides[get_soil_service] = lambda: FailingSoilService()


def _make_soilgrids_api_payload(
    *,
    lat: float = 10.7867,
    lon: float = 79.1378,
    null_pixel: bool = False,
) -> Dict[str, Any]:
    val_mean = None if null_pixel else 65
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {
            "layers": [
                {
                    "name": "phh2o",
                    "unit_measure": {
                        "d_factor": 10,
                        "mapped_units": "pH*10",
                        "target_units": "-",
                        "uncertainty_unit": "",
                    },
                    "depths": [
                        {
                            "range": {"top_depth": 0, "bottom_depth": 5, "unit_depth": "cm"},
                            "label": "0-5cm",
                            "values": {
                                "mean": val_mean,
                                "Q0.05": None if null_pixel else 58,
                                "Q0.5": None if null_pixel else 65,
                                "Q0.95": None if null_pixel else 72,
                                "uncertainty": None if null_pixel else 2,
                            },
                        }
                    ],
                },
                {
                    "name": "clay",
                    "unit_measure": {
                        "d_factor": 10,
                        "mapped_units": "g/kg",
                        "target_units": "%",
                        "uncertainty_unit": "",
                    },
                    "depths": [
                        {
                            "range": {"top_depth": 0, "bottom_depth": 5, "unit_depth": "cm"},
                            "label": "0-5cm",
                            "values": {
                                "mean": None if null_pixel else 295,
                                "Q0.05": None if null_pixel else 210,
                                "Q0.5": None if null_pixel else 290,
                                "Q0.95": None if null_pixel else 360,
                                "uncertainty": None if null_pixel else 5,
                            },
                        }
                    ],
                },
            ]
        },
        "query_time_s": 0.91,
    }


def test_soil_profile_endpoint_success_and_provenance(client: TestClient) -> None:
    captured_requests: List[httpx.Request] = []
    payload = _make_soilgrids_api_payload(lat=10.7867, lon=79.1378)

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=payload)

    _override_soil_service_with_transport(handler)

    response = client.get(
        "/api/soil/profile",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "state_id": "ST-TN",
            "district_id": "DT-TNJ",
            "district_name": "Thanjavur",
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["dataset"] == "SoilGrids 2.0"
    assert body["model_version"] == "2.0"
    assert body["masked_pixel"] is False
    assert body["query_time_s"] == pytest.approx(0.91)
    assert body["provider_coordinates"]["latitude"] == pytest.approx(10.7867)
    assert body["provider_coordinates"]["longitude"] == pytest.approx(79.1378)

    assert body["location"]["state_id"] == "ST-TN"
    assert body["location"]["district_id"] == "DT-TNJ"
    assert body["location"]["district_name"] == "Thanjavur"
    assert body["location"]["coordinates"]["latitude"] == pytest.approx(10.7867)
    assert body["location"]["coordinates"]["longitude"] == pytest.approx(79.1378)

    # Provenance distinguishes modelled data from physical sensor observations
    assert body["source"]["source_name"] == "ISRIC SoilGrids"
    assert body["source"]["source_type"] == "MODELLED"
    assert body["source"]["spatial_resolution_m"] == 250.0
    assert body["source"]["retrieved_at"] is not None

    assert len(body["layers"]) == 2
    assert body["depth_summaries"][0]["depth"]["label"] == "0-5cm"
    assert body["depth_summaries"][0]["ph_h2o"] == pytest.approx(6.5)
    assert body["depth_summaries"][0]["clay_pct"] == pytest.approx(29.5)
    assert body["depth_summaries"][0]["bulk_density_kg_dm3"] is None

    assert len(captured_requests) == 1
    assert captured_requests[0].url.path == "/soilgrids/v2.0/properties/query"


def test_soil_profile_filtered_query_and_boundary_coordinates(client: TestClient) -> None:
    captured_requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=_make_soilgrids_api_payload(lat=-90.0, lon=180.0))

    _override_soil_service_with_transport(handler)

    response = client.get(
        "/api/soil/profile",
        params=[
            ("latitude", "-90.0"),
            ("longitude", "180.0"),
            ("properties", "phh2o"),
            ("depths", "0-5cm"),
            ("values", "mean"),
        ],
    )

    assert response.status_code == 200
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.url.params.get_list("property") == ["phh2o"]
    assert req.url.params.get_list("depth") == ["0-5cm"]
    assert req.url.params.get_list("value") == ["mean"]


def test_soil_profile_masked_pixel_preserves_nulls(client: TestClient) -> None:
    payload = _make_soilgrids_api_payload(null_pixel=True)
    _override_soil_service_with_transport(lambda req: httpx.Response(200, json=payload))

    response = client.get(
        "/api/soil/profile",
        params={"latitude": 10.7867, "longitude": 79.1378},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["masked_pixel"] is True
    assert body["depth_summaries"][0]["ph_h2o"] is None
    assert body["depth_summaries"][0]["clay_pct"] is None


@pytest.mark.parametrize(
    "query_params",
    [
        {},
        {"latitude": 10.7867},
        {"longitude": 79.1378},
        {"latitude": -90.1, "longitude": 79.1378},
        {"latitude": 90.1, "longitude": 79.1378},
        {"latitude": "invalid", "longitude": 79.1378},
        {"latitude": "nan", "longitude": 79.1378},
        {"latitude": 10.7867, "longitude": -180.1},
        {"latitude": 10.7867, "longitude": 180.1},
        {"latitude": 10.7867, "longitude": "invalid"},
        {"latitude": 10.7867, "longitude": "inf"},
        {"latitude": 10.7867, "longitude": 79.1378, "unexpected_param": "abc"},
        {"latitude": 10.7867, "longitude": 79.1378, "properties": "unsupported_prop"},
        {"latitude": 10.7867, "longitude": 79.1378, "depths": "0-999cm"},
    ],
)
def test_soil_profile_rejects_invalid_queries_with_422(
    client: TestClient,
    query_params: Dict[str, Any],
) -> None:
    response = client.get("/api/soil/profile", params=query_params)
    assert response.status_code == 422


def test_soil_profile_connection_and_timeout_errors_return_503(client: TestClient) -> None:
    def conn_fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-internal-host unreachable", request=req)

    _override_soil_service_with_transport(conn_fail)
    resp_conn = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})
    assert resp_conn.status_code == 503
    assert "Traceback" not in resp_conn.text
    assert "secret-internal-host" not in resp_conn.text

    def timeout_fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream socket timeout", request=req)

    _override_soil_service_with_transport(timeout_fail)
    resp_timeout = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})
    assert resp_timeout.status_code == 503
    assert "Traceback" not in resp_timeout.text


def test_soil_profile_rate_limit_and_auth_return_503(client: TestClient) -> None:
    _override_soil_service_with_transport(
        lambda req: httpx.Response(429, headers={"Retry-After": "60"}, json={"detail": "rate limit"})
    )
    resp_429 = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})
    assert resp_429.status_code == 503
    assert resp_429.headers.get("retry-after") == "60"

    _override_soil_service_with_error(
        ProviderAuthenticationError("Invalid secret token xyz", provider_name="ISRIC SoilGrids")
    )
    resp_auth = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})
    assert resp_auth.status_code == 503
    assert "xyz" not in resp_auth.text


@pytest.mark.parametrize(
    "error",
    [
        DataExtractionError("Upstream returned internal stack line", provider_name="ISRIC SoilGrids"),
        SchemaNormalizationError("Missing layers", provider_name="ISRIC SoilGrids"),
        ProviderConnectionError("Down", provider_name="ISRIC SoilGrids"),
        ProviderRateLimitError("Limited", provider_name="ISRIC SoilGrids", retry_after_seconds=30.0),
    ],
)
def test_soil_profile_error_mapping_and_no_leakage(client: TestClient, error: Exception) -> None:
    _override_soil_service_with_error(error)
    response = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})

    if isinstance(error, (ProviderConnectionError, ProviderRateLimitError)):
        assert response.status_code == 503
    else:
        assert response.status_code == 502

    assert "Traceback" not in response.text
    assert "Upstream returned internal stack line" not in response.text


def test_soil_profile_invalid_upstream_json_returns_502(client: TestClient) -> None:
    _override_soil_service_with_transport(
        lambda req: httpx.Response(200, json={"unexpected": "structure"})
    )
    response = client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.2})
    assert response.status_code == 502


def test_existing_weather_health_and_openapi_registration(client: TestClient) -> None:
    # Health
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "healthy"

    # OpenAPI schema includes all endpoints
    openapi_resp = client.get("/api/openapi.json")
    assert openapi_resp.status_code == 200
    paths = openapi_resp.json()["paths"]
    assert "/api/health" in paths
    assert "/api/weather/forecast" in paths
    assert "/api/weather/historical" in paths
    assert "/api/soil/profile" in paths

    # Existing forecast & historical weather endpoints still work cleanly
    fc_date = datetime.now(timezone.utc).date().isoformat()
    weather_service = WeatherService(
        provider=OpenMeteoForecastProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "latitude": 10.75,
                        "longitude": 79.125,
                        "utc_offset_seconds": 0,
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
                            "time": ["2099-01-01"],
                            "temperature_2m_min": [22.0],
                            "temperature_2m_max": [31.0],
                            "precipitation_sum": [1.0],
                            "precipitation_probability_max": [30],
                            "relative_humidity_2m_mean": [70],
                            "wind_speed_10m_max": [12.0],
                        },
                    },
                )
            )
        ),
        historical_provider=Era5HistoricalWeatherProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "latitude": 10.75,
                        "longitude": 79.125,
                        "utc_offset_seconds": 0,
                        "daily_units": {
                            "time": "iso8601",
                            "temperature_2m_max": "°C",
                            "temperature_2m_min": "°C",
                            "precipitation_sum": "mm",
                            "precipitation_hours": "h",
                            "wind_speed_10m_max": "km/h",
                        },
                        "daily": {
                            "time": ["2024-01-01"],
                            "temperature_2m_max": [31.2],
                            "temperature_2m_min": [22.0],
                            "precipitation_sum": [0.5],
                            "precipitation_hours": [1.0],
                            "wind_speed_10m_max": [11.0],
                        },
                    },
                )
            )
        ),
    )
    app.dependency_overrides[get_weather_service] = lambda: weather_service

    fc_resp = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.75, "longitude": 79.125, "granularity": "daily"},
    )
    assert fc_resp.status_code == 200
    assert fc_resp.json()["source"]["source_type"] == "FORECAST"

    hist_resp = client.get(
        "/api/weather/historical",
        params={
            "latitude": 10.75,
            "longitude": 79.125,
            "start_date": "2024-01-01",
            "end_date": "2024-01-01",
        },
    )
    assert hist_resp.status_code == 200
    assert hist_resp.json()["source"]["source_type"] == "REANALYSIS"
