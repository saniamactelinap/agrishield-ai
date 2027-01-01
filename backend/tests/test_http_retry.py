"""Deterministic unit and provider-integration tests for HTTP retry and exponential backoff."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import pytest

from app.core.config import Settings
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.ingestion.http_client import SharedHttpClient
from app.ingestion.providers.soil import SoilDepthCode, SoilGridsParameters, SoilGridsProvider, SoilPropertyCode
from app.ingestion.providers.weather import (
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.ingestion.retry import RetryPolicy, compute_backoff_delay, parse_retry_after
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference


NOW_UTC = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


def _fast_provider_settings(*, max_attempts: int = 3) -> Settings:
    return Settings(
        HTTP_RETRY_MAX_ATTEMPTS=max_attempts,
        HTTP_RETRY_BACKOFF_BASE_SECONDS=0.0,
        HTTP_RETRY_BACKOFF_MAX_SECONDS=1.0,
        HTTP_RETRY_MAX_TOTAL_SECONDS=5.0,
        HTTP_RETRY_JITTER_FACTOR=0.0,
    )


class _RecordedSleeper:
    """Async sleep stub recording requested delays in-memory in 0ms."""

    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# ---------------------------------------------------------------------------
# 1. Retry Success Scenarios
# ---------------------------------------------------------------------------


def test_retry_succeeds_after_connection_error() -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectError("transient network hiccup", request=req)
        return httpx.Response(200, json={"status": "ok"})

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.5, backoff_max_seconds=4.0, max_total_seconds=10.0, jitter_factor=0.0)
    client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    payload = asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))
    assert payload == {"status": "ok"}
    assert calls == 3
    assert sleeper.delays == [0.5, 1.0]


def test_retry_succeeds_after_timeout_and_preserves_timeout_on_exhaustion() -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def recover_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("slow socket", request=req)
        return httpx.Response(200, json={"ok": True})

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.25, backoff_max_seconds=2.0, max_total_seconds=5.0, jitter_factor=0.0)
    recover_client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(recover_handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    assert asyncio.run(recover_client.get_json("https://api.open-meteo.com/v1/forecast")) == {"ok": True}
    assert calls == 2
    assert sleeper.delays == [0.25]

    # Exhausting all attempts raises ProviderTimeoutError (subclass of ProviderConnectionError)
    exhaust_calls = 0
    exhaust_sleeper = _RecordedSleeper()

    def always_timeout(req: httpx.Request) -> httpx.Response:
        nonlocal exhaust_calls
        exhaust_calls += 1
        raise httpx.ReadTimeout("timed out", request=req)

    fail_client = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(always_timeout),
        retry_policy=policy,
        sleep_fn=exhaust_sleeper,
    )
    with pytest.raises(ProviderTimeoutError) as exc_info:
        asyncio.run(fail_client.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query"))
    assert isinstance(exc_info.value, ProviderConnectionError)
    assert exc_info.value.provider_name == "ISRIC SoilGrids"
    assert exhaust_calls == 3
    assert exhaust_sleeper.delays == [0.25, 0.5]


@pytest.mark.parametrize("transient_status", [500, 502, 503, 504])
def test_retry_succeeds_after_transient_server_errors(transient_status: int) -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(transient_status, content=b"<html>Gateway error</html>")
        return httpx.Response(200, json={"recovered": True})

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.3, backoff_max_seconds=2.0, max_total_seconds=5.0, jitter_factor=0.0)
    client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    assert asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast")) == {"recovered": True}
    assert calls == 2
    assert sleeper.delays == [0.3]


def test_retry_succeeds_after_429_rate_limit_within_budget() -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "1.25"}, json={"detail": "rate limited"})
        return httpx.Response(200, json={"ok": True})

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.2, backoff_max_seconds=3.0, max_total_seconds=5.0, jitter_factor=0.0)
    client = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    assert asyncio.run(client.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query")) == {"ok": True}
    assert calls == 2
    assert sleeper.delays == [1.25]


# ---------------------------------------------------------------------------
# 2. Exponential Backoff, Jitter Bounds, Max Attempts & Budget Enforcement
# ---------------------------------------------------------------------------


def test_exponential_backoff_max_cap_and_jitter_bounds() -> None:
    policy = RetryPolicy(
        max_attempts=6,
        backoff_base_seconds=0.5,
        backoff_max_seconds=2.0,
        max_total_seconds=20.0,
        jitter_factor=0.2,
    )

    # Zero jitter baseline: 0.5, 1.0, 2.0, 2.0
    no_jitter = [
        compute_backoff_delay(i, policy, jitter_rng=lambda lo, hi: 0.0)
        for i in range(4)
    ]
    assert no_jitter == [0.5, 1.0, 2.0, 2.0]

    # Upper jitter clamped at backoff_max_seconds (2.0), lower bounded by 0.8 * base
    max_jitter = [
        compute_backoff_delay(i, policy, jitter_rng=lambda lo, hi: hi)
        for i in range(4)
    ]
    assert max_jitter == [pytest.approx(0.6), pytest.approx(1.2), pytest.approx(2.0), pytest.approx(2.0)]

    min_jitter = [
        compute_backoff_delay(i, policy, jitter_rng=lambda lo, hi: lo)
        for i in range(4)
    ]
    assert min_jitter == [pytest.approx(0.4), pytest.approx(0.8), pytest.approx(1.6), pytest.approx(1.6)]


def test_max_total_retry_duration_stops_retries_before_exceeding_budget() -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="busy")

    # Delays would be 1.0, 2.0, 4.0 -> cumulative budget 1.5s allows ONLY 1st retry (1.0s), then stops
    policy = RetryPolicy(
        max_attempts=5,
        backoff_base_seconds=1.0,
        backoff_max_seconds=4.0,
        max_total_seconds=1.5,
        jitter_factor=0.0,
    )
    client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))

    assert calls == 2
    assert sleeper.delays == [1.0]
    assert sum(sleeper.delays) <= policy.max_total_seconds


# ---------------------------------------------------------------------------
# 3. Retry-After Parsing (Numeric, HTTP-Date, Past, Invalid, Excessive)
# ---------------------------------------------------------------------------


def test_parse_retry_after_formats() -> None:
    assert parse_retry_after("12.5") == 12.5
    assert parse_retry_after(" 0 ") == 0.0
    assert parse_retry_after("-3") is None
    assert parse_retry_after("nan") is None
    assert parse_retry_after("inf") is None

    # HTTP-date in the future (+3s from NOW_UTC = 2027-01-01 12:00:00Z)
    assert parse_retry_after("Fri, 01 Jan 2027 12:00:03 GMT", now=NOW_UTC) == 3.0
    # Non-UTC offset converted cleanly
    assert parse_retry_after("Fri, 01 Jan 2027 13:00:05 +0100", now=NOW_UTC) == 5.0
    # Past date clamps safely to 0.0
    assert parse_retry_after("Thu, 01 Jan 2026 00:00:00 GMT", now=NOW_UTC) == 0.0
    # Malformed string returns None
    assert parse_retry_after("not-a-valid-date") is None


def test_retry_after_http_date_past_invalid_and_excessive_behavior() -> None:
    # 1. HTTP-date 2 seconds ahead -> honored and succeeds on retry
    calls_date = 0
    sleeper_date = _RecordedSleeper()

    def date_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls_date
        calls_date += 1
        if calls_date == 1:
            return httpx.Response(429, headers={"Retry-After": "Fri, 01 Jan 2027 12:00:02 GMT"})
        return httpx.Response(200, json={"ok": "http-date"})

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.25, backoff_max_seconds=4.0, max_total_seconds=10.0, jitter_factor=0.0)
    c_date = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(date_handler),
        retry_policy=policy,
        sleep_fn=sleeper_date,
        now_fn=lambda: NOW_UTC,
    )
    assert asyncio.run(c_date.get_json("https://api.open-meteo.com/v1/forecast")) == {"ok": "http-date"}
    assert sleeper_date.delays == [2.0]

    # 2. Past date -> clamps Retry-After to 0.0, uses normal backoff 0.25
    sleeper_past = _RecordedSleeper()
    calls_past = 0

    def past_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls_past
        calls_past += 1
        if calls_past == 1:
            return httpx.Response(429, headers={"Retry-After": "Thu, 01 Jan 2026 00:00:00 GMT"})
        return httpx.Response(200, json={"ok": "past"})

    c_past = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(past_handler),
        retry_policy=policy,
        sleep_fn=sleeper_past,
        now_fn=lambda: NOW_UTC,
    )
    assert asyncio.run(c_past.get_json("https://api.open-meteo.com/v1/forecast")) == {"ok": "past"}
    assert sleeper_past.delays == [0.25]

    # 3. Malformed Retry-After -> falls back to exponential backoff without crashing
    sleeper_bad = _RecordedSleeper()
    calls_bad = 0

    def bad_hdr_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls_bad
        calls_bad += 1
        if calls_bad == 1:
            return httpx.Response(429, headers={"Retry-After": "invalid-date-string"})
        return httpx.Response(200, json={"ok": "fallback"})

    c_bad = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(bad_hdr_handler),
        retry_policy=policy,
        sleep_fn=sleeper_bad,
    )
    assert asyncio.run(c_bad.get_json("https://api.open-meteo.com/v1/forecast")) == {"ok": "fallback"}
    assert sleeper_bad.delays == [0.25]

    # 4. Excessive Retry-After (120s > backoff_max 4s / total 10s) -> fails fast (1 attempt, 0 sleeps)
    sleeper_excess = _RecordedSleeper()
    calls_excess = 0

    def excess_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls_excess
        calls_excess += 1
        return httpx.Response(429, headers={"Retry-After": "120"})

    c_excess = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(excess_handler),
        retry_policy=policy,
        sleep_fn=sleeper_excess,
    )
    with pytest.raises(ProviderRateLimitError) as rl_exc:
        asyncio.run(c_excess.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query"))
    assert calls_excess == 1
    assert sleeper_excess.delays == []
    assert rl_exc.value.retry_after_seconds == 120.0
    assert rl_exc.value.provider_name == "ISRIC SoilGrids"


# ---------------------------------------------------------------------------
# 4. Permanent Failures & Non-Idempotent Guard (Never Retried)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response_factory", "expected_exc"),
    [
        (lambda req: httpx.Response(400, json={"reason": "Bad coordinates"}), DataExtractionError),
        (lambda req: httpx.Response(401, text="Unauthorized secret_token"), ProviderAuthenticationError),
        (lambda req: httpx.Response(403, text="Forbidden secret_token"), ProviderAuthenticationError),
        (lambda req: httpx.Response(200, content=b"<html>not json</html>"), DataExtractionError),
        (lambda req: httpx.Response(200, json=["not", "an", "object"]), DataExtractionError),
        (lambda req: httpx.Response(200, json={"error": True, "reason": "API rejected request"}), DataExtractionError),
    ],
)
def test_permanent_failures_do_not_retry(response_factory, expected_exc: type[Exception]) -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response_factory(req)

    policy = RetryPolicy(max_attempts=4, backoff_base_seconds=0.5, backoff_max_seconds=4.0, max_total_seconds=10.0, jitter_factor=0.0)
    client = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
        api_error_extractor=lambda p: str(p["reason"]) if p.get("error") is True else None,
    )

    with pytest.raises(expected_exc) as exc_info:
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))

    assert calls == 1
    assert sleeper.delays == []
    assert "secret_token" not in str(exc_info.value)


def test_non_idempotent_method_not_retried() -> None:
    calls = 0
    sleeper = _RecordedSleeper()

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Service unavailable")

    policy = RetryPolicy(max_attempts=3, backoff_base_seconds=0.5, backoff_max_seconds=2.0, max_total_seconds=5.0, jitter_factor=0.0)
    client = SharedHttpClient(
        provider_name="TestProvider",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy,
        sleep_fn=sleeper,
    )
    with pytest.raises(DataExtractionError):
        asyncio.run(client.get_json("https://example.org/submit", method="POST"))
    assert calls == 1
    assert sleeper.delays == []


# ---------------------------------------------------------------------------
# 5. Provider Integration & Concurrent Requests
# ---------------------------------------------------------------------------


def test_all_three_providers_recover_concurrently_with_correct_attribution() -> None:
    loc = _sample_location()
    cfg = _fast_provider_settings(max_attempts=3)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    counts = {"forecast": 0, "era5": 0, "soilgrids": 0}

    def router(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "archive-api.open-meteo.com" in url:
            counts["era5"] += 1
            if counts["era5"] == 1:
                raise httpx.ConnectError("transient era5 error", request=req)
            return httpx.Response(
                200,
                json={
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
                        "temperature_2m_min": [24.0],
                        "temperature_2m_max": [33.0],
                        "precipitation_sum": [1.0],
                    },
                },
            )
        if "api.open-meteo.com" in url:
            counts["forecast"] += 1
            if counts["forecast"] == 1:
                return httpx.Response(503, text="upstream busy")
            return httpx.Response(
                200,
                json={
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
                        "time": [tomorrow],
                        "temperature_2m_min": [25.0],
                        "temperature_2m_max": [34.0],
                        "precipitation_sum": [0.0],
                    },
                },
            )
        counts["soilgrids"] += 1
        if counts["soilgrids"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"detail": "rate limit"})
        return httpx.Response(
            200,
            json={
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [79.1378, 10.7867]},
                "properties": {
                    "layers": [
                        {
                            "name": "phh2o",
                            "unit_measure": {"d_factor": 10, "mapped_units": "pH*10", "target_units": "-", "uncertainty_unit": ""},
                            "depths": [{"range": {"top_depth": 0, "bottom_depth": 5, "unit_depth": "cm"}, "label": "0-5cm", "values": {"mean": 67}}],
                        }
                    ]
                },
            },
        )

    async def _run_concurrent() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(router)) as shared_client:
            om = OpenMeteoForecastProvider(client=shared_client, app_settings=cfg)
            era5 = Era5HistoricalWeatherProvider(client=shared_client, app_settings=cfg)
            sg = SoilGridsProvider(client=shared_client, app_settings=cfg)

            r_fc, r_era5, r_sg = await asyncio.gather(
                om.ingest(OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)),
                era5.ingest(Era5Parameters(location=loc, start_date=date(2024, 6, 1), end_date=date(2024, 6, 1), granularity=Era5Granularity.DAILY)),
                sg.ingest(SoilGridsParameters(location=loc, properties=[SoilPropertyCode.PH_H2O], depths=[SoilDepthCode.D0_5])),
            )
            assert len(r_fc.data.points) == 1
            assert len(r_era5.data.points) == 1
            assert r_sg.data.depth_summaries[0].ph_h2o == pytest.approx(6.7)

    asyncio.run(_run_concurrent())
    assert counts == {"forecast": 2, "era5": 2, "soilgrids": 2}
