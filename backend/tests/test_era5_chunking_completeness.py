"""Deterministic tests for ERA5 chunked retrieval, completeness auditing, and partial-data policy."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from app.api.routes.weather import get_weather_service
from app.core.config import Settings, settings
from app.ingestion.exceptions import DataExtractionError, SchemaNormalizationError
from app.ingestion.providers.weather import (
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    split_date_range_into_chunks,
)
from app.ingestion.response_cache import BoundedResponseCache
from app.main import app
from app.schemas.common import DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import HistoricalCompletenessStatus
from app.services.weather_service import WeatherService


class _ManualClocks:
    def __init__(self, start_utc: datetime) -> None:
        self.mono_s: float = 500.0
        self.utc: datetime = start_utc

    def mono(self) -> float:
        return self.mono_s

    def now_utc(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.mono_s += seconds
        self.utc = self.utc + timedelta(seconds=seconds)


def _sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


def _make_full_daily_payload(
    dates: List[str],
    *,
    zero_measurements: bool = False,
    missing_radiation: bool = False,
    null_mean_wind_at: Optional[int] = None,
) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_max": [0.0 if zero_measurements else 33.0 + (i % 4) for i in range(n)],
        "temperature_2m_min": [0.0 if zero_measurements else 22.0 + (i % 3) for i in range(n)],
        "precipitation_sum": [0.0 if zero_measurements else 1.5 for i in range(n)],
        "precipitation_hours": [0.0 if zero_measurements else 2.0 for i in range(n)],
        "wind_speed_10m_max": [0.0 if zero_measurements else 15.0 for i in range(n)],
        "wind_speed_10m_mean": [
            None if null_mean_wind_at == i else (0.0 if zero_measurements else 8.5)
            for i in range(n)
        ],
        "relative_humidity_2m_mean": [0.0 if zero_measurements else 70.0 for i in range(n)],
        "relative_humidity_2m_min": [0.0 if zero_measurements else 50.0 for i in range(n)],
        "relative_humidity_2m_max": [0.0 if zero_measurements else 90.0 for i in range(n)],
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
    if not missing_radiation:
        daily["shortwave_radiation_sum"] = [0.0 if zero_measurements else 19.4 for _ in range(n)]
        daily_units["shortwave_radiation_sum"] = "MJ/m²"

    return {
        "latitude": 10.75,
        "longitude": 79.25,
        "utc_offset_seconds": 0,
        "elevation": 58.0,
        "daily_units": daily_units,
        "daily": daily,
    }


def _date_list(start_d: date, end_d: date) -> List[str]:
    total = (end_d - start_d).days + 1
    return [(start_d + timedelta(days=i)).isoformat() for i in range(total)]


# ---------------------------------------------------------------------------
# 1. Date Chunking Boundary & Range Limit Tests
# ---------------------------------------------------------------------------


def test_split_date_range_into_chunks_boundaries_no_gaps_no_overlaps() -> None:
    # Single chunk exact boundary
    assert split_date_range_into_chunks(date(2024, 1, 1), date(2024, 1, 5), chunk_days=5) == [
        (date(2024, 1, 1), date(2024, 1, 5))
    ]
    # Single day
    assert split_date_range_into_chunks(date(2024, 1, 1), date(2024, 1, 1), chunk_days=366) == [
        (date(2024, 1, 1), date(2024, 1, 1))
    ]
    # Just past boundary -> 2 contiguous non-overlapping chunks
    chunks_6 = split_date_range_into_chunks(date(2024, 1, 1), date(2024, 1, 6), chunk_days=5)
    assert chunks_6 == [
        (date(2024, 1, 1), date(2024, 1, 5)),
        (date(2024, 1, 6), date(2024, 1, 6)),
    ]

    # Multi-year split at default 366-day chunk boundary across max 1827-day window
    start_d = date(2020, 1, 1)
    end_d = start_d + timedelta(days=settings.ERA5_MAX_RANGE_DAYS - 1)
    max_chunks = split_date_range_into_chunks(start_d, end_d, chunk_days=settings.ERA5_CHUNK_DAYS)
    assert max_chunks[0][0] == start_d
    assert max_chunks[-1][1] == end_d
    for i, (cs, ce) in enumerate(max_chunks):
        assert (ce - cs).days + 1 <= settings.ERA5_CHUNK_DAYS
        if i > 0:
            assert cs == max_chunks[i - 1][1] + timedelta(days=1)


def test_max_supported_range_accepted_and_excess_range_rejected() -> None:
    loc = _sample_location()
    start_d = date(2019, 1, 1)
    max_end = start_d + timedelta(days=settings.ERA5_MAX_RANGE_DAYS - 1)

    valid_max = Era5Parameters(location=loc, start_date=start_d, end_date=max_end)
    assert (valid_max.end_date - valid_max.start_date).days + 1 == settings.ERA5_MAX_RANGE_DAYS

    too_long = start_d + timedelta(days=settings.ERA5_MAX_RANGE_DAYS)
    with pytest.raises(ValidationError) as exc:
        Era5Parameters(location=loc, start_date=start_d, end_date=too_long)
    assert str(settings.ERA5_MAX_RANGE_DAYS) in str(exc.value)

    # Custom narrower app_settings bound rejected by provider before any network request
    called = False

    def fail_if_called(req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(fail_if_called),
        app_settings=Settings(ERA5_CHUNK_DAYS=3, ERA5_MAX_RANGE_DAYS=7),
    )
    params_8d = Era5Parameters(location=loc, start_date=date(2024, 1, 1), end_date=date(2024, 1, 8))
    with pytest.raises(DataExtractionError) as prov_exc:
        asyncio.run(provider.ingest(params_8d))
    assert called is False
    assert "exceeds configured maximum" in str(prov_exc.value)


# ---------------------------------------------------------------------------
# 2. Single-Chunk, Multi-Chunk, Completeness, & Zero-Measurement Semantics
# ---------------------------------------------------------------------------


def test_single_chunk_and_multi_chunk_complete_retrieval_and_zero_values() -> None:
    loc = _sample_location()
    cfg = Settings(ERA5_CHUNK_DAYS=5, ERA5_MAX_RANGE_DAYS=20)
    requested_windows: List[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        s = req.url.params["start_date"]
        e = req.url.params["end_date"]
        requested_windows.append((s, e))
        days = _date_list(date.fromisoformat(s), date.fromisoformat(e))
        # Use all-zero values to verify 0.0 is valid measurement and never treated as missing
        return httpx.Response(200, json=_make_full_daily_payload(days, zero_measurements=True))

    provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(handler),
        app_settings=cfg,
    )

    # Single-chunk (5 days == ERA5_CHUNK_DAYS)
    p_single = Era5Parameters(location=loc, start_date=date(2024, 2, 1), end_date=date(2024, 2, 5))
    res_single = asyncio.run(provider.ingest(p_single))
    assert len(requested_windows) == 1
    assert res_single.data.completeness is not None
    assert res_single.data.completeness.status == HistoricalCompletenessStatus.COMPLETE
    assert res_single.data.completeness.expected_records == 5
    assert res_single.data.completeness.received_records == 5
    assert res_single.data.completeness.missing_records == 0
    assert res_single.data.completeness.missing_dates == []
    assert res_single.data.completeness.missing_variables == []
    assert res_single.data.completeness.chunk_count == 1
    assert res_single.data.points[0].rainfall_mm == 0.0

    # Multi-chunk (12 days -> 3 contiguous chunks: 5, 5, 2)
    requested_windows.clear()
    p_multi = Era5Parameters(location=loc, start_date=date(2024, 3, 1), end_date=date(2024, 3, 12))
    res_multi = asyncio.run(provider.ingest(p_multi))
    assert requested_windows == [
        ("2024-03-01", "2024-03-05"),
        ("2024-03-06", "2024-03-10"),
        ("2024-03-11", "2024-03-12"),
    ]
    series = res_multi.data
    assert series.source.source_type == DataSourceType.REANALYSIS
    assert len(series.points) == 12
    assert series.completeness is not None
    assert series.completeness.status == HistoricalCompletenessStatus.COMPLETE
    assert series.completeness.chunk_count == 3
    assert len(series.completeness.chunks) == 3
    assert [c.record_count for c in series.completeness.chunks] == [5, 5, 2]
    assert [pt.timestamp.date() for pt in series.points] == [
        date(2024, 3, 1) + timedelta(days=i) for i in range(12)
    ]


# ---------------------------------------------------------------------------
# 3. Missing Days, Missing Variables, Duplicate, Out-of-Order, Failed/Empty Chunks
# ---------------------------------------------------------------------------


def test_missing_days_and_missing_variables_mark_series_partial() -> None:
    loc = _sample_location()
    cfg = Settings(ERA5_CHUNK_DAYS=5, ERA5_MAX_RANGE_DAYS=20)

    # Chunk 1 misses 2024-04-03; Chunk 2 omits shortwave_radiation_sum and has None wind mean
    def handler(req: httpx.Request) -> httpx.Response:
        s = req.url.params["start_date"]
        if s == "2024-04-01":
            return httpx.Response(
                200,
                json=_make_full_daily_payload(["2024-04-01", "2024-04-02", "2024-04-04", "2024-04-05"]),
            )
        return httpx.Response(
            200,
            json=_make_full_daily_payload(
                ["2024-04-06", "2024-04-07"],
                missing_radiation=True,
                null_mean_wind_at=0,
            ),
        )

    provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(handler),
        app_settings=cfg,
    )
    params = Era5Parameters(location=loc, start_date=date(2024, 4, 1), end_date=date(2024, 4, 7))
    result = asyncio.run(provider.ingest(params))
    series = result.data

    assert series.source.source_type == DataSourceType.REANALYSIS
    assert len(series.points) == 6
    assert series.completeness is not None
    assert series.completeness.status == HistoricalCompletenessStatus.PARTIAL
    assert series.completeness.expected_records == 7
    assert series.completeness.received_records == 6
    assert series.completeness.missing_records == 1
    assert series.completeness.missing_dates == [date(2024, 4, 3)]
    assert "shortwave_radiation_sum" in series.completeness.missing_variables
    assert "wind_speed_10m_mean" in series.completeness.missing_variables
    assert len(series.completeness.warnings) == 2


def test_empty_failed_and_malformed_chunks_raise_without_silent_discard() -> None:
    loc = _sample_location()
    cfg = Settings(ERA5_CHUNK_DAYS=3, ERA5_MAX_RANGE_DAYS=10, HTTP_RETRY_MAX_ATTEMPTS=1)
    params = Era5Parameters(location=loc, start_date=date(2024, 5, 1), end_date=date(2024, 5, 6))

    # Empty chunk 2
    def empty_chunk_handler(req: httpx.Request) -> httpx.Response:
        s = req.url.params["start_date"]
        days = ["2024-05-01", "2024-05-02", "2024-05-03"] if s == "2024-05-01" else []
        return httpx.Response(200, json=_make_full_daily_payload(days))

    p_empty = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(empty_chunk_handler), app_settings=cfg
    )
    with pytest.raises(SchemaNormalizationError):
        asyncio.run(p_empty.ingest(params))

    # Failed HTTP 500 chunk 2
    def failed_chunk_handler(req: httpx.Request) -> httpx.Response:
        if req.url.params["start_date"] == "2024-05-01":
            return httpx.Response(200, json=_make_full_daily_payload(["2024-05-01", "2024-05-02", "2024-05-03"]))
        return httpx.Response(500, json={"reason": "archive worker error"})

    p_fail = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(failed_chunk_handler), app_settings=cfg
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(p_fail.ingest(params))

    # Malformed JSON chunk 2
    def malformed_chunk_handler(req: httpx.Request) -> httpx.Response:
        if req.url.params["start_date"] == "2024-05-01":
            return httpx.Response(200, json=_make_full_daily_payload(["2024-05-01", "2024-05-02", "2024-05-03"]))
        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"{bad-json")

    p_malformed = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(malformed_chunk_handler), app_settings=cfg
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(p_malformed.ingest(params))


def test_duplicate_out_of_order_and_overlapping_timestamps_rejected() -> None:
    loc = _sample_location()
    cfg = Settings(ERA5_CHUNK_DAYS=3, ERA5_MAX_RANGE_DAYS=10)
    params_single = Era5Parameters(location=loc, start_date=date(2024, 6, 1), end_date=date(2024, 6, 3))
    provider = Era5HistoricalWeatherProvider(app_settings=cfg)

    # Duplicate date in single payload
    with pytest.raises(SchemaNormalizationError) as exc_dup:
        provider.normalize(
            _make_full_daily_payload(["2024-06-01", "2024-06-01", "2024-06-03"]),
            params_single,
        )
    assert "Duplicate" in str(exc_dup.value)

    # Out-of-order dates in single payload
    with pytest.raises(SchemaNormalizationError) as exc_order:
        provider.normalize(
            _make_full_daily_payload(["2024-06-02", "2024-06-01", "2024-06-03"]),
            params_single,
        )
    assert "Out-of-order" in str(exc_order.value)

    # Overlapping date returned by chunk 2 belonging to chunk 1
    def overlap_handler(req: httpx.Request) -> httpx.Response:
        if req.url.params["start_date"] == "2024-06-01":
            return httpx.Response(200, json=_make_full_daily_payload(["2024-06-01", "2024-06-02", "2024-06-03"]))
        return httpx.Response(200, json=_make_full_daily_payload(["2024-06-03", "2024-06-04"]))

    p_overlap = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(overlap_handler), app_settings=cfg
    )
    params_multi = Era5Parameters(location=loc, start_date=date(2024, 6, 1), end_date=date(2024, 6, 4))
    with pytest.raises(SchemaNormalizationError) as exc_overlap:
        asyncio.run(p_overlap.ingest(params_multi))
    assert "outside requested chunk window" in str(exc_overlap.value)

    # Non-finite JSON constants over HTTP rejected cleanly
    p_nan = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=b'{"utc_offset_seconds": 0, "daily": {"temperature_2m_max": [NaN]}}',
            )
        ),
        app_settings=cfg,
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(p_nan.ingest(params_single))


# ---------------------------------------------------------------------------
# 4. Bounded Concurrency, Caching, Original Timestamps & Retry Tests
# ---------------------------------------------------------------------------


def test_multi_chunk_bounded_concurrency_limit_enforced() -> None:
    loc = _sample_location()
    cfg = Settings(ERA5_CHUNK_DAYS=2, ERA5_MAX_RANGE_DAYS=20)
    active = 0
    peak = 0

    class _SlowAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.01)
                days = _date_list(
                    date.fromisoformat(request.url.params["start_date"]),
                    date.fromisoformat(request.url.params["end_date"]),
                )
                return httpx.Response(200, json=_make_full_daily_payload(days))
            finally:
                active -= 1

    provider = Era5HistoricalWeatherProvider(
        transport=_SlowAsyncTransport(),
        app_settings=cfg,
        max_concurrent_chunks=2,
    )
    # 9 days / 2-day chunks = 5 chunks; semaphore(2) must cap active <= 2
    params = Era5Parameters(location=loc, start_date=date(2024, 7, 1), end_date=date(2024, 7, 9))
    res = asyncio.run(provider.ingest(params))
    assert len(res.data.points) == 9
    assert res.data.completeness is not None
    assert res.data.completeness.chunk_count == 5
    assert peak == 2


def test_chunked_cache_hits_preserve_original_retrieval_timestamps_and_retry_recovery() -> None:
    t0 = datetime(2027, 1, 1, 9, 0, 0, tzinfo=timezone.utc)
    clocks = _ManualClocks(t0)
    loc = _sample_location()
    cache = BoundedResponseCache(max_entries=16, clock=clocks.mono, utc_now=clocks.now_utc)
    cfg = Settings(
        ERA5_CHUNK_DAYS=3,
        ERA5_MAX_RANGE_DAYS=20,
        ERA5_CACHE_TTL_SECONDS=3600.0,
        HTTP_RETRY_MAX_ATTEMPTS=2,
        HTTP_RETRY_BACKOFF_BASE_SECONDS=0.0,
        HTTP_RETRY_BACKOFF_MAX_SECONDS=1.0,
        HTTP_RETRY_JITTER_FACTOR=0.0,
    )

    chunk2_calls = 0
    total_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal chunk2_calls, total_calls
        total_calls += 1
        s = req.url.params["start_date"]
        e = req.url.params["end_date"]
        if s == "2024-08-04":
            chunk2_calls += 1
            if chunk2_calls == 1:
                return httpx.Response(503, text="Temporary archive busy")
        days = _date_list(date.fromisoformat(s), date.fromisoformat(e))
        # Omit radiation on last day to verify PARTIAL stays PARTIAL after cache hit
        return httpx.Response(
            200,
            json=_make_full_daily_payload(days, missing_radiation=(s == "2024-08-04")),
        )

    provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(handler),
        app_settings=cfg,
        response_cache=cache,
        now_fn=clocks.now_utc,
    )
    params = Era5Parameters(location=loc, start_date=date(2024, 8, 1), end_date=date(2024, 8, 5))

    # First run: chunk 1 (1 attempt) + chunk 2 (503 retry -> 200) = 3 total HTTP calls
    res1 = asyncio.run(provider.ingest(params))
    assert total_calls == 3
    assert res1.fetched_at == t0
    assert res1.data.source.retrieved_at == t0
    assert res1.data.completeness is not None
    assert res1.data.completeness.status == HistoricalCompletenessStatus.PARTIAL

    # Advance 10 minutes: second run hits chunk caches with 0 upstream HTTP calls & keeps T0
    clocks.advance(600.0)
    res2 = asyncio.run(provider.ingest(params))
    assert total_calls == 3
    assert res2.fetched_at == t0
    assert res2.metadata.retrieved_at == t0
    assert res2.data.source.retrieved_at == t0
    assert res2.data.completeness is not None
    assert res2.data.completeness.status == HistoricalCompletenessStatus.PARTIAL
    assert all(c.from_cache is True for c in res2.data.completeness.chunks)
    assert all(c.retrieved_at == t0 for c in res2.data.completeness.chunks)
    assert all(c.cache_age_seconds == pytest.approx(600.0) for c in res2.data.completeness.chunks)


# ---------------------------------------------------------------------------
# 5. Historical API Endpoint Completeness & Max-Range Regression Tests
# ---------------------------------------------------------------------------


def test_historical_api_exposes_completeness_and_rejects_oversized_date_range() -> None:
    loc_params = {"latitude": 10.7867, "longitude": 79.1378}
    excess_end = date(2019, 1, 1) + timedelta(days=settings.ERA5_MAX_RANGE_DAYS)

    client = TestClient(app)
    resp_422 = client.get(
        "/api/weather/historical",
        params={**loc_params, "start_date": "2019-01-01", "end_date": excess_end.isoformat()},
    )
    assert resp_422.status_code == 422

    # Partial historical response explicitly serialized as PARTIAL over HTTP
    cfg = Settings(ERA5_CHUNK_DAYS=3, ERA5_MAX_RANGE_DAYS=10)
    provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json=_make_full_daily_payload(["2024-09-01", "2024-09-03"]),
            )
        ),
        app_settings=cfg,
    )
    app.dependency_overrides[get_weather_service] = lambda: WeatherService(historical_provider=provider)
    try:
        resp_ok = client.get(
            "/api/weather/historical",
            params={**loc_params, "start_date": "2024-09-01", "end_date": "2024-09-03"},
        )
        assert resp_ok.status_code == 200
        body = resp_ok.json()
        assert body["source"]["source_type"] == "REANALYSIS"
        assert body["completeness"]["status"] == "PARTIAL"
        assert body["completeness"]["missing_dates"] == ["2024-09-02"]
        assert body["completeness"]["expected_records"] == 3
        assert body["completeness"]["received_records"] == 2
    finally:
        app.dependency_overrides.clear()
