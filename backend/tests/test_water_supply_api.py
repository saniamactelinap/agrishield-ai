from datetime import date, datetime, timedelta, timezone
import json

import pytest
from fastapi.testclient import TestClient

from app.api.routes.water_supply import get_water_supply_service
from app.data.crop_coefficients import UnsupportedCropError
from app.ingestion.exceptions import ProviderConnectionError, ProviderRateLimitError
from app.main import app
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.irrigation import (
    DailyIrrigationSchedulePoint,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationEfficiencySource,
    IrrigationMethod,
    IrrigationRecommendationResponse,
    IrrigationRequirement,
    IrrigationSchedule,
    IrrigationTriggerAssessment,
    IrrigationTriggerStatus,
)
from app.schemas.location import LocationReference
from app.schemas.water_balance import WaterBalanceDataSource
from app.schemas.water_supply import WaterAvailabilityStatus
from app.services.water_supply_service import WaterSupplyService


def _stub_irrigation(
    *,
    crop_id: str,
    start_date: date,
    end_date: date,
    planting_date: date | None,
    mode: WaterBalanceDataSource,
    application_efficiency: float | None,
) -> IrrigationRecommendationResponse:
    if crop_id == "sugarcane":
        raise UnsupportedCropError("sugarcane")
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    w_type = DataSourceType.FORECAST if mode == WaterBalanceDataSource.FORECAST else DataSourceType.REANALYSIS
    w_meta = DataSourceMetadata(source_name="Open-Meteo", source_type=w_type, retrieved_at=now)
    s_meta = DataSourceMetadata(source_name="ISRIC SoilGrids 2.0", source_type=DataSourceType.MODELLED, retrieved_at=now)

    days = (end_date - start_date).days + 1
    pts = []
    for i in range(days):
        d = start_date + timedelta(days=i)
        net_mm = 30.0 if i == 0 else 0.0
        gross_mm = (net_mm / application_efficiency) if application_efficiency is not None else None
        pts.append(
            DailyIrrigationSchedulePoint(
                date=d,
                crop_id=crop_id,
                rooting_depth_m=0.8,
                taw_mm=100.0,
                raw_mm=55.0,
                rainfall_mm=0.0,
                rainfall_source_type=w_type,
                effective_rainfall_mm=0.0,
                potential_etc_mm=5.0,
                starting_depletion_mm=50.0,
                pre_irrigation_depletion_mm=56.0,
                trigger_status=(
                    IrrigationTriggerStatus.IRRIGATION_TRIGGERED
                    if i == 0
                    else IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER
                ),
                irrigation_event_planned=(i == 0),
                simulated_net_irrigation_mm=net_mm,
                simulated_gross_irrigation_mm=gross_mm,
                simulated_application_loss_mm=(gross_mm - net_mm) if gross_mm is not None else None,
                ending_depletion_mm=26.0,
                remaining_available_water_mm=74.0,
                status=IrrigationCalculationStatus.VALID,
            )
        )

    total_gross = (30.0 / application_efficiency) if application_efficiency is not None else None
    eff_obj = (
        IrrigationEfficiency(
            method=IrrigationMethod.SPRINKLER,
            efficiency_fraction=application_efficiency,
            source_type=IrrigationEfficiencySource.USER_PROVIDED,
            status=IrrigationCalculationStatus.VALID,
        )
        if application_efficiency is not None
        else IrrigationEfficiency(
            source_type=IrrigationEfficiencySource.UNAVAILABLE,
            status=IrrigationCalculationStatus.UNAVAILABLE,
            status_reason="Missing field efficiency.",
        )
    )

    return IrrigationRecommendationResponse(
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        crop_id=crop_id,
        crop_name="Maize (Grain)",
        planting_date=planting_date,
        start_date=start_date,
        end_date=end_date,
        data_source_mode=mode,
        trigger_assessment=IrrigationTriggerAssessment(
            date=end_date,
            crop_id=crop_id,
            status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
            reason="Test",
        ),
        immediate_requirement=IrrigationRequirement(
            date=end_date,
            crop_id=crop_id,
            net_irrigation_mm=0.0,
            gross_irrigation_mm=0.0,
            status=IrrigationCalculationStatus.VALID,
            gross_status=IrrigationCalculationStatus.VALID,
            provenance=w_meta,
        ),
        efficiency=eff_obj,
        schedule=IrrigationSchedule(
            start_date=start_date,
            end_date=end_date,
            potential_irrigation_dates=[start_date],
            trigger_threshold_description="RAW",
            daily_records=pts,
            total_net_irrigation_mm=30.0,
            total_gross_irrigation_mm=total_gross,
            valid_days=days,
            missing_days=0,
            completeness_pct=100.0,
            completeness_flag="COMPLETE",
        ),
        soil_source=s_meta,
        weather_source=w_meta,
        calculated_at=now,
        completeness_pct=100.0,
        completeness_flag="COMPLETE",
    )


