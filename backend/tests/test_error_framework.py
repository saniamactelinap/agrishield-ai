"""Comprehensive tests for centralized error handling, validation, and request traceability."""

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.routes.crop_water import get_crop_water_service
from app.api.routes.irrigation import get_irrigation_service
from app.api.routes.soil import get_soil_service
from app.api.routes.soil_water import get_soil_water_service
from app.api.routes.water_balance import get_water_balance_service
from app.api.routes.water_supply import get_water_supply_service
from app.api.routes.weather import get_weather_service
from app.api.schemas.weather import WeatherForecastQuery
from app.core.exceptions import (
    DataExpiredError,
    DataUnavailableError,
    ErrorCode,
    InvalidRequestError,
    InvalidSupplyDataError,
    UnsupportedCropApplicationError,
    UpstreamProviderError,
    ValidationAppError,
    sanitize_error_details,
)
from app.core.request_context import RequestIdLogFilter, get_request_id
from app.data.crop_coefficients import get_crop_profile
from app.ingestion.base import IngestionResult
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    SchemaNormalizationError,
)
from app.ingestion.providers.soil.soilgrids import SoilGridsParameters, SoilGridsProvider
from app.ingestion.providers.weather.era5 import (
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
)
from app.ingestion.providers.weather.open_meteo import (
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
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
from app.schemas.irrigation import (
    DailyIrrigationSchedulePoint,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationEfficiencySource,
    IrrigationRecommendationResponse,
    IrrigationRequirement,
    IrrigationSchedule,
    IrrigationTriggerAssessment,
    IrrigationTriggerStatus,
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
from app.schemas.soil_water import (
    CropRootingProfile,
    DailySoilWaterBalance,
    InitialConditionSourceType,
    InitialSoilWaterCondition,
    PeriodSoilWaterSummary,
    SoilHydraulicProperties,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.schemas.water_balance import (
    DailyRainfallBalance,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.schemas.water_supply import (
    WaterAvailabilityStatus,
    WaterDeficit,
    WaterDemand,
    WaterSupplyAssessment,
)
from app.schemas.weather import (
    HistoricalWeatherPoint,
    HistoricalWeatherSeries,
    WeatherForecastPoint,
    WeatherForecastSeries,
)
from app.services.soil_service import SoilService
from app.services.water_supply.source_registry import WaterSourceRegistryError
from app.services.weather_service import WeatherService


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _loc(lat: float = 10.7867, lon: float = 79.1378) -> LocationReference:
    return LocationReference(
        state_id="UNSPECIFIED",
        district_id="UNSPECIFIED",
        coordinates=GeoCoordinate(latitude=lat, longitude=lon, elevation_m=50.0),
    )


def _prov(source_type: DataSourceType, name: str = "Test Source") -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name=name,
        source_type=source_type,
        retrieved_at=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# 1. Core Application Error Hierarchy & Sanitization
# ---------------------------------------------------------------------------


def test_app_error_categories_and_detail_sanitization() -> None:
    cleaned = sanitize_error_details(
        {
            "provider": "Open-Meteo",
            "api_key": "secret-key-123",
            "TOKEN": "bearer-abc",
            "nested": {"password": "pw", "status_code": 503},
        }
    )
    assert cleaned == {"provider": "Open-Meteo", "nested": {"status_code": 503}}

    err_map = [
        (InvalidRequestError("bad param"), ErrorCode.INVALID_REQUEST, 422),
        (ValidationAppError("invalid input"), ErrorCode.VALIDATION_ERROR, 422),
        (UnsupportedCropApplicationError("unknown crop"), ErrorCode.UNSUPPORTED_CROP, 422),
        (InvalidSupplyDataError("bad source"), ErrorCode.INVALID_SUPPLY_DATA, 422),
        (DataUnavailableError("missing weather"), ErrorCode.DATA_UNAVAILABLE, 503),
        (DataExpiredError("expired record"), ErrorCode.DATA_EXPIRED, 422),
        (UpstreamProviderError("upstream down"), ErrorCode.PROVIDER_UNAVAILABLE, 503),
    ]
    for err, expected_code, expected_status in err_map:
        assert err.code == expected_code
        assert err.status_code == expected_status
        payload = err.to_payload(request_id="req-abc")
        assert payload.code == expected_code
        assert payload.request_id == "req-abc"


# ---------------------------------------------------------------------------
# 2. Provider Timeouts Distinguish ProviderTimeoutError While Preserving Base
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_kind", ["open_meteo", "era5", "soilgrids"])
def test_providers_raise_provider_timeout_error_on_timeout(provider_kind: str) -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("socket read timed out", request=request)

    transport = httpx.MockTransport(timeout_handler)
    loc = _loc()

    async def _invoke() -> None:
        if provider_kind == "open_meteo":
            provider = OpenMeteoForecastProvider(transport=transport)
            params = OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)
            await provider.fetch_raw(params)
        elif provider_kind == "era5":
            provider = Era5HistoricalWeatherProvider(transport=transport)
            params = Era5Parameters(
                location=loc,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 2),
                granularity=Era5Granularity.DAILY,
            )
            await provider.fetch_raw(params)
        else:
            provider = SoilGridsProvider(transport=transport)
            params = SoilGridsParameters(location=loc)
            await provider.fetch_raw(params)

    with pytest.raises(ProviderTimeoutError) as exc_info:
        asyncio.run(_invoke())

    # Subclass compatibility preserved
    assert isinstance(exc_info.value, ProviderConnectionError)


# ---------------------------------------------------------------------------
# 3. Centralized Exception-to-HTTP Mapping & Envelope Compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code", "expected_header"),
    [
        (ProviderTimeoutError("https://internal.secret timed out", provider_name="ISRIC SoilGrids"), 503, ErrorCode.PROVIDER_TIMEOUT, None),
        (ProviderConnectionError("socket error /var/secret", provider_name="ISRIC SoilGrids"), 503, ErrorCode.PROVIDER_UNAVAILABLE, None),
        (ProviderRateLimitError("rate limited", provider_name="Open-Meteo", retry_after_seconds=42.2), 503, ErrorCode.PROVIDER_RATE_LIMITED, "43"),
        (ProviderAuthenticationError("bad token secret_xyz", provider_name="Open-Meteo"), 503, ErrorCode.PROVIDER_AUTH_FAILED, None),
        (ProviderAccessVerificationError("forbidden host", provider_name="Open-Meteo"), 503, ErrorCode.PROVIDER_AUTH_FAILED, None),
        (DataExtractionError("Traceback in parser", provider_name="ISRIC SoilGrids"), 502, ErrorCode.UPSTREAM_BAD_RESPONSE, None),
        (SchemaNormalizationError("Bad schema", provider_name="Open-Meteo"), 502, ErrorCode.UPSTREAM_BAD_RESPONSE, None),
    ],
)
def test_centralized_ingestion_exception_mapping_and_provider_attribution(
    client: TestClient,
    exc: Exception,
    expected_status: int,
    expected_code: ErrorCode,
    expected_header: str | None,
) -> None:
    class _FailingSoilService:
        async def get_soil_profile(self, **kwargs):
            raise exc

    app.dependency_overrides[get_soil_service] = lambda: _FailingSoilService()

    resp = client.get(
        "/api/soil/profile",
        params={"latitude": 10.78, "longitude": 79.13},
        headers={"X-Request-ID": "trace-soil-123"},
    )
    assert resp.status_code == expected_status
    assert resp.headers.get("X-Request-ID") == "trace-soil-123"
    if expected_header is not None:
        assert resp.headers.get("Retry-After") == expected_header

    body = resp.json()
    assert body["error"]["code"] == expected_code.value
    assert body["error"]["request_id"] == "trace-soil-123"
    assert body["error"]["details"]["provider"] == exc.provider_name
    assert body["detail"] == body["error"]["message"]
    assert exc.provider_name in body["error"]["message"]

    # Zero leakage of raw upstream messages / secrets / paths
    assert "secret_xyz" not in resp.text
    assert "/var/secret" not in resp.text
    assert "https://internal.secret" not in resp.text
    assert "Traceback in parser" not in resp.text


def test_soil_route_attributes_soilgrids_not_weather_on_error(client: TestClient) -> None:
    class _FailingSoilWaterService:
        async def get_soil_water_balance(self, **kwargs):
            raise ProviderConnectionError("SoilGrids connect failed", provider_name="ISRIC SoilGrids")

    app.dependency_overrides[get_soil_water_service] = lambda: _FailingSoilWaterService()
    resp = client.get(
        "/api/soil-water-balance",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 10.0,
        },
    )
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"]["code"] == ErrorCode.PROVIDER_UNAVAILABLE.value
    assert "ISRIC SoilGrids" in body["error"]["message"]
    assert "Weather data provider" not in body["error"]["message"]


