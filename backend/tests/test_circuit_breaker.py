"""Deterministic tests for per-provider circuit breaker state machine, HTTP/cache integration, and diagnostics."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.http_pool import get_shared_http_client
from app.ingestion.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitState,
    ProviderCircuitBreakerRegistry,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderCircuitOpenError,
    ProviderConnectionError,
    ProviderTimeoutError,
)
from app.ingestion.http_client import SharedHttpClient, create_shared_http_client
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.providers.soil import SoilDepthCode, SoilGridsParameters, SoilGridsProvider, SoilPropertyCode
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.ingestion.response_cache import BoundedResponseCache
from app.ingestion.retry import RetryPolicy
from app.main import app
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference


class _ManualClocks:
    """Deterministic paired monotonic + UTC wall clocks."""

    def __init__(self, start_utc: datetime) -> None:
        self.mono_s: float = 100.0
        self.utc: datetime = start_utc

    def mono(self) -> float:
        return self.mono_s

    def now_utc(self) -> datetime:
        return self.utc

    def advance_mono(self, seconds: float) -> None:
        self.mono_s += seconds

    def advance_both(self, seconds: float) -> None:
        self.mono_s += seconds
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
# 1. Configuration Validation Tests
# ---------------------------------------------------------------------------


def test_circuit_breaker_config_settings_and_validation() -> None:
    defaults = Settings()
    assert defaults.PROVIDER_CIRCUIT_BREAKER_ENABLED is True
    assert defaults.PROVIDER_CIRCUIT_FAILURE_THRESHOLD == 5
    assert defaults.PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS == 30.0
    assert defaults.PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS == 1

    custom = Settings(
        PROVIDER_CIRCUIT_BREAKER_ENABLED=False,
        PROVIDER_CIRCUIT_FAILURE_THRESHOLD=3,
        PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS=12.5,
        PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS=2,
    )
    cfg = CircuitBreakerConfig.from_settings(custom)
    assert cfg.enabled is False
    assert cfg.failure_threshold == 3
    assert cfg.recovery_timeout_seconds == 12.5
    assert cfg.half_open_max_calls == 2

    # Reject booleans for numeric settings, zero/negative values, and NaN/Inf
    for bad_kwargs in (
        {"PROVIDER_CIRCUIT_FAILURE_THRESHOLD": True},
        {"PROVIDER_CIRCUIT_FAILURE_THRESHOLD": 0},
        {"PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS": False},
        {"PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS": 0.0},
        {"PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS": -5.0},
        {"PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS": float("nan")},
        {"PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS": float("inf")},
        {"PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS": True},
        {"PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS": 0},
    ):
        with pytest.raises(ValidationError):
            Settings(**bad_kwargs)


# ---------------------------------------------------------------------------
# 2. Core State Machine: CLOSED -> OPEN -> HALF_OPEN -> CLOSED / OPEN
# ---------------------------------------------------------------------------


def test_state_machine_open_cooldown_monotonic_half_open_and_recovery() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc))
    cb = CircuitBreaker(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo Forecast",
        config=CircuitBreakerConfig(
            enabled=True,
            failure_threshold=2,
            recovery_timeout_seconds=15.0,
            half_open_max_calls=1,
        ),
        mono_clock=clocks.mono,
        utc_now=clocks.now_utc,
    )

    assert cb.state == CircuitState.CLOSED
    p1 = cb.before_call()
    cb.record_success(p1)
    assert cb.state == CircuitState.CLOSED

    # 2 consecutive countable failures trip CLOSED -> OPEN
    for _ in range(2):
        p = cb.before_call()
        cb.record_failure(p, ProviderTimeoutError("timeout", provider_name="Open-Meteo"))

    assert cb.state == CircuitState.OPEN
    snap_open = cb.snapshot()
    assert snap_open.total_opens == 1
    assert snap_open.recovery_eligible is False

    # Rejected immediately while OPEN
    with pytest.raises(ProviderCircuitOpenError) as open_exc:
        cb.before_call()
    assert open_exc.value.retry_after_seconds == pytest.approx(15.0)
    assert cb.snapshot().rejected_while_open_total == 1

    # Wall-clock jump backward/forward must NOT affect monotonic recovery cooldown
    clocks.utc = clocks.utc + timedelta(hours=5)
    with pytest.raises(ProviderCircuitOpenError):
        cb.before_call()

    # Advance monotonic clock past 15.0s -> OPEN -> HALF_OPEN on next admission
    clocks.advance_mono(15.0)
    assert cb.snapshot().recovery_eligible is True
    trial_permit = cb.before_call()
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.snapshot().total_half_open_transitions == 1

    # Second concurrent call exceeds half_open_max_calls=1 and rejects
    with pytest.raises(ProviderCircuitOpenError):
        cb.before_call()

    # Failed trial reopens HALF_OPEN -> OPEN immediately
    cb.record_failure(trial_permit, ProviderConnectionError("still down", provider_name="Open-Meteo"))
    assert cb.state == CircuitState.OPEN
    assert cb.snapshot().total_opens == 2

    # Advance cooldown again, succeed on trial -> closes cleanly
    clocks.advance_mono(15.0)
    recovery_permit = cb.before_call()
    assert cb.state == CircuitState.HALF_OPEN
    cb.record_success(recovery_permit)
    snap_closed = cb.snapshot()
    assert snap_closed.state == CircuitState.CLOSED
    assert snap_closed.consecutive_failures == 0
    assert snap_closed.successful_recoveries_total == 1


def test_concurrent_half_open_trials_respect_max_calls_and_cancellation() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc))
    cb = CircuitBreaker(
        provider_key="soilgrids",
        provider_name="ISRIC SoilGrids v2.0",
        config=CircuitBreakerConfig(
            enabled=True,
            failure_threshold=1,
            recovery_timeout_seconds=10.0,
            half_open_max_calls=2,
        ),
        mono_clock=clocks.mono,
        utc_now=clocks.now_utc,
    )

    p = cb.before_call()
    cb.record_failure(p, ProviderTimeoutError("timeout", provider_name="ISRIC SoilGrids"))
    assert cb.state == CircuitState.OPEN

    clocks.advance_mono(10.5)
    started = asyncio.Event()
    release = asyncio.Event()
    upstream_hits = 0

    async def _run_concurrent_probes() -> List[str]:
        nonlocal upstream_hits

        async def _call(idx: int) -> str:
            nonlocal upstream_hits
            try:
                permit = cb.before_call()
            except ProviderCircuitOpenError:
                return f"rejected:{idx}"
            try:
                upstream_hits += 1
                started.set()
                await release.wait()
                cb.record_success(permit)
                return f"ok:{idx}"
            except asyncio.CancelledError:
                cb.record_cancelled(permit)
                raise

        tasks = [asyncio.create_task(_call(i)) for i in range(5)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Strictly at most 2 half-open trials entered while 3 were rejected
        assert upstream_hits == 2
        release.set()
        return await asyncio.gather(*tasks)

    outcomes = asyncio.run(_run_concurrent_probes())
    assert sum(1 for o in outcomes if o.startswith("ok:")) == 2
    assert sum(1 for o in outcomes if o.startswith("rejected:")) == 3
    assert cb.state == CircuitState.CLOSED

    # Cancellation during HALF_OPEN releases slot without tripping OPEN
    p_fail = cb.before_call()
    cb.record_failure(p_fail, ProviderTimeoutError("down", provider_name="ISRIC SoilGrids"))
    clocks.advance_mono(10.5)

    async def _run_cancel() -> None:
        gate = asyncio.Event()

        async def _cancelled_call() -> None:
            permit = cb.before_call()
            try:
                gate.set()
                await asyncio.Future()
            except asyncio.CancelledError:
                cb.record_cancelled(permit)
                raise

        t = asyncio.create_task(_cancelled_call())
        await gate.wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(_run_cancel())
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.snapshot().half_open_in_flight == 0
    assert cb.snapshot().total_opens == 2  # Cancellation did NOT trip breaker again


# ---------------------------------------------------------------------------
# 3. Retries, Validation Exclusion, Cache Isolation, Disabled Mode, Providers
# ---------------------------------------------------------------------------


def test_retries_count_once_per_logical_call_and_validation_never_trips() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc))
    cb = CircuitBreaker(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo Forecast",
        config=CircuitBreakerConfig(
            enabled=True,
            failure_threshold=2,
            recovery_timeout_seconds=20.0,
            half_open_max_calls=1,
        ),
        mono_clock=clocks.mono,
        utc_now=clocks.now_utc,
    )

    # 1. HTTP 503 x 3 attempts on ONE logical call increments failure count by 1 (NOT 3!)
    http_503_calls = 0

    def fail_503(req: httpx.Request) -> httpx.Response:
        nonlocal http_503_calls
        http_503_calls += 1
        return httpx.Response(503, text="Upstream busy")

    async def _no_sleep(_: float) -> None:
        return None

    client = SharedHttpClient(
        provider_name="Open-Meteo",
        cache_namespace="open_meteo_forecast",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-CB-Test",
        transport=httpx.MockTransport(fail_503),
        retry_policy=RetryPolicy(
            max_attempts=3,
            backoff_base_seconds=0.1,
            backoff_max_seconds=1.0,
            max_total_seconds=5.0,
            jitter_factor=0.0,
        ),
        sleep_fn=_no_sleep,
        circuit_breaker=cb,
    )

    with pytest.raises(DataExtractionError):
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))
    assert http_503_calls == 3
    assert cb.snapshot().consecutive_failures == 1
    assert cb.state == CircuitState.CLOSED

    # 2. Permanent HTTP 400 client error must NOT count toward failure threshold
    client_400 = SharedHttpClient(
        provider_name="Open-Meteo",
        cache_namespace="open_meteo_forecast",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-CB-Test",
        transport=httpx.MockTransport(lambda req: httpx.Response(400, json={"reason": "Bad parameter"})),
        circuit_breaker=cb,
    )
    for _ in range(5):
        with pytest.raises(DataExtractionError):
            asyncio.run(client_400.get_json("https://api.open-meteo.com/v1/forecast"))
    assert cb.snapshot().consecutive_failures == 1
    assert cb.state == CircuitState.CLOSED

    # 3. Missing coordinates locally rejected -> zero HTTP calls, zero failure increments
    om_bad_coords = OpenMeteoForecastProvider(circuit_breaker=cb)
    with pytest.raises(DataExtractionError):
        asyncio.run(
            om_bad_coords.ingest(
                OpenMeteoForecastParameters(
                    location=LocationReference(state_id="S1", district_id="D1"),
                )
            )
        )
    assert cb.snapshot().consecutive_failures == 1

    # 4. Second exhausted 503 logical call reaches threshold=2 -> OPEN
    with pytest.raises(DataExtractionError):
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))
    assert http_503_calls == 6
    assert cb.state == CircuitState.OPEN

    # Subsequent call blocked immediately without calling transport
    with pytest.raises(ProviderCircuitOpenError):
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))
    assert http_503_calls == 6


def test_cache_hits_do_not_close_open_breaker_and_expired_cache_respects_open() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)
    cb = CircuitBreaker(
        provider_key="open_meteo_forecast",
        provider_name="Open-Meteo Forecast",
        config=CircuitBreakerConfig(
            enabled=True,
            failure_threshold=1,
            recovery_timeout_seconds=60.0,
            half_open_max_calls=1,
        ),
        mono_clock=clocks.mono,
        utc_now=clocks.now_utc,
    )

    should_fail = False
    http_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        if should_fail:
            raise httpx.ConnectError("upstream down", request=req)
        return httpx.Response(200, json=_forecast_payload())

    client = SharedHttpClient(
        provider_name="Open-Meteo",
        cache_namespace="open_meteo_forecast",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-CB-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=RetryPolicy(max_attempts=1, backoff_base_seconds=0.0, backoff_max_seconds=1.0, jitter_factor=0.0),
        response_cache=cache,
        cache_ttl_seconds=30.0,
        circuit_breaker=cb,
    )

    async def _run() -> None:
        nonlocal should_fail
        # Populate cache key A
        await client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": "A"})
        assert http_calls == 1

        # Trip breaker OPEN using uncached key B
        should_fail = True
        with pytest.raises(ProviderConnectionError):
            await client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": "B"})
        assert cb.state == CircuitState.OPEN
        assert http_calls == 2

        # Serve valid unexpired cache hit for A -> must NOT close OPEN breaker!
        res_hit = await client.get_json_with_metadata("https://api.open-meteo.com/v1/forecast", params={"k": "A"})
        assert res_hit.cache_metadata.from_cache is True
        assert cb.state == CircuitState.OPEN
        assert cb.snapshot().successful_recoveries_total == 0
        assert http_calls == 2

        # Once key A expires (at 31s < 60s cooldown), expired miss MUST hit OPEN breaker & reject!
        clocks.advance_both(31.0)
        with pytest.raises(ProviderCircuitOpenError):
            await client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": "A"})
        assert http_calls == 2

    asyncio.run(_run())


def test_provider_isolation_and_disabled_breaker_mode() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc))
    loc = _sample_location()
    registry = ProviderCircuitBreakerRegistry(
        app_settings=Settings(
            PROVIDER_CIRCUIT_BREAKER_ENABLED=True,
            PROVIDER_CIRCUIT_FAILURE_THRESHOLD=2,
            PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS=30.0,
            PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS=1,
        ),
        mono_clock=clocks.mono,
        utc_now=clocks.now_utc,
    )

    def router(req: httpx.Request) -> httpx.Response:
        if "api.open-meteo.com" in str(req.url):
            raise httpx.ReadTimeout("forecast down", request=req)
        return httpx.Response(200, json=_soilgrids_payload())

    transport = httpx.MockTransport(router)
    cfg = Settings(HTTP_RETRY_MAX_ATTEMPTS=1, PROVIDER_CIRCUIT_FAILURE_THRESHOLD=2)

    om = OpenMeteoForecastProvider(transport=transport, app_settings=cfg, circuit_breaker=registry.forecast)
    sg = SoilGridsProvider(transport=transport, app_settings=cfg, circuit_breaker=registry.soilgrids)

    async def _run_isolated() -> None:
        p_fc = OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)
        for _ in range(2):
            with pytest.raises(ProviderTimeoutError):
                await om.ingest(p_fc)

        assert registry.forecast.state == CircuitState.OPEN
        assert registry.era5.state == CircuitState.CLOSED
        assert registry.soilgrids.state == CircuitState.CLOSED

        # SoilGrids remains completely unaffected while Forecast is OPEN
        soil_res = await sg.ingest(
            SoilGridsParameters(
                location=loc,
                properties=[SoilPropertyCode.PH_H2O],
                depths=[SoilDepthCode.D0_5],
            )
        )
        assert soil_res.data.depth_summaries[0].ph_h2o == pytest.approx(6.6)

        with pytest.raises(ProviderCircuitOpenError):
            await om.ingest(p_fc)

    asyncio.run(_run_isolated())

    # Disabled breaker permits all requests regardless of failure streak
    disabled_cb = CircuitBreaker(
        provider_key="soilgrids",
        provider_name="ISRIC SoilGrids v2.0",
        config=CircuitBreakerConfig(enabled=False, failure_threshold=1, recovery_timeout_seconds=30.0),
    )
    disabled_http = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        cache_namespace="soilgrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-CB-Disabled",
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("down", request=req))),
        retry_policy=RetryPolicy(max_attempts=1, backoff_base_seconds=0.0, backoff_max_seconds=1.0, jitter_factor=0.0),
        circuit_breaker=disabled_cb,
    )
    for _ in range(3):
        with pytest.raises(ProviderConnectionError) as exc_info:
            asyncio.run(disabled_http.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query"))
        assert not isinstance(exc_info.value, ProviderCircuitOpenError)
    assert disabled_cb.state == CircuitState.CLOSED
    assert disabled_cb.snapshot().enabled is False


# ---------------------------------------------------------------------------
# 4. FastAPI Diagnostics & HTTP 503 Open-Breaker Integration Tests
# ---------------------------------------------------------------------------


def test_diagnostics_exposes_circuit_breaker_and_api_returns_503_when_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import config as config_mod

    monkeypatch.setattr(config_mod.settings, "PROVIDER_CIRCUIT_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(config_mod.settings, "HTTP_RETRY_MAX_ATTEMPTS", 1)

    forecast_calls = 0

    def router(req: httpx.Request) -> httpx.Response:
        nonlocal forecast_calls
        if "api.open-meteo.com" in str(req.url):
            forecast_calls += 1
            raise httpx.ConnectError("forecast offline", request=req)
        return httpx.Response(200, json=_soilgrids_payload())

    with TestClient(app) as client:
        pooled_mock = create_shared_http_client(transport=httpx.MockTransport(router))
        app.dependency_overrides[get_shared_http_client] = lambda: pooled_mock
        try:
            # Trip Forecast breaker (threshold=2)
            r1 = client.get("/api/weather/forecast", params={"latitude": 10.78, "longitude": 79.13})
            r2 = client.get("/api/weather/forecast", params={"latitude": 10.78, "longitude": 79.13})
            assert r1.status_code == 503 and r2.status_code == 503
            assert forecast_calls == 2

            # 3rd request hits OPEN breaker -> HTTP 503 with Retry-After and ZERO upstream call
            r3 = client.get("/api/weather/forecast", params={"latitude": 10.78, "longitude": 79.13})
            assert r3.status_code == 503
            assert int(r3.headers["Retry-After"]) >= 1
            assert r3.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"
            assert forecast_calls == 2

            # SoilGrids remains operational
            rs = client.get(
                "/api/soil/profile",
                params={"latitude": 10.78, "longitude": 79.13, "properties": ["phh2o"], "depths": ["0-5cm"]},
            )
            assert rs.status_code == 200

            # Diagnostics exposes circuit breaker state cleanly with zero upstream requests
            diag = client.get("/api/diagnostics/providers")
            assert diag.status_code == 200
            assert forecast_calls == 2

            by_key = {p["provider_key"]: p for p in diag.json()["providers"]}
            fc_cb = by_key["open_meteo_forecast"]["circuit_breaker"]
            assert fc_cb["enabled"] is True
            assert fc_cb["state"] == "OPEN"
            assert fc_cb["consecutive_failures"] == 2
            assert fc_cb["total_opens"] == 1
            assert fc_cb["rejected_while_open_total"] == 1
            assert fc_cb["last_state_change_at"] is not None
            assert fc_cb["recovery_eligible"] is False

            sg_cb = by_key["soilgrids"]["circuit_breaker"]
            assert sg_cb["state"] == "CLOSED"
            assert sg_cb["consecutive_failures"] == 0
        finally:
            app.dependency_overrides.clear()
            asyncio.run(pooled_mock.aclose())
