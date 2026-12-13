from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.routes.irrigation import get_irrigation_service
from app.data.crop_coefficients import UnsupportedCropError
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderConnectionError,
    ProviderRateLimitError,
)
from app.main import app
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import IrrigationCalculationStatus
from app.schemas.location import LocationReference
from app.schemas.soil_water import (
    DailySoilWaterBalance,
    InitialConditionSourceType,
    InitialSoilWaterCondition,
    PeriodSoilWaterSummary,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.irrigation_service import IrrigationService


def _stub_soil_water(
    *,
    crop_id: str,
    start_date: date,
    end_date: date,
    planting_date: date | None,
    mode: WaterBalanceDataSource,
    initial_depletion_mm: float | None,
) -> PeriodSoilWaterSummary:
    if crop_id == "sugarcane":
        raise UnsupportedCropError("sugarcane")
    w_type = DataSourceType.FORECAST if mode == WaterBalanceDataSource.FORECAST else DataSourceType.REANALYSIS
    w_meta = DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=w_type,
        retrieved_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
        source_record_id="API-TEST-W",
    )
    days = (end_date - start_date).days + 1
    taw = 100.0
    raw = 55.0
    cur = initial_depletion_mm if initial_depletion_mm is not None else 25.0
    records = []
    for i in range(days):
        d = start_date + timedelta(days=i)
        rain = 0.0
        etc = 6.0
        end_dr = min(taw, cur + etc)
        records.append(
            DailySoilWaterBalance(
                date=d,
                crop_id=crop_id,
                rooting_depth_m=0.8,
                taw_mm=taw,
                raw_mm=raw,
                depletion_fraction_p=0.55,
                rainfall_mm=rain,
                effective_rainfall_mm=0.0,
                runoff_mm=0.0,
                runoff_modelled=False,
                deep_percolation_mm=0.0,
                capillary_rise_mm=0.0,
                capillary_rise_modelled=False,
                potential_etc_mm=etc,
                effective_etc_mm=etc,
                unmet_atmospheric_etc_mm=0.0,
                starting_depletion_mm=cur,
                ending_depletion_mm=end_dr,
                remaining_available_water_mm=taw - end_dr,
                stress_threshold_status=(
                    SoilWaterStressStatus.THRESHOLD_CROSSED
                    if end_dr > raw
                    else SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED
                ),
                status=SoilWaterCalculationStatus.VALID,
            )
        )
        cur = end_dr

    return PeriodSoilWaterSummary(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id=crop_id,
        crop_name="Maize (Grain)" if crop_id == "maize" else crop_id,
        planting_date=planting_date,
        start_date=start_date,
        end_date=end_date,
        data_source_mode=mode,
        valid_days=days,
        missing_days=0,
        completeness_pct=100.0,
        completeness_flag="COMPLETE",
        initial_depletion_mm=initial_depletion_mm if initial_depletion_mm is not None else 25.0,
        final_depletion_mm=cur,
        initial_condition=InitialSoilWaterCondition(
            source_type=InitialConditionSourceType.USER_INITIAL_DEPLETION,
            initial_depletion_mm=initial_depletion_mm if initial_depletion_mm is not None else 25.0,
            description="User-supplied test initial depletion",
            provenance=DataSourceMetadata(
                source_name="User-supplied",
                source_type=DataSourceType.ESTIMATED,
                retrieved_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
            ),
        ),
        daily_records=records,
        soil_source=DataSourceMetadata(
            source_name="ISRIC SoilGrids 2.0",
            source_type=DataSourceType.MODELLED,
            retrieved_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
        ),
        weather_source=w_meta,
        calculated_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
    )


