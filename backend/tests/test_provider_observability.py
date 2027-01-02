"""Deterministic tests for provider observability, structured logging, health diagnostics, and API."""

import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings
from app.core.http_pool import get_shared_http_client
from app.core.request_context import configure_request_logging, reset_request_id, set_request_id
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ResponseSizeLimitError,
)
from app.ingestion.observability import ProviderHealthStatus, ProviderMetricsRegistry
from app.ingestion.providers.soil import SoilDepthCode, SoilGridsParameters, SoilGridsProvider, SoilPropertyCode
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.ingestion.response_cache import BoundedResponseCache
from app.main import app
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference


class _ManualClock:
    def __init__(self, start_utc: datetime) -> None:
        self.utc = start_utc

    def now(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.utc = self.utc + timedelta(seconds=seconds)


def _sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


def _forecast_payload() -> Dict[str, Any]:
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    return {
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
            "temperature_2m_max": [32.0],
            "precipitation_sum": [1.0],
        },
    }


def _era5_payload(dates: List[str], *, partial_var: bool = False) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_max": [33.0 for _ in range(n)],
        "temperature_2m_min": [23.0 for _ in range(n)],
        "precipitation_sum": [0.5 for _ in range(n)],
        "precipitation_hours": [1.0 for _ in range(n)],
        "wind_speed_10m_max": [14.0 for _ in range(n)],
        "wind_speed_10m_mean": [9.0 for _ in range(n)],
        "relative_humidity_2m_mean": [70.0 for _ in range(n)],
        "relative_humidity_2m_min": [50.0 for _ in range(n)],
        "relative_humidity_2m_max": [90.0 for _ in range(n)],
    }
    units: Dict[str, str] = {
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
    if not partial_var:
        daily["shortwave_radiation_sum"] = [20.0 for _ in range(n)]
        units["shortwave_radiation_sum"] = "MJ/m²"
    return {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "daily_units": units,
        "daily": daily,
    }


def _soilgrids_payload() -> Dict[str, Any]:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [79.1378, 10.7867]},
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
                            "values": {"mean": 66},
                        }
                    ],
                }
            ]
        },
    }


# ---------------------------------------------------------------------------
# 1. Health-State Transitions, Unused Startup State, & Staleness Tests
# ---------------------------------------------------------------------------


def test_health_state_unused_healthy_degraded_unavailable_and_stale_transitions() -> None:
    t0 = datetime(2027, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(t0)
    registry = ProviderMetricsRegistry(
        utc_now=clock.now,
        observation_window_seconds=600.0,  # 10 min active window
        stale_after_seconds=1800.0,  # 30 min staleness threshold
    )

    # 1. Startup with zero observed operations -> MUST be UNKNOWN, never HEALTHY
    snap0 = registry.snapshot_provider("open_meteo_forecast")
    assert snap0.health_status == ProviderHealthStatus.UNKNOWN
    assert snap0.operations_total == 0
    assert snap0.last_success_at is None
    assert snap0.last_failure_at is None

    # 2. Clean success -> HEALTHY
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=42.0,
        success=True,
    )
    snap1 = registry.snapshot_provider("open_meteo_forecast")
    assert snap1.health_status == ProviderHealthStatus.HEALTHY
    assert snap1.operations_succeeded == 1
    assert snap1.last_success_at == t0

    # 3. Single transient failure following recent success -> DEGRADED
    clock.advance(60.0)
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=105.0,
        success=False,
        error=ProviderTimeoutError("timed out", provider_name="Open-Meteo"),
    )
    snap2 = registry.snapshot_provider("open_meteo_forecast")
    assert snap2.health_status == ProviderHealthStatus.DEGRADED
    assert snap2.last_error_category == "PROVIDER_TIMEOUT"

    # 4. Sustained failures (>=3 consecutive) -> UNAVAILABLE
    clock.advance(30.0)
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=100.0,
        success=False,
        error=ProviderTimeoutError("timed out", provider_name="Open-Meteo"),
    )
    clock.advance(30.0)
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=100.0,
        success=False,
        error=ProviderTimeoutError("timed out", provider_name="Open-Meteo"),
    )
    snap3 = registry.snapshot_provider("open_meteo_forecast")
    assert snap3.health_status == ProviderHealthStatus.UNAVAILABLE
    assert snap3.recent_failure_count == 3

    # 5. Recovery call after errors -> still DEGRADED while failures remain inside 10m window
    clock.advance(60.0)
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=35.0,
        success=True,
    )
    assert registry.snapshot_provider("open_meteo_forecast").health_status == ProviderHealthStatus.DEGRADED

    # 6. Once prior failures age out (>600s) and new clean success occurs -> HEALTHY
    clock.advance(700.0)
    registry.record_operation_outcome(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo",
        source_type=snap0.source_type,
        operation_name="ingest",
        duration_ms=30.0,
        success=True,
    )
    snap_recovered = registry.snapshot_provider("open_meteo_forecast")
    assert snap_recovered.health_status == ProviderHealthStatus.HEALTHY
    assert snap_recovered.recent_failure_count == 0

    # 7. Advance past staleness threshold (>1800s without activity) -> UNKNOWN
    clock.advance(1900.0)
    snap_stale = registry.snapshot_provider("open_meteo_forecast")
    assert snap_stale.health_status == ProviderHealthStatus.UNKNOWN
    assert "staleness threshold" in snap_stale.status_reasons[0]


