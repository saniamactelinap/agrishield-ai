from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.routes.soil_water import get_soil_water_service
from app.data.crop_coefficients import get_crop_profile
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderConnectionError,
    ProviderRateLimitError,
)
from app.main import app
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.crop_coefficient import (
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    DailyCropEvapotranspiration,
    Fao56GrowthStage,
    KcDeterminationMethod,
    PeriodCropWaterSummary,
)
from app.schemas.location import LocationReference
from app.schemas.soil import (
    ModelledSoilProfile,
    SoilDepthInterval,
    SoilDepthProfileSummary,
    SoilPropertyDepthObservation,
    SoilPropertyLayer,
    SoilStatisticSet,
)
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.soil_water_service import SoilWaterService


def _location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
    )


def _mock_soil() -> ModelledSoilProfile:
    meta = DataSourceMetadata(
        source_name="ISRIC SoilGrids 2.0",
        source_type=DataSourceType.MODELLED,
        retrieved_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        source_record_id="SG-API-TEST",
        spatial_resolution_m=250.0,
    )
    intervals = [
        ("0-5cm", 0.0, 5.0),
        ("5-15cm", 5.0, 15.0),
        ("15-30cm", 15.0, 30.0),
        ("30-60cm", 30.0, 60.0),
        ("60-100cm", 60.0, 100.0),
    ]
    summaries = []
    obs = []
    for label, top_cm, bot_cm in intervals:
        iv = SoilDepthInterval(label=label, top_depth_cm=top_cm, bottom_depth_cm=bot_cm)
        summaries.append(
            SoilDepthProfileSummary(
                depth=iv,
                sand_pct=20.0,
                clay_pct=15.0,
                silt_pct=65.0,
                organic_carbon_g_kg=11.6,
                bulk_density_kg_dm3=1.35,
            )
        )
        obs.append(
            SoilPropertyDepthObservation(
                depth=iv,
                values=SoilStatisticSet(mean=15.0),
                raw_values=SoilStatisticSet(mean=150.0),
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
            )
        )
    return ModelledSoilProfile(
        profile_id="sg-api",
        location=_location(),
        layers=[
            SoilPropertyLayer(
                property_code="clay",
                property_name="Clay",
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
                depths=obs,
            )
        ],
        depth_summaries=summaries,
        source=meta,
    )


class _StubSoilService:
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc

    async def get_soil_profile(self, **kwargs) -> ModelledSoilProfile:
        if self._exc is not None:
            raise self._exc
        return _mock_soil()


