from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Generator, List
import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.routes.soil import get_soil_service
from app.api.routes.water_balance import get_water_balance_service
from app.api.routes.weather import get_weather_service
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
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
from app.services.water_balance_service import WaterBalanceService
from app.services.weather_service import WeatherService


@pytest.fixture(autouse=True)
def reset_dependency_overrides() -> Generator[None, None, None]:
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _historical_payload(
    dates: List[str],
    *,
    elevation: float | None = 59.0,
    include_radiation: bool = True,
) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_max": [32.5 + i for i in range(n)],
        "temperature_2m_min": [22.0 + i for i in range(n)],
        "precipitation_sum": [12.0 if i == 0 else 1.0 for i in range(n)],
        "precipitation_hours": [2.0 for _ in range(n)],
        "wind_speed_10m_max": [22.0 for _ in range(n)],
        "wind_speed_10m_mean": [10.0 for _ in range(n)],
        "relative_humidity_2m_mean": [70.0 for _ in range(n)],
        "relative_humidity_2m_min": [50.0 for _ in range(n)],
        "relative_humidity_2m_max": [88.0 for _ in range(n)],
    }
    daily_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m_max": "°C",
        "temperature_2m_min": "°C",
        "precipitation_sum": "mm",
        "precipitation_hours": "h",
        "wind_speed_10m_max": "km/h",
        "wind_speed_10m_mean": "km/h",
        "relative_humidity_2m_mean": "%",
        "relative_humidity_2m_min": "%",
        "relative_humidity_2m_max": "%",
    }
    if include_radiation:
        daily["shortwave_radiation_sum"] = [21.0 for _ in range(n)]
        daily_units["shortwave_radiation_sum"] = "MJ/m²"

    payload: Dict[str, Any] = {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "daily_units": daily_units,
        "daily": daily,
    }
    if elevation is not None:
        payload["elevation"] = elevation
    return payload


def _forecast_payload(dates: List[str]) -> Dict[str, Any]:
    n = len(dates)
    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "elevation": 59.0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
            "precipitation_probability_max": "%",
            "relative_humidity_2m_mean": "%",
            "relative_humidity_2m_min": "%",
            "relative_humidity_2m_max": "%",
            "wind_speed_10m_max": "km/h",
            "wind_speed_10m_mean": "km/h",
            "shortwave_radiation_sum": "MJ/m²",
        },
        "daily": {
            "time": dates,
            "temperature_2m_min": [23.0 + i for i in range(n)],
            "temperature_2m_max": [33.0 + i for i in range(n)],
            "precipitation_sum": [2.0 for _ in range(n)],
            "precipitation_probability_max": [30 for _ in range(n)],
            "relative_humidity_2m_mean": [65.0 for _ in range(n)],
            "relative_humidity_2m_min": [45.0 for _ in range(n)],
            "relative_humidity_2m_max": [85.0 for _ in range(n)],
            "wind_speed_10m_max": [20.0 for _ in range(n)],
            "wind_speed_10m_mean": [11.0 for _ in range(n)],
            "shortwave_radiation_sum": [22.0 for _ in range(n)],
        },
    }