# ---------------------------------------------------------------------------
# 2. Metrics Accounting: Retries vs Operations, Cache, Timeouts, 429, Size Limit
# ---------------------------------------------------------------------------


def test_metrics_separate_retries_from_logical_operations_and_track_errors() -> None:
    loc = _sample_location()
    clock = _ManualClock(datetime(2027, 1, 2, 11, 0, 0, tzinfo=timezone.utc))
    metrics = ProviderMetricsRegistry(utc_now=clock.now)
    cache = BoundedResponseCache(max_entries=16, utc_now=clock.now)
    cfg = Settings(
        HTTP_RETRY_MAX_ATTEMPTS=3,
        HTTP_RETRY_BACKOFF_BASE_SECONDS=0.0,
        HTTP_RETRY_BACKOFF_MAX_SECONDS=1.0,
        HTTP_RETRY_JITTER_FACTOR=0.0,
        HTTP_MAX_RESPONSE_BYTES=1024,
    )

    # Scenario A: 429 -> 503 -> 200 recovery (1 logical op, 3 attempts, 2 retries) + cache hit
    fc_calls = 0

    def fc_handler(req: httpx.Request) -> httpx.Response:
        nonlocal fc_calls
        fc_calls += 1
        if fc_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"reason": "slow"})
        if fc_calls == 2:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json=_forecast_payload())

    om = OpenMeteoForecastProvider(
        transport=httpx.MockTransport(fc_handler),
        app_settings=cfg,
        response_cache=cache,
        metrics_registry=metrics,
    )

    async def _run_fc() -> None:
        p = OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)
        await om.ingest(p)
        await om.ingest(p)  # Cache hit

    asyncio.run(_run_fc())
    fc_snap = metrics.snapshot_provider("open_meteo_forecast")
    assert fc_snap.operations_total == 2
    assert fc_snap.operations_succeeded == 2
    assert fc_snap.operations_failed == 0
    assert fc_snap.http_requests_total == 1
    assert fc_snap.http_attempts_total == 3
    assert fc_snap.retry_attempts_total == 2
    assert fc_snap.rate_limit_429_total == 1
    assert fc_snap.retryable_http_errors_total == 1
    assert fc_snap.cache_misses_total == 1
    assert fc_snap.cache_hits_total == 1
    assert fc_snap.health_status == ProviderHealthStatus.DEGRADED  # Due to recent retries/429

    # Scenario B: Exhausted timeouts on SoilGrids -> timeout_errors_total & retry_exhausted_total
    sg_timeout = SoilGridsProvider(
        transport=httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=req))
        ),
        app_settings=cfg,
        metrics_registry=metrics,
    )
    with pytest.raises(ProviderTimeoutError):
        asyncio.run(
            sg_timeout.ingest(
                SoilGridsParameters(
                    location=loc,
                    properties=[SoilPropertyCode.PH_H2O],
                    depths=[SoilDepthCode.D0_5],
                )
            )
        )
    sg_snap = metrics.snapshot_provider("soilgrids")
    assert sg_snap.operations_total == 1
    assert sg_snap.operations_failed == 1
    assert sg_snap.timeout_errors_total >= 1
    assert sg_snap.retry_exhausted_total == 1
    assert sg_snap.health_status == ProviderHealthStatus.UNAVAILABLE
    assert sg_snap.last_error_category == "PROVIDER_TIMEOUT"

    # Scenario C: Response-size rejection tracked without poisoning cache
    oversized = b'{"pad":"' + (b"x" * 2048) + b'"}'
    sg_size = SoilGridsProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"Content-Type": "application/json"}, content=oversized)
        ),
        app_settings=cfg,
        metrics_registry=metrics,
    )
    with pytest.raises(ResponseSizeLimitError):
        asyncio.run(
            sg_size.ingest(
                SoilGridsParameters(
                    location=loc,
                    properties=[SoilPropertyCode.PH_H2O],
                    depths=[SoilDepthCode.D0_5],
                )
            )
        )
    sg_snap2 = metrics.snapshot_provider("soilgrids")
    assert sg_snap2.response_size_rejections_total == 1
    assert sg_snap2.last_error_category == "RESPONSE_SIZE_LIMIT"