class _StubCropWaterService:
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc

    async def get_crop_water(
        self,
        *,
        crop_id: str,
        start_date: date,
        end_date: date,
        planting_date: date | None,
        data_source_mode: WaterBalanceDataSource,
        **kwargs,
    ) -> PeriodCropWaterSummary:
        if self._exc is not None:
            raise self._exc
        profile = get_crop_profile(crop_id)
        assert profile is not None
        w_meta = DataSourceMetadata(
            source_name="Open-Meteo",
            source_type=(
                DataSourceType.REANALYSIS
                if data_source_mode == WaterBalanceDataSource.HISTORICAL
                else DataSourceType.FORECAST
            ),
            retrieved_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
            source_record_id="TEST-API-W",
        )
        days = (end_date - start_date).days + 1
        daily = []
        for i in range(days):
            d = start_date + timedelta(days=i)
            daily.append(
                DailyCropEvapotranspiration(
                    date=d,
                    crop_id=crop_id,
                    growth_stage=Fao56GrowthStage.INITIAL,
                    et0_mm=4.5,
                    kc_value=profile.kc_ini,
                    etc_mm=4.5 * profile.kc_ini,
                    rainfall_mm=1.0,
                    status=CropWaterCalculationStatus.VALID,
                    kc_details=DailyCropCoefficient(
                        date=d,
                        crop_id=crop_id,
                        growth_stage=Fao56GrowthStage.INITIAL,
                        day_of_season=1 + i,
                        kc_value=profile.kc_ini,
                        determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
                        status=CropWaterCalculationStatus.VALID,
                    ),
                    weather_source=w_meta,
                    kc_source=profile.source,
                )
            )
        return PeriodCropWaterSummary(
            location=_location(),
            crop_id=crop_id,
            crop_name=profile.crop_name,
            planting_date=planting_date,
            start_date=start_date,
            end_date=end_date,
            data_source_mode=data_source_mode,
            crop_profile=profile,
            daily_records=daily,
            total_et0_mm=4.5 * days,
            total_etc_mm=4.5 * profile.kc_ini * days,
            valid_days=days,
            unavailable_days=0,
            completeness_pct=100.0,
            completeness_flag="COMPLETE",
            weather_source=w_meta,
            kc_source=profile.source,
            calculated_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        )


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_get_soil_water_balance_historical_success(client: TestClient):
    service = SoilWaterService(
        soil_service=_StubSoilService(),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_soil_water_service] = lambda: service

    resp = client.get(
        "/api/soil-water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "data_source": "historical",
            "initial_depletion_mm": 20.0,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["crop_id"] == "rice"
    assert body["completeness_flag"] == "COMPLETE"
    assert body["valid_days"] == 7
    assert body["soil_source"]["source_type"] == "MODELLED"
    assert body["weather_source"]["source_type"] == "REANALYSIS"
    assert body["initial_condition"]["source_type"] == "USER_INITIAL_DEPLETION"
    assert body["hydraulic_properties"]["is_user_override"] is False
    assert body["final_taw_mm"] > 0


def test_get_soil_water_balance_with_explicit_overrides(client: TestClient):
    service = SoilWaterService(
        soil_service=_StubSoilService(),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_soil_water_service] = lambda: service

    resp = client.get(
        "/api/soil-water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "data_source": "historical",
            "initial_scenario": "half_taw",
            "override_rooting_depth_m": 0.8,
            "override_field_capacity_m3_m3": 0.34,
            "override_wilting_point_m3_m3": 0.14,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hydraulic_properties"]["is_user_override"] is True
    assert body["final_taw_mm"] == pytest.approx(160.0)
    assert body["initial_condition"]["source_type"] == "SCENARIO_ASSUMPTION"


@pytest.mark.parametrize(
    "bad_params",
    [
        # Missing initial condition
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
        },
        # Conflicting initial conditions
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "initial_depletion_mm": 15.0,
            "initial_scenario": "field_capacity",
        },
        # Invalid latitude
        {
            "latitude": 99.0,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "initial_depletion_mm": 15.0,
        },
        # Unsupported crop
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "sugarcane",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "initial_depletion_mm": 15.0,
        },
        # Partial hydraulic override
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "initial_depletion_mm": 15.0,
            "override_field_capacity_m3_m3": 0.32,
        },
        # FC <= WP override
        {
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-07",
            "initial_depletion_mm": 15.0,
            "override_field_capacity_m3_m3": 0.15,
            "override_wilting_point_m3_m3": 0.25,
        },
    ],
)
def test_get_soil_water_balance_rejects_invalid_queries(client: TestClient, bad_params):
    service = SoilWaterService(
        soil_service=_StubSoilService(),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_soil_water_service] = lambda: service

    resp = client.get("/api/soil-water-balance", params=bad_params)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (ProviderConnectionError("Timeout", provider_name="SoilGrids"), 503),
        (ProviderRateLimitError("Rate limited", provider_name="SoilGrids", retry_after_seconds=30.0), 503),
        (DataExtractionError("Malformed upstream data", provider_name="SoilGrids"), 502),
    ],
)
def test_get_soil_water_balance_maps_upstream_errors(client: TestClient, exc, expected_status):
    service = SoilWaterService(
        soil_service=_StubSoilService(exc=exc),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_soil_water_service] = lambda: service

    resp = client.get(
        "/api/soil-water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "rice",
            "planting_date": "2024-06-01",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 10.0,
        },
    )
    assert resp.status_code == expected_status


def test_existing_routes_and_soil_water_openapi_registered(client: TestClient):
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
    ):
        assert p in paths