def _override_wb_with_transports(
    *,
    forecast_handler: Callable[[httpx.Request], httpx.Response] | None = None,
    historical_handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> None:
    weather_service = WeatherService(
        provider=OpenMeteoForecastProvider(
            transport=httpx.MockTransport(
                forecast_handler or (lambda req: httpx.Response(500, json={"reason": "unused"}))
            )
        ),
        historical_provider=Era5HistoricalWeatherProvider(
            transport=httpx.MockTransport(
                historical_handler or (lambda req: httpx.Response(500, json={"reason": "unused"}))
            )
        ),
    )
    wb_service = WaterBalanceService(weather_service=weather_service)
    app.dependency_overrides[get_water_balance_service] = lambda: wb_service


def _override_wb_with_error(error: Exception) -> None:
    class FailingWaterBalanceService(WaterBalanceService):
        async def get_water_balance(self, **kwargs: Any) -> Any:
            raise error

    app.dependency_overrides[get_water_balance_service] = lambda: FailingWaterBalanceService()


def test_historical_water_balance_endpoint_success(client: TestClient) -> None:
    dates = ["2024-01-01", "2024-01-02", "2024-01-03"]
    _override_wb_with_transports(
        historical_handler=lambda req: httpx.Response(200, json=_historical_payload(dates))
    )

    resp = client.get(
        "/api/water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "data_source": "historical",
            "state_id": "ST-TN",
            "district_id": "DT-TNJ",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source_mode"] == "historical"
    assert body["source"]["source_type"] == "REANALYSIS"
    assert body["start_date"] == "2024-01-01"
    assert body["end_date"] == "2024-01-03"
    assert body["total_days"] == 3
    assert body["valid_days"] == 3
    assert body["missing_days"] == 0
    assert body["completeness_pct"] == 100.0
    assert body["is_complete"] is True
    assert body["total_rainfall_mm"] == pytest.approx(14.0)
    assert body["total_et0_mm"] > 0.0
    assert body["cumulative_balance_mm"] == pytest.approx(
        14.0 - body["total_et0_mm"], abs=1e-3
    )
    assert len(body["daily_records"]) == 3
    assert body["daily_records"][0]["status"] == "VALID"
    assert body["daily_records"][0]["et0_mm"] > 0.0


def test_forecast_water_balance_endpoint_success(client: TestClient) -> None:
    today_utc = datetime.now(timezone.utc).date()
    d1 = today_utc + timedelta(days=1)
    d2 = today_utc + timedelta(days=2)
    _override_wb_with_transports(
        forecast_handler=lambda req: httpx.Response(
            200, json=_forecast_payload([d1.isoformat(), d2.isoformat()])
        )
    )

    resp = client.get(
        "/api/water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "start_date": d1.isoformat(),
            "end_date": d2.isoformat(),
            "data_source": "forecast",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source_mode"] == "forecast"
    assert body["source"]["source_type"] == "FORECAST"
    assert body["total_days"] == 2
    assert body["valid_days"] == 2
    assert body["is_complete"] is True


def test_missing_meteorological_inputs_return_transparent_unavailable_status(
    client: TestClient,
) -> None:
    _override_wb_with_transports(
        historical_handler=lambda req: httpx.Response(
            200,
            json=_historical_payload(
                ["2024-01-01", "2024-01-02"],
                elevation=None,
                include_radiation=False,
            ),
        )
    )

    resp = client.get(
        "/api/water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "data_source": "historical",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["valid_days"] == 0
    assert body["missing_days"] == 3
    assert body["completeness_pct"] == 0.0
    assert body["is_complete"] is False
    assert body["total_rainfall_mm"] is None
    assert body["total_et0_mm"] is None
    assert body["cumulative_balance_mm"] is None
    assert body["daily_records"][0]["status"] == "UNAVAILABLE"


def test_water_balance_validation_rejects_invalid_queries_with_422(
    client: TestClient,
) -> None:
    today_utc = datetime.now(timezone.utc).date()
    tomorrow = (today_utc + timedelta(days=1)).isoformat()
    yesterday = (today_utc - timedelta(days=1)).isoformat()

    invalid_cases: List[Dict[str, Any]] = [
        {},
        {"latitude": 91.0, "longitude": 79.0, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        {"latitude": -91.0, "longitude": 79.0, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        {"latitude": 10.0, "longitude": 181.0, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        {"latitude": 10.0, "longitude": -181.0, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        {"latitude": "bad", "longitude": 79.0, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "2024-01-05", "end_date": "2024-01-01"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "not-a-date", "end_date": "2024-01-02"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "1930-01-01", "end_date": "1930-01-05"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "2024-01-01", "end_date": tomorrow, "data_source": "historical"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": yesterday, "end_date": tomorrow, "data_source": "forecast"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": tomorrow, "end_date": (today_utc + timedelta(days=25)).isoformat(), "data_source": "forecast"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "2023-01-01", "end_date": "2024-02-01", "data_source": "historical"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "2024-01-01", "end_date": "2024-01-02", "data_source": "satellite"},
        {"latitude": 10.0, "longitude": 79.0, "start_date": "2024-01-01", "end_date": "2024-01-02", "unexpected": "1"},
    ]

    for params in invalid_cases:
        resp = client.get("/api/water-balance", params=params)
        assert resp.status_code == 422, f"Expected 422 for {params}, got {resp.status_code}"


def test_water_balance_error_mapping_and_no_leakage(client: TestClient) -> None:
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("internal-host.secret timed out", request=req)

    _override_wb_with_transports(historical_handler=timeout_handler)
    resp_timeout = client.get(
        "/api/water-balance",
        params={"latitude": 10.7, "longitude": 79.1, "start_date": "2024-01-01", "end_date": "2024-01-02"},
    )
    assert resp_timeout.status_code == 503
    assert "internal-host.secret" not in resp_timeout.text

    _override_wb_with_error(
        ProviderRateLimitError("Too many requests", provider_name="Open-Meteo", retry_after_seconds=45.0)
    )
    resp_429 = client.get(
        "/api/water-balance",
        params={"latitude": 10.7, "longitude": 79.1, "start_date": "2024-01-01", "end_date": "2024-01-02"},
    )
    assert resp_429.status_code == 503
    assert resp_429.headers.get("retry-after") == "45"

    _override_wb_with_error(ProviderAuthenticationError("Bad key", provider_name="Open-Meteo"))
    resp_auth = client.get(
        "/api/water-balance",
        params={"latitude": 10.7, "longitude": 79.1, "start_date": "2024-01-01", "end_date": "2024-01-02"},
    )
    assert resp_auth.status_code == 503

    for err in (
        DataExtractionError("Upstream stack trace line", provider_name="Open-Meteo"),
        SchemaNormalizationError("Incompatible units", provider_name="Open-Meteo"),
    ):
        _override_wb_with_error(err)
        resp_502 = client.get(
            "/api/water-balance",
            params={"latitude": 10.7, "longitude": 79.1, "start_date": "2024-01-01", "end_date": "2024-01-02"},
        )
        assert resp_502.status_code == 502
        assert "Upstream stack trace line" not in resp_502.text


def test_existing_endpoints_and_openapi_regression(client: TestClient) -> None:
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200

    openapi_resp = client.get("/api/openapi.json")
    assert openapi_resp.status_code == 200
    paths = openapi_resp.json()["paths"]
    assert "/api/health" in paths
    assert "/api/weather/forecast" in paths
    assert "/api/weather/historical" in paths
    assert "/api/soil/profile" in paths
    assert "/api/water-balance" in paths

    weather_svc = WeatherService(
        provider=OpenMeteoForecastProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=_forecast_payload(["2099-01-01"]))
            )
        ),
        historical_provider=Era5HistoricalWeatherProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=_historical_payload(["2024-01-01"]))
            )
        ),
    )
    app.dependency_overrides[get_weather_service] = lambda: weather_svc
    app.dependency_overrides[get_soil_service] = lambda: SoilService(
        provider=SoilGridsProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [79.1, 10.7]},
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
                                            "values": {"mean": 65},
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
            )
        )
    )

    assert client.get("/api/weather/forecast", params={"latitude": 10.7, "longitude": 79.1}).status_code == 200
    assert (
        client.get(
            "/api/weather/historical",
            params={"latitude": 10.7, "longitude": 79.1, "start_date": "2024-01-01", "end_date": "2024-01-01"},
        ).status_code
        == 200
    )
    assert client.get("/api/soil/profile", params={"latitude": 10.7, "longitude": 79.1}).status_code == 200