def test_concurrent_provider_access_and_era5_chunk_completeness_metrics() -> None:
    loc = _sample_location()
    metrics = ProviderMetricsRegistry()
    cfg = Settings(ERA5_CHUNK_DAYS=2, ERA5_MAX_RANGE_DAYS=20)

    def router(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "archive-api" in url:
            s = req.url.params["start_date"]
            if s == "2024-01-01":
                return httpx.Response(200, json=_era5_payload(["2024-01-01", "2024-01-02"]))
            # Chunk 2 missing 2024-01-04 + radiation omitted -> PARTIAL
            return httpx.Response(200, json=_era5_payload(["2024-01-03"], partial_var=True))
        if "soilgrids" in url:
            return httpx.Response(200, json=_soilgrids_payload())
        return httpx.Response(200, json=_forecast_payload())

    transport = httpx.MockTransport(router)
    om = OpenMeteoForecastProvider(transport=transport, app_settings=cfg, metrics_registry=metrics)
    era5 = Era5HistoricalWeatherProvider(transport=transport, app_settings=cfg, metrics_registry=metrics)
    sg = SoilGridsProvider(transport=transport, app_settings=cfg, metrics_registry=metrics)

    async def _run_concurrent() -> None:
        await asyncio.gather(
            om.ingest(OpenMeteoForecastParameters(location=loc, forecast_days=1)),
            om.ingest(OpenMeteoForecastParameters(location=loc, forecast_days=2)),
            era5.ingest(
                Era5Parameters(
                    location=loc,
                    start_date=date(2024, 1, 1),
                    end_date=date(2024, 1, 4),
                )
            ),
            sg.ingest(
                SoilGridsParameters(
                    location=loc,
                    properties=[SoilPropertyCode.PH_H2O],
                    depths=[SoilDepthCode.D0_5],
                )
            ),
        )

    asyncio.run(_run_concurrent())

    om_snap = metrics.snapshot_provider("open_meteo_forecast")
    era_snap = metrics.snapshot_provider("open_meteo_era5")
    sg_snap = metrics.snapshot_provider("soilgrids")

    assert om_snap.operations_total == 2 and om_snap.operations_succeeded == 2
    assert era_snap.operations_total == 1 and era_snap.operations_succeeded == 1
    assert era_snap.era5_chunks_total == 2
    assert era_snap.era5_chunks_succeeded == 2
    assert era_snap.era5_partial_series_total == 1
    assert era_snap.era5_last_completeness_status == "PARTIAL"
    assert any("PARTIAL" in w for w in era_snap.warnings)
    assert sg_snap.operations_total == 1 and sg_snap.health_status == ProviderHealthStatus.HEALTHY


# ---------------------------------------------------------------------------
# 3. Structured Logging, Request ID Propagation, & Sensitive Data Redaction
# ---------------------------------------------------------------------------


def test_structured_logging_request_id_and_secret_redaction(caplog: pytest.LogCaptureFixture) -> None:
    configure_request_logging("agrishield", level=logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="agrishield.provider")

    loc = _sample_location()
    metrics = ProviderMetricsRegistry()
    secret_url_token = "SUPER_SECRET_TOKEN_XYZ_999"

    def fail_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"https://example.org?api_key={secret_url_token}", request=req)

    om = OpenMeteoForecastProvider(
        transport=httpx.MockTransport(_ if False else (lambda r: httpx.Response(200, json=_forecast_payload()))),
        metrics_registry=metrics,
    )
    sg_fail = SoilGridsProvider(
        transport=httpx.MockTransport(fail_handler),
        app_settings=Settings(HTTP_RETRY_MAX_ATTEMPTS=1),
        metrics_registry=metrics,
    )

    token = set_request_id("diag-trace-007")
    try:
        async def _run() -> None:
            p = OpenMeteoForecastParameters(location=loc, forecast_days=2)
            await om.ingest(p)  # Miss -> INFO
            await om.ingest(p)  # Cache hit -> DEBUG
            with pytest.raises(Exception):
                await sg_fail.ingest(
                    SoilGridsParameters(
                        location=loc,
                        properties=[SoilPropertyCode.PH_H2O],
                        depths=[SoilDepthCode.D0_5],
                    )
                )

        asyncio.run(_run())
    finally:
        reset_request_id(token)

    provider_records = [r for r in caplog.records if r.name == "agrishield.provider"]
    assert len(provider_records) == 3

    miss_rec, hit_rec, fail_rec = provider_records
    assert miss_rec.levelno == logging.INFO
    assert hit_rec.levelno == logging.DEBUG
    assert fail_rec.levelno == logging.WARNING

    for rec in provider_records:
        assert getattr(rec, "request_id", None) == "diag-trace-007"
        assert "provider=" in rec.message
        assert "operation=ingest" in rec.message
        assert "duration_ms=" in rec.message
        assert secret_url_token not in rec.message
        assert "api_key=" not in rec.message

    assert "cache_status=miss" in miss_rec.message
    assert "cache_status=hit" in hit_rec.message
    assert "error_category=PROVIDER_UNAVAILABLE" in fail_rec.message


