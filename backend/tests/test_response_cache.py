"""Deterministic tests for bounded provider response caching, single-flight coalescing, and provenance."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings
from app.core.data_quality import assess_source_metadata_quality
from app.core.http_pool import get_shared_http_client
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.ingestion.http_client import SharedHttpClient, create_shared_http_client
from app.ingestion.providers.soil import (
    SoilDepthCode,
    SoilGridsParameters,
    SoilGridsProvider,
    SoilPropertyCode,
    SoilStatValue,
)
from app.ingestion.providers.weather import (
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.ingestion.response_cache import (
    BoundedResponseCache,
    ProviderCacheRegistry,
    build_provider_cache_key,
)
from app.ingestion.retry import RetryPolicy
from app.main import app
from app.schemas.common import DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference


class _ManualClocks:
    """Deterministic paired monotonic + UTC wall clocks for zero-sleep cache tests."""

    def __init__(self, start_utc: datetime) -> None:
        self.mono_seconds: float = 1000.0
        self.utc: datetime = start_utc

    def mono(self) -> float:
        return self.mono_seconds

    def now_utc(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.mono_seconds += seconds
        self.utc = self.utc + timedelta(seconds=seconds)


class _ZeroSleeper:
    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def _sample_location(lat: float = 10.7867, lon: float = 79.1378) -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=lat, longitude=lon, elevation_m=58.0),
    )


def _forecast_payload(base_utc: datetime, *, temp_max: float = 33.5) -> Dict[str, Any]:
    target_day = (base_utc + timedelta(days=1)).date().isoformat()
    return {
        "latitude": 10.7867,
        "longitude": 79.1378,
        "utc_offset_seconds": 0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
        },
        "daily": {
            "time": [target_day],
            "temperature_2m_min": [24.0],
            "temperature_2m_max": [temp_max],
            "precipitation_sum": [2.5],
        },
    }


def _era5_payload(*, temp_max: float = 34.0) -> Dict[str, Any]:
    return {
        "latitude": 10.7867,
        "longitude": 79.1378,
        "utc_offset_seconds": 0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
        },
        "daily": {
            "time": ["2024-06-01"],
            "temperature_2m_min": [25.0],
            "temperature_2m_max": [temp_max],
            "precipitation_sum": [0.0],
        },
    }


def _soilgrids_payload(*, ph_tenths: float = 66) -> Dict[str, Any]:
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
                            "values": {"mean": ph_tenths},
                        }
                    ],
                }
            ]
        },
    }


# ---------------------------------------------------------------------------
# 1. Core BoundedResponseCache mechanics: miss/hit, TTL, LRU, clear
# ---------------------------------------------------------------------------


def test_cache_miss_hit_and_deep_copy_isolation() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=4, clock=clocks.mono, utc_now=clocks.now_utc)
    upstream_calls = 0

    async def _run() -> None:
        nonlocal upstream_calls

        async def _fetch():
            nonlocal upstream_calls
            upstream_calls += 1
            return {"nested": {"value": 42}}, clocks.now_utc()

        res1 = await cache.get_or_fetch(
            key="k1",
            ttl_seconds=60.0,
            provider_name="Open-Meteo",
            fetcher=_fetch,
        )
        assert upstream_calls == 1
        assert res1.cache_metadata.from_cache is False
        assert res1.cache_metadata.retrieved_at == clocks.now_utc()

        # Mutate returned payload to ensure stored cache entry is protected
        res1.payload["nested"]["value"] = -999

        clocks.advance(15.0)
        res2 = await cache.get_or_fetch(
            key="k1",
            ttl_seconds=60.0,
            provider_name="Open-Meteo",
            fetcher=_fetch,
        )
        assert upstream_calls == 1
        assert res2.payload == {"nested": {"value": 42}}
        assert res2.cache_metadata.from_cache is True
        assert res2.cache_metadata.retrieved_at == datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        assert res2.cache_metadata.accessed_at == datetime(2027, 1, 1, 10, 0, 15, tzinfo=timezone.utc)
        assert res2.cache_metadata.cache_age_seconds == pytest.approx(15.0)

        stats = await cache.stats()
        assert stats.misses == 1
        assert stats.hits == 1
        assert stats.entries == 1

    asyncio.run(_run())


def test_cache_ttl_expiration_uses_monotonic_clock() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=4, clock=clocks.mono, utc_now=clocks.now_utc)
    calls = 0

    async def _run() -> None:
        nonlocal calls

        async def _fetch():
            nonlocal calls
            calls += 1
            return {"attempt": calls}, clocks.now_utc()

        r1 = await cache.get_or_fetch(key="k-ttl", ttl_seconds=30.0, provider_name="Test", fetcher=_fetch)
        assert r1.payload == {"attempt": 1}

        clocks.advance(29.9)
        r2 = await cache.get_or_fetch(key="k-ttl", ttl_seconds=30.0, provider_name="Test", fetcher=_fetch)
        assert r2.payload == {"attempt": 1}
        assert r2.cache_metadata.from_cache is True

        # Cross expiration boundary -> must miss and re-fetch
        clocks.advance(0.1)
        r3 = await cache.get_or_fetch(key="k-ttl", ttl_seconds=30.0, provider_name="Test", fetcher=_fetch)
        assert r3.payload == {"attempt": 2}
        assert r3.cache_metadata.from_cache is False
        assert calls == 2

        stats = await cache.stats()
        assert stats.expirations == 1

    asyncio.run(_run())


def test_ttl_zero_disables_caching() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=4, clock=clocks.mono, utc_now=clocks.now_utc)
    transport_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        return httpx.Response(200, json={"call": transport_calls})

    http = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        response_cache=cache,
        cache_ttl_seconds=0.0,
        now_fn=clocks.now_utc,
    )

    async def _run() -> None:
        r1 = await http.get_json("https://api.open-meteo.com/v1/forecast", params={"latitude": 10.0})
        r2 = await http.get_json("https://api.open-meteo.com/v1/forecast", params={"latitude": 10.0})
        assert r1 == {"call": 1}
        assert r2 == {"call": 2}
        assert transport_calls == 2
        stats = await cache.stats()
        assert stats.entries == 0
        assert stats.hits == 0

    asyncio.run(_run())


def test_max_entries_and_lru_eviction_order() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=2, clock=clocks.mono, utc_now=clocks.now_utc)

    async def _run() -> None:
        await cache.set("a", {"id": "a"}, ttl_seconds=120.0)
        await cache.set("b", {"id": "b"}, ttl_seconds=120.0)
        # Touch 'a' so 'b' becomes least-recently-used
        hit_a = await cache.get("a")
        assert hit_a is not None and hit_a.payload == {"id": "a"}

        # Adding 'c' must evict 'b' while retaining 'a' and 'c'
        await cache.set("c", {"id": "c"}, ttl_seconds=120.0)
        assert await cache.get("b") is None
        assert (await cache.get("a")) is not None
        assert (await cache.get("c")) is not None

        stats = await cache.stats()
        assert stats.entries == 2
        assert stats.evictions == 1

        cleared = await cache.clear()
        assert cleared == 2
        assert (await cache.stats()).entries == 0
        assert await cache.get("a") is None

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Cache Key Isolation & Secret Exclusion
# ---------------------------------------------------------------------------


def test_cache_keys_isolate_parameters_providers_and_exclude_secrets() -> None:
    base_url = "https://api.open-meteo.com/v1/forecast"
    k_daily = build_provider_cache_key(
        namespace=ProviderCacheRegistry.FORECAST_SCOPE,
        method="GET",
        url=base_url,
        params={"latitude": 10.7867, "longitude": 79.1378, "daily": "temperature_2m_max"},
    )
    k_other_coords = build_provider_cache_key(
        namespace=ProviderCacheRegistry.FORECAST_SCOPE,
        method="GET",
        url=base_url,
        params={"latitude": 11.0, "longitude": 79.1378, "daily": "temperature_2m_max"},
    )
    k_hourly = build_provider_cache_key(
        namespace=ProviderCacheRegistry.FORECAST_SCOPE,
        method="GET",
        url=base_url,
        params={"latitude": 10.7867, "longitude": 79.1378, "hourly": "temperature_2m"},
    )
    k_era5 = build_provider_cache_key(
        namespace=ProviderCacheRegistry.ERA5_SCOPE,
        method="GET",
        url="https://archive-api.open-meteo.com/v1/archive",
        params={"latitude": 10.7867, "longitude": 79.1378, "start_date": "2024-06-01", "end_date": "2024-06-02"},
    )
    k_era5_diff_dates = build_provider_cache_key(
        namespace=ProviderCacheRegistry.ERA5_SCOPE,
        method="GET",
        url="https://archive-api.open-meteo.com/v1/archive",
        params={"latitude": 10.7867, "longitude": 79.1378, "start_date": "2024-06-01", "end_date": "2024-06-03"},
    )
    k_soil_d1 = build_provider_cache_key(
        namespace=ProviderCacheRegistry.SOILGRIDS_SCOPE,
        method="GET",
        url="https://rest.isric.org/soilgrids/v2.0/properties/query",
        params=[("lat", 10.7867), ("lon", 79.1378), ("property", "phh2o"), ("depth", "0-5cm")],
    )
    k_soil_d2 = build_provider_cache_key(
        namespace=ProviderCacheRegistry.SOILGRIDS_SCOPE,
        method="GET",
        url="https://rest.isric.org/soilgrids/v2.0/properties/query",
        params=[("lat", 10.7867), ("lon", 79.1378), ("property", "phh2o"), ("depth", "5-15cm")],
    )

    assert len({k_daily, k_other_coords, k_hourly, k_era5, k_era5_diff_dates, k_soil_d1, k_soil_d2}) == 7

    # Key order invariance & secret stripping
    k_reordered_with_secret = build_provider_cache_key(
        namespace=ProviderCacheRegistry.FORECAST_SCOPE,
        method="GET",
        url=base_url,
        params={
            "daily": "temperature_2m_max",
            "longitude": 79.1378,
            "latitude": 10.7867,
            "api_key": "super-secret-value",
            "token": "bearer-xyz",
        },
    )
    assert k_reordered_with_secret == k_daily
    assert "super-secret-value" not in k_reordered_with_secret
    assert "bearer-xyz" not in k_reordered_with_secret


def test_shared_cache_isolates_providers_even_with_identical_url_and_params() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    shared = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)
    calls: List[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(200, json={"source": req.headers.get("User-Agent")})

    transport = httpx.MockTransport(handler)
    client_a = SharedHttpClient(
        provider_name="Provider-A",
        cache_namespace="provider_a",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="Agent-A",
        transport=transport,
        response_cache=shared,
        cache_ttl_seconds=300.0,
    )
    client_b = SharedHttpClient(
        provider_name="Provider-B",
        cache_namespace="provider_b",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="Agent-B",
        transport=transport,
        response_cache=shared,
        cache_ttl_seconds=300.0,
    )

    async def _run() -> None:
        ra = await client_a.get_json("https://example.org/shared", params={"lat": 10.0})
        rb = await client_b.get_json("https://example.org/shared", params={"lat": 10.0})
        assert ra == {"source": "Agent-A"}
        assert rb == {"source": "Agent-B"}
        assert len(calls) == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Failure Safety & Retry Compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [400, 401, 403, 429, 500, 503])
def test_http_errors_and_malformed_responses_are_never_cached(status_code: int) -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)
    sleeper = _ZeroSleeper()
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json={"reason": f"status-{status_code}"})

    http = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=RetryPolicy(max_attempts=1, backoff_base_seconds=0.0, backoff_max_seconds=1.0, max_total_seconds=5.0, jitter_factor=0.0),
        sleep_fn=sleeper,
        response_cache=cache,
        cache_ttl_seconds=300.0,
    )

    expected_exc = (
        ProviderAuthenticationError
        if status_code in (401, 403)
        else ProviderRateLimitError
        if status_code == 429
        else DataExtractionError
    )

    async def _run() -> None:
        with pytest.raises(expected_exc):
            await http.get_json("https://api.open-meteo.com/v1/forecast", params={"q": status_code})
        with pytest.raises(expected_exc):
            await http.get_json("https://api.open-meteo.com/v1/forecast", params={"q": status_code})
        assert calls == 2
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


def test_transport_and_malformed_json_errors_not_cached_and_retry_still_caches_recovery() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)
    sleeper = _ZeroSleeper()
    bad_calls = 0

    def bad_json_handler(req: httpx.Request) -> httpx.Response:
        nonlocal bad_calls
        bad_calls += 1
        return httpx.Response(200, content=b"{invalid-json")

    bad_client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(bad_json_handler),
        response_cache=cache,
        cache_ttl_seconds=300.0,
    )

    async def _run_bad() -> None:
        with pytest.raises(DataExtractionError):
            await bad_client.get_json("https://api.open-meteo.com/v1/forecast")
        assert (await cache.stats()).entries == 0

    asyncio.run(_run_bad())
    assert bad_calls == 1

    # Now test transient 503 -> retry -> 200 success is cached cleanly
    retry_calls = 0

    def recover_handler(req: httpx.Request) -> httpx.Response:
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            return httpx.Response(503, text="Upstream busy")
        return httpx.Response(200, json={"recovered": True})

    recover_client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(recover_handler),
        retry_policy=RetryPolicy(max_attempts=3, backoff_base_seconds=0.1, backoff_max_seconds=1.0, max_total_seconds=5.0, jitter_factor=0.0),
        sleep_fn=sleeper,
        response_cache=cache,
        cache_ttl_seconds=300.0,
        now_fn=clocks.now_utc,
    )

    async def _run_recover() -> None:
        r1 = await recover_client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": "retry"})
        assert r1 == {"recovered": True}
        assert retry_calls == 2
        assert sleeper.delays == [0.1]

        # Second call hits cache with zero extra upstream requests
        r2 = await recover_client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": "retry"})
        assert r2 == {"recovered": True}
        assert retry_calls == 2

    asyncio.run(_run_recover())


# ---------------------------------------------------------------------------
# 4. Concurrency Coalescing & Cancellation / Exception Cleanup
# ---------------------------------------------------------------------------


def test_concurrent_identical_requests_coalesce_single_flight() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)
    fetch_count = 0

    async def _run() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()

        async def _slow_fetch():
            nonlocal fetch_count
            fetch_count += 1
            started.set()
            await gate.wait()
            return {"ok": True, "seq": fetch_count}, clocks.now_utc()

        tasks = [
            asyncio.create_task(
                cache.get_or_fetch(
                    key="shared-key",
                    ttl_seconds=120.0,
                    provider_name="Open-Meteo",
                    fetcher=_slow_fetch,
                )
            )
            for _ in range(6)
        ]
        await started.wait()
        await asyncio.sleep(0)
        assert fetch_count == 1
        gate.set()
        results = await asyncio.gather(*tasks)

        assert all(r.payload == {"ok": True, "seq": 1} for r in results)
        # Mutating one caller's result must not affect the others
        results[0].payload["ok"] = False
        assert results[1].payload["ok"] is True

        stats = await cache.stats()
        assert stats.misses == 1
        assert stats.coalesced_requests == 5
        assert stats.inflight == 0
        assert stats.entries == 1

    asyncio.run(_run())


def test_coalescing_partial_cancellation_full_cancellation_and_exception_cleanup() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)

    async def _run() -> None:
        # Case A: Partial cancellation preserves active follower
        gate_a = asyncio.Event()
        calls_a = 0

        async def _fetch_a():
            nonlocal calls_a
            calls_a += 1
            await gate_a.wait()
            return {"ok": "partial-cancel"}, clocks.now_utc()

        t1 = asyncio.create_task(
            cache.get_or_fetch(key="ka", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_a)
        )
        t2 = asyncio.create_task(
            cache.get_or_fetch(key="ka", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_a)
        )
        await asyncio.sleep(0)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        gate_a.set()
        r2 = await t2
        assert r2.payload == {"ok": "partial-cancel"}
        assert calls_a == 1
        assert (await cache.stats()).inflight == 0

        # Case B: Cancelling all waiters cancels leader task cleanly
        cancelled_inner = False
        started_b = asyncio.Event()

        async def _fetch_b():
            nonlocal cancelled_inner
            started_b.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled_inner = True
                raise

        tb = asyncio.create_task(
            cache.get_or_fetch(key="kb", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_b)
        )
        await started_b.wait()
        tb.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tb
        await asyncio.sleep(0)
        assert cancelled_inner is True
        assert (await cache.stats()).inflight == 0

        # Case C: Upstream exception clears inflight without caching and allows retry
        attempts_c = 0
        gate_c = asyncio.Event()

        async def _fetch_c():
            nonlocal attempts_c
            attempts_c += 1
            await gate_c.wait()
            if attempts_c == 1:
                raise ProviderTimeoutError("timeout", provider_name="P")
            return {"recovered": True}, clocks.now_utc()

        c1 = asyncio.create_task(
            cache.get_or_fetch(key="kc", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_c)
        )
        c2 = asyncio.create_task(
            cache.get_or_fetch(key="kc", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_c)
        )
        await asyncio.sleep(0)
        gate_c.set()
        with pytest.raises(ProviderTimeoutError):
            await c1
        with pytest.raises(ProviderTimeoutError):
            await c2
        assert (await cache.stats()).inflight == 0

        # Subsequent call recovers cleanly
        ok = await cache.get_or_fetch(key="kc", ttl_seconds=60.0, provider_name="P", fetcher=_fetch_c)
        assert ok.payload == {"recovered": True}
        assert attempts_c == 2

    asyncio.run(_run())


def test_clear_prevents_stale_inflight_population() -> None:
    clocks = _ManualClocks(datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc))
    cache = BoundedResponseCache(max_entries=8, clock=clocks.mono, utc_now=clocks.now_utc)

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _fetch():
            started.set()
            await release.wait()
            return {"stale": True}, clocks.now_utc()

        task = asyncio.create_task(
            cache.get_or_fetch(key="k-clear", ttl_seconds=120.0, provider_name="P", fetcher=_fetch)
        )
        await started.wait()
        await cache.clear()
        release.set()
        await task
        # Must NOT have stored the pre-clear inflight response
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Provider Provenance, Freshness, and Provider-Specific TTLs
# ---------------------------------------------------------------------------


def test_provider_cache_preserves_original_provenance_timestamps_and_ttls() -> None:
    t0 = datetime(2027, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
    clocks = _ManualClocks(t0)
    registry = ProviderCacheRegistry(
        app_settings=Settings(
            PROVIDER_CACHE_MAX_ENTRIES=16,
            WEATHER_FORECAST_CACHE_TTL_SECONDS=900.0,
            ERA5_CACHE_TTL_SECONDS=3600.0,
            SOILGRIDS_CACHE_TTL_SECONDS=86400.0,
        ),
        clock=clocks.mono,
        utc_now=clocks.now_utc,
    )
    app_cfg = Settings(
        WEATHER_FORECAST_CACHE_TTL_SECONDS=900.0,
        ERA5_CACHE_TTL_SECONDS=3600.0,
        SOILGRIDS_CACHE_TTL_SECONDS=86400.0,
    )

    counts = {"forecast": 0, "era5": 0, "soil": 0, "probe": 0}

    def router(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "properties/layers" in url:
            counts["probe"] += 1
            return httpx.Response(200, json={"layers": [{"property": "phh2o"}]})
        if "archive-api.open-meteo.com" in url:
            counts["era5"] += 1
            return httpx.Response(200, json=_era5_payload(temp_max=34.0 + counts["era5"]))
        if "api.open-meteo.com" in url:
            counts["forecast"] += 1
            return httpx.Response(200, json=_forecast_payload(t0, temp_max=30.0 + counts["forecast"]))
        counts["soil"] += 1
        return httpx.Response(200, json=_soilgrids_payload(ph_tenths=65 + counts["soil"]))

    transport = httpx.MockTransport(router)
    loc = _sample_location()

    async def _run() -> None:
        om = OpenMeteoForecastProvider(
            transport=transport,
            app_settings=app_cfg,
            response_cache=registry.forecast,
            now_fn=clocks.now_utc,
        )
        era5 = Era5HistoricalWeatherProvider(
            transport=transport,
            app_settings=app_cfg,
            response_cache=registry.era5,
            now_fn=clocks.now_utc,
        )
        soil = SoilGridsProvider(
            transport=transport,
            app_settings=app_cfg,
            response_cache=registry.soilgrids,
            now_fn=clocks.now_utc,
        )

        fc_params = OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)
        era_params = Era5Parameters(
            location=loc,
            start_date=date(2024, 6, 1),
            end_date=date(2024, 6, 1),
            granularity=Era5Granularity.DAILY,
        )
        soil_params = SoilGridsParameters(
            location=loc,
            properties=[SoilPropertyCode.PH_H2O],
            depths=[SoilDepthCode.D0_5],
            values=[SoilStatValue.MEAN],
        )

        # Initial misses at T0
        res_fc_1 = await om.ingest(fc_params)
        res_era_1 = await era5.ingest(era_params)
        res_soil_1 = await soil.ingest(soil_params)

        assert res_fc_1.fetched_at == t0
        assert res_fc_1.data.source.retrieved_at == t0
        assert res_fc_1.data.source.source_type == DataSourceType.FORECAST
        assert res_era_1.data.source.retrieved_at == t0
        assert res_era_1.data.source.source_type == DataSourceType.REANALYSIS
        assert res_soil_1.data.source.retrieved_at == t0
        assert res_soil_1.data.source.source_type == DataSourceType.MODELLED

        # Advance 10 minutes (600s): all 3 remain within TTL (900s, 3600s, 86400s)
        clocks.advance(600.0)
        res_fc_2 = await om.ingest(fc_params)
        res_era_2 = await era5.ingest(era_params)
        res_soil_2 = await soil.ingest(soil_params)

        assert counts["forecast"] == 1
        assert counts["era5"] == 1
        assert counts["soil"] == 1

        # Original retrieval timestamp preserved; access timestamp reflects current read time
        assert res_fc_2.fetched_at == t0
        assert res_fc_2.metadata.retrieved_at == t0
        assert res_fc_2.data.source.retrieved_at == t0
        assert res_fc_2.data.generated_at == t0
        assert res_fc_2.data.points[0].forecast_generated_at == t0
        assert res_fc_2.cache_metadata is not None
        assert res_fc_2.cache_metadata.from_cache is True
        assert res_fc_2.cache_metadata.retrieved_at == t0
        assert res_fc_2.cache_metadata.accessed_at == t0 + timedelta(seconds=600)
        assert res_fc_2.cache_metadata.cache_age_seconds == pytest.approx(600.0)

        # Freshness calculation reflects actual 600s age relative to original retrieval time
        dq_fc = assess_source_metadata_quality(res_fc_2.data.source, reference_time=clocks.now_utc())
        assert dq_fc.age_seconds == pytest.approx(600.0)
        assert dq_fc.source_classification == DataSourceType.FORECAST

        assert res_era_2.data.source.retrieved_at == t0
        assert res_era_2.data.source.source_type == DataSourceType.REANALYSIS
        assert res_soil_2.data.source.retrieved_at == t0
        assert res_soil_2.data.source.source_type == DataSourceType.MODELLED

        # Advance another 400s (total 1000s): forecast expires (>900s), ERA5 & SoilGrids still cached
        clocks.advance(400.0)
        res_fc_3 = await om.ingest(fc_params)
        res_era_3 = await era5.ingest(era_params)
        res_soil_3 = await soil.ingest(soil_params)

        assert counts["forecast"] == 2
        assert counts["era5"] == 1
        assert counts["soil"] == 1
        assert res_fc_3.data.source.retrieved_at == t0 + timedelta(seconds=1000)

        # Pre-flight verify_access must always bypass cache
        await soil.verify_access()
        await soil.verify_access()
        assert counts["probe"] == 2

    asyncio.run(_run())


def test_fastapi_lifespan_cache_persists_across_http_requests_and_clears_on_shutdown() -> None:
    now_utc = datetime.now(timezone.utc)
    calls = {"forecast": 0, "soil": 0}

    def router(req: httpx.Request) -> httpx.Response:
        if "soilgrids" in str(req.url):
            calls["soil"] += 1
            return httpx.Response(200, json=_soilgrids_payload(ph_tenths=68))
        calls["forecast"] += 1
        return httpx.Response(200, json=_forecast_payload(now_utc))

    transport = httpx.MockTransport(router)
    with TestClient(app) as client:
        pooled_mock = create_shared_http_client(transport=transport)
        app.dependency_overrides[get_shared_http_client] = lambda: pooled_mock
        try:
            r1 = client.get("/api/weather/forecast", params={"latitude": 10.7867, "longitude": 79.1378})
            r2 = client.get("/api/weather/forecast", params={"latitude": 10.7867, "longitude": 79.1378})
            s1 = client.get(
                "/api/soil/profile",
                params={"latitude": 10.7867, "longitude": 79.1378, "properties": ["phh2o"], "depths": ["0-5cm"]},
            )
            s2 = client.get(
                "/api/soil/profile",
                params={"latitude": 10.7867, "longitude": 79.1378, "properties": ["phh2o"], "depths": ["0-5cm"]},
            )

            assert r1.status_code == 200 and r2.status_code == 200
            assert s1.status_code == 200 and s2.status_code == 200
            assert calls["forecast"] == 1
            assert calls["soil"] == 1
            assert r1.json()["source"]["retrieved_at"] == r2.json()["source"]["retrieved_at"]
            assert r1.json()["fetched_at"] == r2.json()["fetched_at"]
            assert s1.json()["source"]["retrieved_at"] == s2.json()["source"]["retrieved_at"]
        finally:
            app.dependency_overrides.clear()
            asyncio.run(pooled_mock.aclose())

    assert getattr(app.state, "response_caches", None) is None
