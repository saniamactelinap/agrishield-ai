from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.routes.crop_water import get_crop_water_service
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderConnectionError,
    ProviderRateLimitError,
)
from app.main import app
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyRainfallBalance,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.services.crop_water_service import CropWaterService


def _fake_period_water_balance(
    start: date,
    end: date,
    *,
    mode: WaterBalanceDataSource,
    et0_per_day: float = 4.5,
) -> PeriodWaterBalance:
    days = (end - start).days + 1
    records = [
        DailyRainfallBalance(
            date=start + timedelta(days=i),
            rainfall_mm=1.0,
            et0_mm=et0_per_day,
            rainfall_minus_et0_mm=1.0 - et0_per_day,
            status=WaterBalanceCalculationStatus.VALID,
        )
        for i in range(days)
    ]
    return PeriodWaterBalance(
        assessment_id=f"wb-api-{mode.value}",
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        data_source_mode=mode,
        start_date=start,
        end_date=end,
        total_days=days,
        valid_days=days,
        missing_days=0,
        completeness_pct=100.0,
        is_complete=True,
        total_rainfall_mm=float(days),
        total_et0_mm=et0_per_day * days,
        cumulative_balance_mm=(1.0 - et0_per_day) * days,
        daily_records=records,
        source=DataSourceMetadata(
            source_name="Open-Meteo",
            source_type=(
                DataSourceType.REANALYSIS
                if mode == WaterBalanceDataSource.HISTORICAL
                else DataSourceType.FORECAST
            ),
            retrieved_at=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
            source_record_id="TEST-API-WEATHER",
        ),
    )


class _StubWaterBalanceService:
    def __init__(self, exc: Exception | None = None, et0_per_day: float = 4.5) -> None:
        self._exc = exc
        self._et0_per_day = et0_per_day

    async def get_water_balance(
        self,
        *,
        start_date: date,
        end_date: date,
        data_source_mode: WaterBalanceDataSource,
        **kwargs,
    ) -> PeriodWaterBalance:
        if self._exc is not None:
            raise self._exc
        return _fake_period_water_balance(
            start_date,
            end_date,
            mode=data_source_mode,
            et0_per_day=self._et0_per_day,
        )


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_get_crop_water_historical_success(client: TestClient):
    service = CropWaterService(water_balance_service=_StubWaterBalanceService(et0_per_day=5.0))  # type: ignore[arg-type]
    app.dependency_overrides[get_crop_water_service] = lambda: service

    resp = client.get(
        "/api/crop-water",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "planting_date": "2024-06-01",
            "data_source": "historical",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["crop_id"] == "rice"
    assert body["data_source_mode"] == "historical"
    assert body["completeness_flag"] == "COMPLETE"
    assert body["valid_days"] == 5
    assert body["total_etc_mm"] == pytest.approx(5 * 5.0 * 1.05)
    assert body["weather_source"]["source_type"] == "REANALYSIS"
    assert body["kc_source"]["source_type"] == "DERIVED"
    assert body["crop_profile"]["source_publication_id"] == "FAO-IDP-56-T11-T12-RICE"
    assert body["crop_calendar"]["planting_date"] == "2024-06-01"


def test_get_crop_water_forecast_success(client: TestClient):
    service = CropWaterService(water_balance_service=_StubWaterBalanceService(et0_per_day=4.0))  # type: ignore[arg-type]
    app.dependency_overrides[get_crop_water_service] = lambda: service

    today_utc = datetime.now(timezone.utc).date()
    end = today_utc + timedelta(days=2)

    resp = client.get(
        "/api/crop-water",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "start_date": today_utc.isoformat(),
            "end_date": end.isoformat(),
            "planting_date": today_utc.isoformat(),
            "data_source": "forecast",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source_mode"] == "forecast"
    assert body["weather_source"]["source_type"] == "FORECAST"
    assert body["valid_days"] == 3
    assert body["total_etc_mm"] == pytest.approx(3 * 4.0 * 0.30)


def test_get_crop_water_missing_planting_date_returns_missing_calendar(client: TestClient):
    service = CropWaterService(water_balance_service=_StubWaterBalanceService(et0_per_day=4.5))  # type: ignore[arg-type]
    app.dependency_overrides[get_crop_water_service] = lambda: service

    resp = client.get(
        "/api/crop-water",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "wheat",
            "start_date": "2024-01-10",
            "end_date": "2024-01-12",
            "data_source": "historical",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["completeness_flag"] == "MISSING_CALENDAR"
    assert body["valid_days"] == 0
    assert body["total_etc_mm"] is None
    assert all(rec["et0_mm"] == pytest.approx(4.5) for rec in body["daily_records"])


def test_get_crop_water_unsupported_crop_returns_422(client: TestClient):
    service = CropWaterService(water_balance_service=_StubWaterBalanceService())  # type: ignore[arg-type]
    app.dependency_overrides[get_crop_water_service] = lambda: service

    resp = client.get(
        "/api/crop-water",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "sugarcane",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "planting_date": "2024-06-01",
            "data_source": "historical",
        },
    )
    assert resp.status_code == 422
    assert "ratoon" in resp.json()["detail"].lower()


@pytest.mark.parametrize(
    "bad_params",
    [
        {
            "latitude": 95.0,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-10",
            "end_date": "2024-06-01",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "   ",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "expected_harvest_date": "2024-10-30",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "planting_date": "2024-06-01",
            "expected_harvest_date": "2024-05-01",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "planting_date": "2024-06-10",
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "data_source": "satellite_invalid",
        },
    ],
)
def test_get_crop_water_rejects_invalid_queries(client: TestClient, bad_params):
    resp = client.get("/api/crop-water", params=bad_params)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_retry_after"),
    [
        (ProviderConnectionError("Timeout", provider_name="Open-Meteo"), 503, None),
        (ProviderRateLimitError("Too many requests", provider_name="Open-Meteo", retry_after_seconds=45.0), 503, "45"),
        (DataExtractionError("Bad JSON", provider_name="Open-Meteo"), 502, None),
    ],
)
def test_get_crop_water_maps_upstream_errors(client: TestClient, exc, expected_status, expected_retry_after):
    service = CropWaterService(water_balance_service=_StubWaterBalanceService(exc=exc))  # type: ignore[arg-type]
    app.dependency_overrides[get_crop_water_service] = lambda: service

    resp = client.get(
        "/api/crop-water",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "planting_date": "2024-06-01",
            "data_source": "historical",
        },
    )
    assert resp.status_code == expected_status
    if expected_retry_after is not None:
        assert resp.headers.get("Retry-After") == expected_retry_after


def test_existing_routes_and_openapi_registration(client: TestClient):
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200

    openapi_resp = client.get("/api/openapi.json")
    assert openapi_resp.status_code == 200
    paths = openapi_resp.json()["paths"]
    for expected_path in (
        "/api/health",
        "/api/weather/forecast",
        "/api/weather/historical",
        "/api/soil/profile",
        "/api/water-balance",
        "/api/crop-water",
    ):
        assert expected_path in paths