# ---------------------------------------------------------------------------
# 4. Read-Only Diagnostics Endpoint (/api/diagnostics/providers) Tests
# ---------------------------------------------------------------------------


def test_diagnostics_endpoint_zero_external_calls_and_end_to_end_telemetry() -> None:
    calls = {"forecast": 0, "era5": 0, "soil": 0}

    def router(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "archive-api" in url:
            calls["era5"] += 1
            return httpx.Response(200, json=_era5_payload(["2024-06-01", "2024-06-02"]))
        if "soilgrids" in url:
            calls["soil"] += 1
            return httpx.Response(200, json=_soilgrids_payload())
        calls["forecast"] += 1
        return httpx.Response(200, json=_forecast_payload())

    with TestClient(app) as client:
        # 1. Cold start: diagnostics endpoint reports UNKNOWN & makes ZERO external HTTP calls
        diag_cold = client.get("/api/diagnostics/providers")
        assert diag_cold.status_code == 200
        cold_body = diag_cold.json()
        assert cold_body["overall_status"] == "UNKNOWN"
        assert len(cold_body["providers"]) == 3
        assert all(p["health_status"] == "UNKNOWN" for p in cold_body["providers"])
        assert calls == {"forecast": 0, "era5": 0, "soil": 0}

        # 2. Execute real route traffic through pooled client, cache, and metrics registries
        from app.ingestion.http_client import create_shared_http_client

        pooled_mock = create_shared_http_client(transport=httpx.MockTransport(router))
        app.dependency_overrides[get_shared_http_client] = lambda: pooled_mock
        try:
            r_fc1 = client.get("/api/weather/forecast", params={"latitude": 10.7867, "longitude": 79.1378})
            r_fc2 = client.get("/api/weather/forecast", params={"latitude": 10.7867, "longitude": 79.1378})
            r_era = client.get(
                "/api/weather/historical",
                params={
                    "latitude": 10.7867,
                    "longitude": 79.1378,
                    "start_date": "2024-06-01",
                    "end_date": "2024-06-02",
                },
            )
            assert r_fc1.status_code == 200 and r_fc2.status_code == 200
            assert r_era.status_code == 200
            assert calls == {"forecast": 1, "era5": 1, "soil": 0}

            # 3. Diagnostics reflects observed traffic & cache hits without touching external transport
            before_calls = dict(calls)
            diag_after = client.get("/api/diagnostics/providers")
            assert diag_after.status_code == 200
            assert calls == before_calls  # Zero network requests triggered by diagnostics

            body = diag_after.json()
            assert body["overall_status"] == "HEALTHY"
            by_key = {p["provider_key"]: p for p in body["providers"]}

            fc_rep = by_key["open_meteo_forecast"]
            assert fc_rep["health_status"] == "HEALTHY"
            assert fc_rep["operations_total"] == 2
            assert fc_rep["operations_succeeded"] == 2
            assert fc_rep["http_requests_total"] == 1
            assert fc_rep["http_attempts_total"] == 1
            assert fc_rep["cache_stats"]["hits"] == 1
            assert fc_rep["cache_stats"]["misses"] == 1
            assert fc_rep["latency_ms"]["sample_count"] == 2
            assert fc_rep["era5_diagnostics"] is None

            era_rep = by_key["open_meteo_era5"]
            assert era_rep["health_status"] == "HEALTHY"
            assert era_rep["era5_diagnostics"]["chunks_total"] == 1
            assert era_rep["era5_diagnostics"]["complete_series_total"] == 1
            assert era_rep["era5_diagnostics"]["last_completeness_status"] == "COMPLETE"

            soil_rep = by_key["soilgrids"]
            assert soil_rep["health_status"] == "UNKNOWN"
            assert soil_rep["operations_total"] == 0
        finally:
            app.dependency_overrides.clear()
            asyncio.run(pooled_mock.aclose())