def test_domain_app_errors_and_registry_errors_map_cleanly(client: TestClient) -> None:
    class _ExpiredSupplyService:
        async def assess_water_supply(self, **kwargs):
            raise DataExpiredError("Canal supply observation expired yesterday.", details={"source_id": "CANAL-1"})

    app.dependency_overrides[get_water_supply_service] = lambda: _ExpiredSupplyService()
    resp_expired = client.get(
        "/api/water-supply-assessment",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 10.0,
        },
    )
    assert resp_expired.status_code == 422
    assert resp_expired.json()["error"]["code"] == ErrorCode.DATA_EXPIRED.value
    assert resp_expired.json()["error"]["details"] == {"source_id": "CANAL-1"}

    class _BadSupplyRegistryService:
        async def assess_water_supply(self, **kwargs):
            raise WaterSourceRegistryError("Contradictory source record")

    app.dependency_overrides[get_water_supply_service] = lambda: _BadSupplyRegistryService()
    resp_reg = client.get(
        "/api/water-supply-assessment",
        params={
            "latitude": 10.7867,
            "longitude": 79.1378,
            "crop_id": "maize",
            "start_date": "2024-06-01",
            "end_date": "2024-06-03",
            "initial_depletion_mm": 10.0,
        },
    )
    assert resp_reg.status_code == 422
    assert resp_reg.json()["error"]["code"] == ErrorCode.INVALID_SUPPLY_DATA.value


