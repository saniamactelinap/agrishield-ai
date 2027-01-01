"""Deterministic tests for HTTP response-size limits, Content-Type rules, safe JSON, and cleanup."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from typing import AsyncIterator, Dict, List, Optional

from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.routes.soil import get_soil_service
from app.core.config import Settings
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderTimeoutError,
    ResponseSizeLimitError,
)
from app.ingestion.http_client import SharedHttpClient
from app.ingestion.providers.soil import SoilDepthCode, SoilGridsParameters, SoilGridsProvider, SoilPropertyCode
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.ingestion.response_cache import BoundedResponseCache
from app.ingestion.retry import RetryPolicy
from app.main import app
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference
from app.services.soil_service import SoilService


class _TrackedByteStream(httpx.AsyncByteStream):
    """Streaming async body tracking emitted chunks and close lifecycle without full upfront buffering."""

    def __init__(
        self,
        chunks: List[bytes],
        *,
        fail_after_chunk: Optional[Exception] = None,
    ) -> None:
        self._chunks = chunks
        self._fail_after_chunk = fail_after_chunk
        self.chunks_read: int = 0
        self.closed: bool = False
        self.close_count: int = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            self.chunks_read += 1
            yield chunk
            if idx == 0 and self._fail_after_chunk is not None:
                raise self._fail_after_chunk

    async def aclose(self) -> None:
        self.closed = True
        self.close_count += 1


class _ZeroSleeper:
    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def _sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


def _build_client(
    handler,
    *,
    max_response_bytes: int = 256,
    max_attempts: int = 1,
    cache: Optional[BoundedResponseCache] = None,
    cache_ttl_seconds: float = 0.0,
    sleeper: Optional[_ZeroSleeper] = None,
    max_json_nesting_depth: int = 64,
) -> SharedHttpClient:
    return SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Safety-Test/1.0",
        transport=httpx.MockTransport(handler),
        retry_policy=RetryPolicy(
            max_attempts=max_attempts,
            backoff_base_seconds=0.1 if max_attempts > 1 else 0.0,
            backoff_max_seconds=1.0,
            max_total_seconds=5.0,
            jitter_factor=0.0,
        ),
        sleep_fn=sleeper or _ZeroSleeper(),
        response_cache=cache,
        cache_ttl_seconds=cache_ttl_seconds,
        max_response_bytes=max_response_bytes,
        max_json_nesting_depth=max_json_nesting_depth,
    )


# ---------------------------------------------------------------------------
# 1. Response Size Limit Tests (Below, Exact, Over, Content-Length Variants)
# ---------------------------------------------------------------------------


def test_response_below_and_exact_size_limit_succeeds() -> None:
    limit = 64
    small_body = json.dumps({"ok": True}).encode("utf-8")
    assert len(small_body) < limit

    exact_dict = {"pad": "x" * 10}
    overhead = len(json.dumps({"pad": ""}).encode("utf-8"))
    exact_body = json.dumps({"pad": "a" * (limit - overhead)}).encode("utf-8")
    assert len(exact_body) == limit

    streams: List[_TrackedByteStream] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "exact" in str(req.url):
            stream = _TrackedByteStream([exact_body[:20], exact_body[20:]])
            streams.append(stream)
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Content-Length": str(limit)},
                stream=stream,
            )
        stream = _TrackedByteStream([small_body])
        streams.append(stream)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": str(len(small_body))},
            stream=stream,
        )

    client = _build_client(handler, max_response_bytes=limit)

    async def _run() -> None:
        r_small = await client.get_json("https://api.open-meteo.com/v1/forecast?kind=small")
        r_exact = await client.get_json("https://api.open-meteo.com/v1/forecast?kind=exact")
        assert r_small == {"ok": True}
        assert len(r_exact["pad"]) == limit - overhead
        assert all(s.closed for s in streams)

    asyncio.run(_run())


def test_declared_oversized_content_length_rejects_without_reading_body_and_closes() -> None:
    secret_marker = "SECRET_UNSAFE_PAYLOAD"
    stream = _TrackedByteStream([(secret_marker * 20).encode("utf-8")])
    cache = BoundedResponseCache(max_entries=4)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": "4096"},
            stream=stream,
        )

    client = _build_client(
        handler,
        max_response_bytes=128,
        cache=cache,
        cache_ttl_seconds=300.0,
    )

    async def _run() -> None:
        with pytest.raises(ResponseSizeLimitError) as exc_info:
            await client.get_json("https://api.open-meteo.com/v1/forecast")
        assert isinstance(exc_info.value, DataExtractionError)
        assert exc_info.value.max_bytes == 128
        assert exc_info.value.observed_bytes == 4096
        assert secret_marker not in str(exc_info.value)
        assert stream.chunks_read == 0
        assert stream.closed is True
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json", "Content-Length": "10"},  # Misleadingly small
        {"Content-Type": "application/json"},  # Missing Content-Length (chunked)
        {"Content-Type": "application/json", "Content-Length": "not-an-integer"},  # Malformed
    ],
)
def test_streamed_oversized_body_aborts_mid_stream_and_closes_across_header_variants(
    headers: Dict[str, str],
) -> None:
    # Each chunk is 60 bytes; limit is 100 -> must abort on chunk 2 before reading chunks 3 and 4
    chunks = [b'{"a":"' + b"x" * 54, b"y" * 60, b"z" * 60, b'"}']
    stream = _TrackedByteStream(chunks)
    cache = BoundedResponseCache(max_entries=4)

    client = _build_client(
        lambda req: httpx.Response(200, headers=headers, stream=stream),
        max_response_bytes=100,
        cache=cache,
        cache_ttl_seconds=300.0,
    )

    async def _run() -> None:
        with pytest.raises(ResponseSizeLimitError) as exc_info:
            await client.get_json("https://api.open-meteo.com/v1/forecast")
        assert exc_info.value.max_bytes == 100
        assert exc_info.value.observed_bytes == 120
        assert stream.chunks_read == 2
        assert stream.closed is True
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


@pytest.mark.parametrize("bad_cl", ["not-a-number", "-42", "100, 200", ""])
def test_malformed_content_length_with_valid_small_body_succeeds_safely(bad_cl: str) -> None:
    stream = _TrackedByteStream([b'{"valid": true}'])
    client = _build_client(
        lambda req: httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": bad_cl},
            stream=stream,
        ),
        max_response_bytes=256,
    )
    assert asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast")) == {"valid": True}
    assert stream.closed is True


# ---------------------------------------------------------------------------
# 2. Content-Type Validation Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "application/json; charset=utf-8",
        "application/geo+json",
        "application/geo+json; charset=UTF-8",
        "application/problem+json",
        "application/vnd.api+json; charset=utf-8",
    ],
)
def test_legitimate_json_content_types_are_accepted(content_type: str) -> None:
    client = _build_client(
        lambda req: httpx.Response(
            200,
            headers={"Content-Type": content_type},
            content=b'{"status": "ok"}',
        ),
        max_response_bytes=256,
    )
    assert asyncio.run(client.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query")) == {
        "status": "ok"
    }


@pytest.mark.parametrize(
    "content_type,body",
    [
        ("text/html", b"<html><body>Gateway Page</body></html>"),
        ("text/html; charset=utf-8", b"<html><body>Maintenance</body></html>"),
        ("text/plain", b'{"looks_like_json": true}'),
        ("text/plain; charset=utf-8", b"Upstream service error"),
        ("application/octet-stream", b"\x00\x01\x02\x03"),
        ("application/xml", b"<error><msg>bad</msg></error>"),
        (";;;", b"{}"),
    ],
)
def test_unexpected_content_types_rejected_before_body_read_and_never_cached(
    content_type: str,
    body: bytes,
) -> None:
    stream = _TrackedByteStream([body])
    cache = BoundedResponseCache(max_entries=4)
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Content-Type": content_type}, stream=stream)

    client = _build_client(
        handler,
        max_attempts=3,
        max_response_bytes=1024,
        cache=cache,
        cache_ttl_seconds=300.0,
    )

    async def _run() -> None:
        with pytest.raises(DataExtractionError) as exc_info:
            await client.get_json("https://api.open-meteo.com/v1/forecast")
        assert "Content-Type" in str(exc_info.value)
        assert calls == 1  # Permanent invalid content-type must not retry
        assert stream.chunks_read == 0
        assert stream.closed is True
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. JSON Safety & Structure Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        b"{not-valid-json",
        b"\xff\xfe\xfd",
        b'["array", "not", "object"]',
        b'"just-a-string"',
        b"12345",
        b"null",
        b'{"val": NaN}',
        b'{"val": Infinity}',
    ],
)
def test_malformed_non_object_or_non_finite_json_rejected_and_not_cached(body: bytes) -> None:
    stream = _TrackedByteStream([body])
    cache = BoundedResponseCache(max_entries=4)
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=stream)

    client = _build_client(
        handler,
        max_attempts=3,
        max_response_bytes=1024,
        cache=cache,
        cache_ttl_seconds=300.0,
    )

    async def _run() -> None:
        with pytest.raises(DataExtractionError):
            await client.get_json("https://api.open-meteo.com/v1/forecast")
        assert calls == 1
        assert stream.closed is True
        assert (await cache.stats()).entries == 0

    asyncio.run(_run())


def test_excessive_json_nesting_depth_rejected_safely() -> None:
    deep_payload = (b'{"a":' * 20) + b"1" + (b"}" * 20)
    stream = _TrackedByteStream([deep_payload])
    client = _build_client(
        lambda req: httpx.Response(200, headers={"Content-Type": "application/json"}, stream=stream),
        max_response_bytes=1024,
        max_json_nesting_depth=10,
    )

    async def _run() -> None:
        with pytest.raises(DataExtractionError) as exc_info:
            await client.get_json("https://api.open-meteo.com/v1/forecast")
        assert "nesting depth" in str(exc_info.value)
        assert stream.closed is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Retry & Cache Integration + Provider End-to-End Safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("retry_status", [502, 503])
def test_retryable_502_503_with_html_body_retries_closes_stream_and_caches_recovery(
    retry_status: int,
) -> None:
    error_streams: List[_TrackedByteStream] = []
    cache = BoundedResponseCache(max_entries=4)
    sleeper = _ZeroSleeper()
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            err_stream = _TrackedByteStream([b"<html><body>502 Bad Gateway</body></html>"])
            error_streams.append(err_stream)
            return httpx.Response(
                retry_status,
                headers={"Content-Type": "text/html"},
                stream=err_stream,
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json; charset=utf-8"},
            content=b'{"recovered": true}',
        )

    client = _build_client(
        handler,
        max_response_bytes=1024,
        max_attempts=3,
        cache=cache,
        cache_ttl_seconds=300.0,
        sleeper=sleeper,
    )

    async def _run() -> None:
        r1 = await client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": 1})
        r2 = await client.get_json("https://api.open-meteo.com/v1/forecast", params={"k": 1})
        assert r1 == {"recovered": True}
        assert r2 == {"recovered": True}
        assert calls == 2
        assert sleeper.delays == [0.1]
        assert error_streams[0].chunks_read == 0
        assert error_streams[0].closed is True
        assert (await cache.stats()).hits == 1

    asyncio.run(_run())


def test_mid_stream_timeout_closes_stream_retries_and_preserves_provider_timeout() -> None:
    streams: List[_TrackedByteStream] = []

    def handler(req: httpx.Request) -> httpx.Response:
        s = _TrackedByteStream(
            [b'{"partial":', b' true}'],
            fail_after_chunk=httpx.ReadTimeout("stream stalled", request=req),
        )
        streams.append(s)
        return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=s)

    sleeper = _ZeroSleeper()
    client = _build_client(
        handler,
        max_response_bytes=1024,
        max_attempts=2,
        sleeper=sleeper,
    )

    with pytest.raises(ProviderTimeoutError):
        asyncio.run(client.get_json("https://api.open-meteo.com/v1/forecast"))
    assert len(streams) == 2
    assert all(s.closed for s in streams)
    assert sleeper.delays == [0.1]


def test_providers_enforce_size_limit_and_api_returns_sanitized_502() -> None:
    loc = _sample_location()
    oversized_bytes = b'{"latitude": 10.7, "pad": "' + (b"x" * 2048) + b'"}'
    cfg = Settings(
        HTTP_MAX_RESPONSE_BYTES=1024,
        HTTP_RETRY_MAX_ATTEMPTS=1,
    )

    om = OpenMeteoForecastProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=oversized_bytes,
            )
        ),
        app_settings=cfg,
    )

    async def _check_providers() -> None:
        with pytest.raises(ResponseSizeLimitError):
            await om.ingest(OpenMeteoForecastParameters(location=loc))
        assert (await om.response_cache.stats()).entries == 0

        era5 = Era5HistoricalWeatherProvider(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    content=oversized_bytes,
                )
            ),
            app_settings=cfg,
        )
        with pytest.raises(ResponseSizeLimitError):
            await era5.ingest(
                Era5Parameters(
                    location=loc,
                    start_date=datetime(2024, 6, 1, tzinfo=timezone.utc).date(),
                    end_date=datetime(2024, 6, 1, tzinfo=timezone.utc).date(),
                )
            )
        assert (await era5.response_cache.stats()).entries == 0

    asyncio.run(_check_providers())

    # End-to-end FastAPI error translation must sanitize ResponseSizeLimitError to HTTP 502
    soil_provider = SoilGridsProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                headers={"Content-Type": "application/geo+json"},
                content=oversized_bytes,
            )
        ),
        app_settings=cfg,
    )
    app.dependency_overrides[get_soil_service] = lambda: SoilService(provider=soil_provider)
    try:
        client = TestClient(app)
        resp = client.get(
            "/api/soil/profile",
            params={"latitude": 10.7867, "longitude": 79.1378, "properties": ["phh2o"], "depths": ["0-5cm"]},
        )
        assert resp.status_code == 502
        body = resp.json()
        assert body["error"]["code"] == "UPSTREAM_BAD_RESPONSE"
        assert "pad" not in resp.text
    finally:
        app.dependency_overrides.clear()