class _StubIrrigationService:
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc

    async def get_irrigation_recommendation(
        self,
        *,
        crop_id: str,
        start_date: date,
        end_date: date,
        planting_date: date | None,
        data_source_mode: WaterBalanceDataSource,
        application_efficiency: float | None = None,
        **kwargs,
    ) -> IrrigationRecommendationResponse:
        if self._exc is not None:
            raise self._exc
        return _stub_irrigation(
            crop_id=crop_id,
            start_date=start_date,
            end_date=end_date,
            planting_date=planting_date,
            mode=data_source_mode,
            application_efficiency=application_efficiency,
        )


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_get_water_supply_assessment_sufficient_and_nested_sources(client: TestClient):
    svc = WaterSupplyService(irrigation_service=_StubIrrigationService())  # type: ignore[arg-type]
    app.dependency_overrides[get_water_supply_service] = lambda: svc

    # Net = 30 mm * 1.0 ha = 300 m³; field eff = 0.75 -> 400 m³; conveyance = 0.80 -> 500 m³ withdrawal
    # Supply = 600 m³ farm pond -> SUFFICIENT, remaining = 100 m³
    resp = client.get(
        "/api/water-supply-assessment",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "data_source": "historical",
            "initial_depletion_mm": 50.0,
            "application_efficiency": 0.75,
            "irrigated_area_ha": 1.0,
            "conveyance_efficiency": 0.80,
            "source_id": "POND-1",
            "source_name": "Farm Pond",
            "source_type": "FARM_POND",
            "available_volume_m3": 600.0,
            "reduced_supply_factor": 0.50,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["deficit"]["status"] == WaterAvailabilityStatus.SUFFICIENT.value
    assert body["demand"]["source_withdrawal_required_m3"] == pytest.approx(500.0)
    assert body["deficit"]["remaining_supply_after_demand_m3"] == pytest.approx(100.0)
    assert body["weather_source"]["source_type"] == "REANALYSIS"
    assert len(body["scenarios"]) == 2

    # Missing supply sources -> UNAVAILABLE (never fabricated)
    missing_src_resp = client.get(
        "/api/water-supply-assessment",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 50.0,
            "application_efficiency": 0.75,
            "irrigated_area_ha": 1.0,
            "conveyance_efficiency": 0.80,
        },
    )
    assert missing_src_resp.status_code == 200
    assert missing_src_resp.json()["deficit"]["status"] == WaterAvailabilityStatus.UNAVAILABLE.value


@pytest.mark.parametrize(
    "bad_params",
    [
        # Invalid conveyance efficiency > 1
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
            "conveyance_efficiency": 1.5,
        },
        # Invalid irrigated_area_ha <= 0
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
            "irrigated_area_ha": 0.0,
        },
        # available_volume_m3 > total_capacity_m3
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
            "total_capacity_m3": 100.0,
            "available_volume_m3": 250.0,
        },
        # Unsupported crop
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "sugarcane",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
        },
        # Malformed sources_json
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
            "sources_json": json.dumps([{"source_id": "bad"}]),
        },
    ],
)
def test_get_water_supply_assessment_rejects_invalid_inputs(client: TestClient, bad_params):
    svc = WaterSupplyService(irrigation_service=_StubIrrigationService())  # type: ignore[arg-type]
    app.dependency_overrides[get_water_supply_service] = lambda: svc

    resp = client.get("/api/water-supply-assessment", params=bad_params)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (ProviderConnectionError("Timeout", provider_name="Open-Meteo"), 503),
        (ProviderRateLimitError("Rate limited", provider_name="Open-Meteo", retry_after_seconds=30.0), 503),
    ],
)
def test_get_water_supply_assessment_maps_upstream_errors(client: TestClient, exc, expected_status):
    svc = WaterSupplyService(irrigation_service=_StubIrrigationService(exc=exc))  # type: ignore[arg-type]
    app.dependency_overrides[get_water_supply_service] = lambda: svc

    resp = client.get(
        "/api/water-supply-assessment",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-05-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 25.0,
        },
    )
    assert resp.status_code == expected_status


def test_existing_endpoints_unaffected_and_openapi_registered(client: TestClient):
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
        "/api/water-supply-assessment",
    ):
        assert p in paths