def test_unhandled_exception_returns_sanitized_500_with_request_id() -> None:
    class _CrashingWeatherService:
        async def get_forecast(self, **kwargs):
            raise RuntimeError("DB_PASSWORD=supersecret C:\\internal\\path.py exploded")

    app.dependency_overrides[get_weather_service] = lambda: _CrashingWeatherService()
    try:
        with TestClient(app, raise_server_exceptions=False) as no_raise_client:
            resp = no_raise_client.get(
                "/api/weather/forecast",
                params={"latitude": 10.7867, "longitude": 79.1378},
                headers={"X-Request-ID": "crash-trace-99"},
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 500
    assert resp.headers.get("X-Request-ID") == "crash-trace-99"
    body = resp.json()
    assert body["error"]["code"] == ErrorCode.INTERNAL_ERROR.value
    assert body["error"]["request_id"] == "crash-trace-99"
    assert body["error"]["message"] == "An unexpected internal error occurred."
    assert "supersecret" not in resp.text
    assert "internal" not in body["error"]["message"].lower() or "unexpected internal error" in body["error"]["message"].lower()
    assert "C:\\internal" not in resp.text
    assert "Traceback" not in resp.text


def test_internal_pydantic_validation_error_maps_to_sanitized_500(client: TestClient) -> None:
    class _BrokenOutputService:
        async def get_forecast(self, **kwargs):
            # Missing required 'coordinates' triggers internal Pydantic ValidationError
            return WeatherForecastPoint(
                forecast_generated_at=datetime.now(timezone.utc),
                forecast_target_time=datetime.now(timezone.utc) + timedelta(days=1),
                lead_time_hours=24,
                temp_min_c=20.0,
                temp_max_c=30.0,
                source=_prov(DataSourceType.FORECAST, "Open-Meteo"),
            )  # type: ignore[call-arg]

    app.dependency_overrides[get_weather_service] = lambda: _BrokenOutputService()
    resp = client.get(
        "/api/weather/forecast",
        params={"latitude": 10.7867, "longitude": 79.1378},
        headers={"X-Request-ID": "pydantic-500"},
    )
    assert resp.status_code == 500
    body = resp.json()
    assert body["error"]["code"] == ErrorCode.INTERNAL_ERROR.value
    assert body["error"]["request_id"] == "pydantic-500"
    assert "WeatherForecastPoint" not in resp.text


# ---------------------------------------------------------------------------
# 4. NaN, Infinity, Date Range, Blank Strings, Supply & Numeric Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("/api/weather/forecast", {"latitude": "nan", "longitude": 79.13}),
        ("/api/weather/forecast", {"latitude": 10.78, "longitude": "inf"}),
        ("/api/weather/forecast", {"latitude": 10.78, "longitude": 79.13, "state_id": "   "}),
        ("/api/weather/historical", {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-06-05", "end_date": "2024-06-01"}),
        ("/api/soil/profile", {"latitude": "-inf", "longitude": 79.13}),
        ("/api/soil/profile", {"latitude": 10.78, "longitude": 79.13, "district_id": "   "}),
        ("/api/water-balance", {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-06-01", "end_date": "2024-06-03", "elevation_m": "nan"}),
        ("/api/crop-water", {"latitude": 10.78, "longitude": 79.13, "crop_id": "   ", "start_date": "2024-06-01", "end_date": "2024-06-03"}),
        ("/api/soil-water-balance", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": "inf"}),
        ("/api/soil-water-balance", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "measured_vwc_m3_m3": 0.25, "measured_source_name": "   "}),
        ("/api/irrigation-recommendation", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": 10.0, "application_efficiency": "nan"}),
        ("/api/irrigation-recommendation", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": 10.0, "application_efficiency": 1.25}),
        ("/api/water-supply-assessment", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": 10.0, "available_volume_m3": -5.0}),
        ("/api/water-supply-assessment", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": 10.0, "irrigated_area_ha": "inf"}),
        ("/api/water-supply-assessment", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-03", "initial_depletion_mm": 10.0, "source_id": "   "}),
    ],
)
def test_validation_boundary_rejects_nan_inf_blank_and_invalid_ranges(
    client: TestClient,
    endpoint: str,
    params: Dict[str, Any],
) -> None:
    resp = client.get(endpoint, params=params)
    assert resp.status_code == 422
    assert resp.headers.get("X-Request-ID")
    body = resp.json()
    assert body["error"]["code"] == ErrorCode.VALIDATION_ERROR.value
    assert body["error"]["request_id"] == resp.headers["X-Request-ID"]
    assert isinstance(body["error"]["details"].get("validation_errors"), list)
    assert len(body["error"]["details"]["validation_errors"]) >= 1
    assert isinstance(body["detail"], list)


def test_boolean_inputs_rejected_at_query_schema_boundary() -> None:
    with pytest.raises(ValueError):
        WeatherForecastQuery(latitude=True, longitude=79.13)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        WeatherForecastQuery(latitude=10.78, longitude=79.13, forecast_days=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Request ID Generation, Sanitization, Log Correlation & Async Isolation
# ---------------------------------------------------------------------------


def test_request_id_generation_sanitization_and_log_correlation(client: TestClient, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="agrishield.api.errors"):
        resp_auto = client.get("/api/health")
        assert resp_auto.status_code == 200
        auto_id = resp_auto.headers.get("X-Request-ID")
        assert auto_id is not None and len(auto_id) == 32

        # Unsafe header value is ignored and replaced with a fresh generated ID
        resp_unsafe = client.get(
            "/api/weather/forecast",
            params={"latitude": 200.0, "longitude": 79.0},
            headers={"X-Request-ID": "bad header with <script>"},
        )
        assert resp_unsafe.status_code == 422
        safe_id = resp_unsafe.headers.get("X-Request-ID")
        assert safe_id and safe_id != "bad header with <script>"
        assert resp_unsafe.json()["error"]["request_id"] == safe_id

        # Valid caller header is preserved and stamped into log records
        custom_id = "agri-req_2026-001"
        resp_valid = client.get(
            "/api/weather/forecast",
            params={"latitude": 200.0, "longitude": 79.0},
            headers={"X-Request-ID": custom_id},
        )
        assert resp_valid.status_code == 422
        assert resp_valid.headers.get("X-Request-ID") == custom_id
        assert resp_valid.json()["error"]["request_id"] == custom_id

    assert any(getattr(rec, "request_id", None) == custom_id for rec in caplog.records)
    assert RequestIdLogFilter().filter(logging.LogRecord("t", logging.INFO, "", 1, "m", (), None))
    assert get_request_id() is None


def test_concurrent_requests_do_not_share_request_id_state() -> None:
    async def _run_concurrent() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            r1, r2 = await asyncio.gather(
                ac.get("/api/health", headers={"X-Request-ID": "req-concurrent-A"}),
                ac.get("/api/health", headers={"X-Request-ID": "req-concurrent-B"}),
            )
            assert r1.status_code == 200 and r1.headers.get("X-Request-ID") == "req-concurrent-A"
            assert r2.status_code == 200 and r2.headers.get("X-Request-ID") == "req-concurrent-B"

    asyncio.run(_run_concurrent())
    assert get_request_id() is None


# ---------------------------------------------------------------------------
# 6. Regression Smoke Across All 9 Endpoints (Response Compatibility)
# ---------------------------------------------------------------------------


def test_all_nine_endpoints_preserve_success_contracts_and_request_ids(client: TestClient) -> None:
    loc = _loc()
    future_ts = datetime.now(timezone.utc) + timedelta(days=1)
    hist_ts = datetime(2024, 6, 1, 0, 0, tzinfo=timezone.utc)

    class _StubWeatherService:
        async def get_forecast(self, **kwargs):
            series = WeatherForecastSeries(
                series_id="fc-1",
                generated_at=datetime.now(timezone.utc),
                location=loc,
                points=[
                    WeatherForecastPoint(
                        forecast_generated_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                        forecast_target_time=future_ts,
                        lead_time_hours=24,
                        location=loc,
                        temp_min_c=25.0,
                        temp_max_c=33.0,
                        expected_rainfall_mm=2.0,
                        source=_prov(DataSourceType.FORECAST, "Open-Meteo"),
                    )
                ],
                source=_prov(DataSourceType.FORECAST, "Open-Meteo"),
            )
            return IngestionResult(data=series, metadata=series.source, fetched_at=datetime.now(timezone.utc), duration_ms=5.0)

        async def get_historical_weather(self, **kwargs):
            return HistoricalWeatherSeries(
                series_id="hist-1",
                dataset="era5",
                granularity="daily",
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                location=loc,
                points=[
                    HistoricalWeatherPoint(
                        timestamp=hist_ts,
                        location=loc,
                        temp_min_c=24.0,
                        temp_max_c=32.0,
                        rainfall_mm=5.0,
                        source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
                    )
                ],
                source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
            )

    class _StubSoilService:
        async def get_soil_profile(self, **kwargs):
            iv = SoilDepthInterval(label="0-5cm", top_depth_cm=0.0, bottom_depth_cm=5.0)
            return ModelledSoilProfile(
                profile_id="sg-1",
                location=loc,
                depth_summaries=[
                    SoilDepthProfileSummary(
                        depth=iv,
                        clay_pct=25.0,
                        sand_pct=45.0,
                        silt_pct=30.0,
                        organic_carbon_g_kg=12.0,
                        bulk_density_kg_dm3=1.35,
                    )
                ],
                layers=[
                    SoilPropertyLayer(
                        property_code="clay",
                        property_name="Clay",
                        mapped_unit="g/kg",
                        unit="%",
                        conversion_factor=10.0,
                        depths=[
                            SoilPropertyDepthObservation(
                                depth=iv,
                                values=SoilStatisticSet(mean=25.0),
                                raw_values=SoilStatisticSet(mean=250.0),
                                mapped_unit="g/kg",
                                unit="%",
                                conversion_factor=10.0,
                            )
                        ],
                    )
                ],
                source=_prov(DataSourceType.MODELLED, "ISRIC SoilGrids"),
            )

    class _StubWaterBalanceService:
        async def get_water_balance(self, **kwargs):
            return PeriodWaterBalance(
                assessment_id="wb-1",
                location=loc,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                total_days=1,
                valid_days=1,
                missing_days=0,
                completeness_pct=100.0,
                is_complete=True,
                total_rainfall_mm=5.0,
                total_et0_mm=4.2,
                cumulative_balance_mm=0.8,
                daily_records=[
                    DailyRainfallBalance(
                        date=date(2024, 6, 1),
                        rainfall_mm=5.0,
                        et0_mm=4.2,
                        rainfall_minus_et0_mm=0.8,
                        status=WaterBalanceCalculationStatus.VALID,
                    )
                ],
                source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
            )

    class _StubCropWaterService:
        async def get_crop_water(self, **kwargs):
            profile = get_crop_profile("maize")
            assert profile is not None
            w_meta = _prov(DataSourceType.REANALYSIS, "Open-Meteo")
            return PeriodCropWaterSummary(
                crop_id="maize",
                crop_name=profile.crop_name,
                location=loc,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                planting_date=date(2024, 5, 1),
                crop_profile=profile,
                daily_records=[
                    DailyCropEvapotranspiration(
                        date=date(2024, 6, 1),
                        crop_id="maize",
                        growth_stage=Fao56GrowthStage.INITIAL,
                        et0_mm=4.2,
                        kc_value=profile.kc_ini,
                        etc_mm=4.2 * profile.kc_ini,
                        rainfall_mm=5.0,
                        status=CropWaterCalculationStatus.VALID,
                        kc_details=DailyCropCoefficient(
                            date=date(2024, 6, 1),
                            crop_id="maize",
                            growth_stage=Fao56GrowthStage.INITIAL,
                            day_of_season=1,
                            kc_value=profile.kc_ini,
                            determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
                            status=CropWaterCalculationStatus.VALID,
                        ),
                        weather_source=w_meta,
                        kc_source=profile.source,
                    )
                ],
                total_et0_mm=4.2,
                total_etc_mm=4.2 * profile.kc_ini,
                valid_days=1,
                unavailable_days=0,
                completeness_pct=100.0,
                completeness_flag="COMPLETE",
                kc_source=profile.source,
                weather_source=w_meta,
                calculated_at=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc),
            )

    class _StubSoilWaterService:
        async def get_soil_water_balance(self, **kwargs):
            return PeriodSoilWaterSummary(
                crop_id="maize",
                crop_name="Maize (Grain)",
                location=loc,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                planting_date=date(2024, 5, 1),
                initial_depletion_mm=15.0,
                final_depletion_mm=14.8,
                initial_condition=InitialSoilWaterCondition(
                    source_type=InitialConditionSourceType.USER_INITIAL_DEPLETION,
                    initial_depletion_mm=15.0,
                    description="User supplied",
                    provenance=_prov(DataSourceType.ESTIMATED, "User"),
                ),
                daily_records=[
                    DailySoilWaterBalance(
                        date=date(2024, 6, 1),
                        crop_id="maize",
                        rooting_depth_m=0.8,
                        taw_mm=100.0,
                        raw_mm=55.0,
                        depletion_fraction_p=0.55,
                        rainfall_mm=5.0,
                        effective_rainfall_mm=5.0,
                        runoff_mm=0.0,
                        runoff_modelled=False,
                        deep_percolation_mm=0.0,
                        capillary_rise_mm=0.0,
                        capillary_rise_modelled=False,
                        potential_etc_mm=4.8,
                        effective_etc_mm=4.8,
                        unmet_atmospheric_etc_mm=0.0,
                        starting_depletion_mm=15.0,
                        ending_depletion_mm=14.8,
                        remaining_available_water_mm=85.2,
                        stress_threshold_status=SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED,
                        status=SoilWaterCalculationStatus.VALID,
                    )
                ],
                valid_days=1,
                missing_days=0,
                completeness_pct=100.0,
                completeness_flag="COMPLETE",
                soil_source=_prov(DataSourceType.MODELLED, "ISRIC SoilGrids"),
                weather_source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
                calculated_at=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc),
            )

    class _StubIrrigationService:
        async def get_irrigation_recommendation(self, **kwargs):
            return IrrigationRecommendationResponse(
                crop_id="maize",
                crop_name="Maize (Grain)",
                location=loc,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                planting_date=date(2024, 5, 1),
                trigger_assessment=IrrigationTriggerAssessment(
                    date=date(2024, 6, 1),
                    crop_id="maize",
                    status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
                    reason="Depletion below RAW",
                ),
                immediate_requirement=IrrigationRequirement(
                    date=date(2024, 6, 1),
                    crop_id="maize",
                    status=IrrigationCalculationStatus.VALID,
                    gross_status=IrrigationCalculationStatus.UNAVAILABLE,
                    net_irrigation_mm=0.0,
                    gross_irrigation_mm=None,
                    provenance=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
                ),
                efficiency=IrrigationEfficiency(
                    source_type=IrrigationEfficiencySource.UNAVAILABLE,
                    status=IrrigationCalculationStatus.UNAVAILABLE,
                    status_reason="No efficiency provided",
                ),
                schedule=IrrigationSchedule(
                    start_date=date(2024, 6, 1),
                    end_date=date(2024, 6, 1),
                    potential_irrigation_dates=[],
                    trigger_threshold_description="RAW",
                    daily_records=[
                        DailyIrrigationSchedulePoint(
                            date=date(2024, 6, 1),
                            crop_id="maize",
                            rooting_depth_m=0.8,
                            taw_mm=100.0,
                            raw_mm=55.0,
                            rainfall_mm=5.0,
                            rainfall_source_type=DataSourceType.REANALYSIS,
                            effective_rainfall_mm=5.0,
                            potential_etc_mm=4.8,
                            starting_depletion_mm=15.0,
                            pre_irrigation_depletion_mm=14.8,
                            trigger_status=IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER,
                            irrigation_event_planned=False,
                            simulated_net_irrigation_mm=0.0,
                            simulated_gross_irrigation_mm=None,
                            simulated_application_loss_mm=None,
                            ending_depletion_mm=14.8,
                            remaining_available_water_mm=85.2,
                            status=IrrigationCalculationStatus.VALID,
                        )
                    ],
                    total_net_irrigation_mm=0.0,
                    total_gross_irrigation_mm=None,
                    valid_days=1,
                    missing_days=0,
                    completeness_pct=100.0,
                    completeness_flag="COMPLETE",
                ),
                soil_source=_prov(DataSourceType.MODELLED, "ISRIC SoilGrids"),
                weather_source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
                calculated_at=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc),
                completeness_pct=100.0,
                completeness_flag="COMPLETE",
            )

    class _StubWaterSupplyService:
        async def assess_water_supply(self, **kwargs):
            return WaterSupplyAssessment(
                crop_id="maize",
                crop_name="Maize (Grain)",
                location=loc,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 1),
                planting_date=date(2024, 5, 1),
                demand=WaterDemand(
                    crop_id="maize",
                    start_date=date(2024, 6, 1),
                    end_date=date(2024, 6, 1),
                    status_reason="Missing area",
                ),
                deficit=WaterDeficit(
                    status=WaterAvailabilityStatus.UNAVAILABLE,
                    status_reason="No water supply sources supplied",
                ),
                completeness_pct=100.0,
                completeness_flag="COMPLETE",
                weather_source=_prov(DataSourceType.REANALYSIS, "Open-Meteo"),
                calculated_at=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc),
            )

    app.dependency_overrides[get_weather_service] = lambda: _StubWeatherService()
    app.dependency_overrides[get_soil_service] = lambda: _StubSoilService()
    app.dependency_overrides[get_water_balance_service] = lambda: _StubWaterBalanceService()
    app.dependency_overrides[get_crop_water_service] = lambda: _StubCropWaterService()
    app.dependency_overrides[get_soil_water_service] = lambda: _StubSoilWaterService()
    app.dependency_overrides[get_irrigation_service] = lambda: _StubIrrigationService()
    app.dependency_overrides[get_water_supply_service] = lambda: _StubWaterSupplyService()

    calls = [
        ("/api/health", {}, "status"),
        ("/api/weather/forecast", {"latitude": 10.78, "longitude": 79.13}, "series_id"),
        ("/api/weather/historical", {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-06-01", "end_date": "2024-06-01"}, "series_id"),
        ("/api/soil/profile", {"latitude": 10.78, "longitude": 79.13}, "profile_id"),
        ("/api/water-balance", {"latitude": 10.78, "longitude": 79.13, "start_date": "2024-06-01", "end_date": "2024-06-01"}, "assessment_id"),
        ("/api/crop-water", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-01"}, "crop_id"),
        ("/api/soil-water-balance", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-01", "initial_depletion_mm": 15.0}, "crop_id"),
        ("/api/irrigation-recommendation", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-01", "initial_depletion_mm": 15.0}, "trigger_assessment"),
        ("/api/water-supply-assessment", {"latitude": 10.78, "longitude": 79.13, "crop_id": "maize", "start_date": "2024-06-01", "end_date": "2024-06-01", "initial_depletion_mm": 15.0}, "deficit"),
    ]

    for idx, (path, params, key) in enumerate(calls):
        rid = f"smoke-req-{idx}"
        resp = client.get(path, params=params, headers={"X-Request-ID": rid})
        assert resp.status_code == 200, f"{path} returned {resp.status_code}: {resp.text}"
        assert resp.headers.get("X-Request-ID") == rid
        assert key in resp.json()