class _StubSoilWaterService:
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc

    async def get_soil_water_balance(
        self,
        *,
        crop_id: str,
        start_date: date,
        end_date: date,
        planting_date: date | None,
        data_source_mode: WaterBalanceDataSource,
        initial_depletion_mm: float | None = None,
        **kwargs,
    ) -> PeriodSoilWaterSummary:
        if self._exc is not None:
            raise self._exc
        return _stub_soil_water(
            crop_id=crop_id,
            start_date=start_date,
            end_date=end_date,
            planting_date=planting_date,
            mode=data_source_mode,
            initial_depletion_mm=initial_depletion_mm,
        )


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_get_irrigation_recommendation_forecast_and_historical(client: TestClient):
    service = IrrigationService(soil_water_service=_StubSoilWaterService())  # type: ignore[arg-type]
    app.dependency_overrides[get_irrigation_service] = lambda: service

    today_utc = datetime.now(timezone.utc).date()
    end = today_utc + timedelta(days=6)
    planting = today_utc - timedelta(days=30)

    resp = client.get(
        "/api/irrigation-recommendation",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": planting.isoformat(),
            "start_date": today_utc.isoformat(),
            "end_date": end.isoformat(),
            "data_source": "forecast",
            "initial_depletion_mm": 25.0,
            "irrigation_method": "sprinkler",
            "application_efficiency": 0.75,
            "target_depletion_mm": 20.0,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["crop_id"] == "maize"
    assert body["data_source_mode"] == "forecast"
    assert body["weather_source"]["source_type"] == "FORECAST"
    assert body["efficiency"]["efficiency_fraction"] == pytest.approx(0.75)
    assert body["schedule"]["total_net_irrigation_mm"] is not None
    assert body["schedule"]["total_gross_irrigation_mm"] == pytest.approx(
        body["schedule"]["total_net_irrigation_mm"] / 0.75
    )
    assert len(body["scenarios"]) >= 2

    # Historical without efficiency -> net calculated, gross UNAVAILABLE
    hist_resp = client.get(
        "/api/irrigation-recommendation",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "data_source": "historical",
            "initial_depletion_mm": 50.0,
            "irrigation_method": "surface",
        },
    )
    assert hist_resp.status_code == 200
    h_body = hist_resp.json()
    assert h_body["weather_source"]["source_type"] == "REANALYSIS"
    assert h_body["efficiency"]["status"] == IrrigationCalculationStatus.UNAVAILABLE.value
    assert h_body["schedule"]["total_net_irrigation_mm"] > 0
    assert h_body["schedule"]["total_gross_irrigation_mm"] is None


@pytest.mark.parametrize(
    "bad_params",
    [
        # Invalid coordinates
        {
            "latitude": -95.0,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
        },
        # Invalid dates (start > end)
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-10",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
        },
        # Invalid efficiency (0 or > 1)
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
            "application_efficiency": 0.0,
        },
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
            "application_efficiency": 1.25,
        },
        # Missing initial condition
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
        },
        # Unsupported crop
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "sugarcane",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
        },
        # Target depletion exceeds TAW (100.0 mm in stub)
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 20.0,
            "target_depletion_mm": 150.0,
        },
    ],
)
def test_get_irrigation_recommendation_rejects_invalid_queries(client: TestClient, bad_params):
    service = IrrigationService(soil_water_service=_StubSoilWaterService())  # type: ignore[arg-type]
    app.dependency_overrides[get_irrigation_service] = lambda: service

    resp = client.get("/api/irrigation-recommendation", params=bad_params)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (ProviderConnectionError("Timeout", provider_name="Open-Meteo"), 503),
        (ProviderRateLimitError("Rate limited", provider_name="Open-Meteo", retry_after_seconds=20.0), 503),
        (DataExtractionError("Bad upstream payload", provider_name="SoilGrids"), 502),
    ],
)
def test_get_irrigation_recommendation_maps_upstream_errors(client: TestClient, exc, expected_status):
    service = IrrigationService(soil_water_service=_StubSoilWaterService(exc=exc))  # type: ignore[arg-type]
    app.dependency_overrides[get_irrigation_service] = lambda: service

    resp = client.get(
        "/api/irrigation-recommendation",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-05",
            "initial_depletion_mm": 25.0,
        },
    )
    assert resp.status_code == expected_status


def test_existing_routes_and_irrigation_openapi_registered(client: TestClient):
    assert client.get("/api/health").status_code == 200
    paths = client.get("/api/openapi.json").json()["paths"]
    for p in (
        "/api/health",
        "/api/weather/forecast",
        "/api/weather/historical",
        "/api/soil/profile",
        "/api/water-balance",
        "/api/crop-water",
        "/api/soil-water-balance",
        "/api/irrigation-recommendation",
    ):
        assert p in paths
