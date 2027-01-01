"""Tests for shared async HTTPX client pooling, lifespan management, and provider DI."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings
from app.core.http_pool import app_lifespan, close_http_pool, get_shared_http_client, init_http_pool
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.ingestion.http_client import (
    SharedHttpClient,
    build_http_limits,
    build_http_timeout,
    create_shared_http_client,
)
from app.ingestion.providers.soil import SoilDepthCode, SoilGridsParameters, SoilGridsProvider, SoilPropertyCode
from app.ingestion.providers.weather import (
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)
from app.main import app
from app.schemas.common import GeoCoordinate
from app.schemas.location import LocationReference


class _TrackingTransport(httpx.AsyncBaseTransport):
    """Deterministic async mock transport tracking requests and close lifecycle."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.requests: List[httpx.Request] = []
        self.closed = False
        self.close_count = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    async def aclose(self) -> None:
        self.closed = True
        self.close_count += 1


def _sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378, elevation_m=58.0),
    )


def _custom_settings() -> Settings:
    return Settings(
        HTTP_MAX_CONNECTIONS=32,
        HTTP_MAX_KEEPALIVE_CONNECTIONS=12,
        OPEN_METEO_CONNECT_TIMEOUT_SECONDS=2.5,
        OPEN_METEO_READ_TIMEOUT_SECONDS=9.0,
        SOILGRIDS_CONNECT_TIMEOUT_SECONDS=3.0,
        SOILGRIDS_READ_TIMEOUT_SECONDS=14.0,
    )


def _forecast_payload() -> Dict[str, Any]:
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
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
            "time": [tomorrow],
            "temperature_2m_min": [24.0],
            "temperature_2m_max": [33.0],
            "precipitation_sum": [1.2],
        },
    }


def _era5_payload() -> Dict[str, Any]:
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
            "temperature_2m_max": [34.0],
            "precipitation_sum": [0.0],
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


def test_http_pool_limits_and_timeouts_from_settings() -> None:
    cfg = _custom_settings()
    limits = build_http_limits(cfg)
    assert limits.max_connections == 32
    assert limits.max_keepalive_connections == 12

    timeout = build_http_timeout(cfg.SOILGRIDS_CONNECT_TIMEOUT_SECONDS, cfg.SOILGRIDS_READ_TIMEOUT_SECONDS)
    assert timeout.connect == 3.0
    assert timeout.read == 14.0
    assert timeout.write == 14.0
    assert timeout.pool == 3.0

    async def _create_and_close() -> None:
        client = create_shared_http_client(
            app_settings=cfg,
            connect_timeout_seconds=cfg.OPEN_METEO_CONNECT_TIMEOUT_SECONDS,
            read_timeout_seconds=cfg.OPEN_METEO_READ_TIMEOUT_SECONDS,
        )
        try:
            assert client.timeout.connect == 2.5
            assert client.timeout.read == 9.0
            assert not client.is_closed
        finally:
            await client.aclose()
        assert client.is_closed

    asyncio.run(_create_and_close())


def test_shared_http_client_context_reuses_and_cleans_up() -> None:
    transport = _TrackingTransport(lambda req: httpx.Response(200, json={"ok": True}))
    wrapper = SharedHttpClient(
        provider_name="TestProvider",
        connect_timeout_seconds=2.0,
        read_timeout_seconds=5.0,
        user_agent="AgriShield-Test/1.0",
        transport=transport,
    )

    async def _run() -> None:
        async with wrapper as client:
            r1 = await client.get_json("https://example.org/a", params={"k": 1})
            r2 = await client.get_json("https://example.org/b", params={"k": 2})
            assert r1 == {"ok": True}
            assert r2 == {"ok": True}
            assert transport.closed is False
            assert len(transport.requests) == 2
            assert transport.requests[0].headers["User-Agent"] == "AgriShield-Test/1.0"

    asyncio.run(_run())
    assert transport.closed is True
    assert transport.close_count == 1


def test_injected_client_reused_across_all_three_providers_and_left_open() -> None:
    def router(request: httpx.Request) -> httpx.Response:
        if "archive-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_era5_payload())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_forecast_payload())
        return httpx.Response(200, json=_soilgrids_payload())

    transport = _TrackingTransport(router)
    loc = _sample_location()

    async def _run_all() -> None:
        async with create_shared_http_client(
            app_settings=_custom_settings(),
            transport=transport,
        ) as shared_client:
            om = OpenMeteoForecastProvider(client=shared_client)
            era5 = Era5HistoricalWeatherProvider(client=shared_client)
            sg = SoilGridsProvider(client=shared_client)

            fc_res, hist_res, soil_res = await asyncio.gather(
                om.ingest(OpenMeteoForecastParameters(location=loc, granularity=ForecastGranularity.DAILY)),
                era5.ingest(
                    Era5Parameters(
                        location=loc,
                        start_date=date(2024, 6, 1),
                        end_date=date(2024, 6, 1),
                        granularity=Era5Granularity.DAILY,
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

            assert len(fc_res.data.points) == 1
            assert len(hist_res.data.points) == 1
            assert soil_res.data.depth_summaries[0].ph_h2o == pytest.approx(6.6)
            assert not shared_client.is_closed
            assert transport.closed is False

    asyncio.run(_run_all())
    assert transport.closed is True
    assert len(transport.requests) == 3


def test_provider_async_context_manager_reuses_and_closes_owned_client() -> None:
    transport = _TrackingTransport(lambda req: httpx.Response(200, json=_forecast_payload()))
    loc = _sample_location()

    async def _run() -> None:
        async with OpenMeteoForecastProvider(transport=transport, app_settings=_custom_settings()) as provider:
            await provider.fetch_raw(OpenMeteoForecastParameters(location=loc, forecast_days=7))
            await provider.fetch_raw(OpenMeteoForecastParameters(location=loc, forecast_days=3))
            assert transport.closed is False
            assert len(transport.requests) == 2

    asyncio.run(_run())
    assert transport.closed is True
    assert transport.close_count == 1


def test_fastapi_lifespan_initializes_reuses_and_closes_shared_http_pool() -> None:
    def router(request: httpx.Request) -> httpx.Response:
        if "soilgrids" in str(request.url):
            return httpx.Response(200, json=_soilgrids_payload())
        return httpx.Response(200, json=_forecast_payload())

    transport = _TrackingTransport(router)

    async def _test_lifespan_helpers() -> None:
        test_app = FastAPI()
        client = await init_http_pool(test_app, app_settings=_custom_settings(), transport=transport)
        assert test_app.state.http_client is client
        assert not client.is_closed
        await close_http_pool(test_app)
        assert client.is_closed
        assert test_app.state.http_client is None
        assert transport.closed is True

    asyncio.run(_test_lifespan_helpers())

    # Full TestClient lifespan with real app routes consuming pooled app.state.http_client
    mock_transport = _TrackingTransport(router)
    with TestClient(app) as client:
        real_pool_client = app.state.http_client
        assert isinstance(real_pool_client, httpx.AsyncClient)
        assert not real_pool_client.is_closed

        # Inject a pooled mock client at the single get_shared_http_client dependency boundary
        pooled_mock = create_shared_http_client(app_settings=_custom_settings(), transport=mock_transport)
        app.dependency_overrides[get_shared_http_client] = lambda: pooled_mock
        try:
            r_weather = client.get("/api/weather/forecast", params={"latitude": 10.7867, "longitude": 79.1378})
            r_soil = client.get(
                "/api/soil/profile",
                params={"latitude": 10.7867, "longitude": 79.1378, "properties": ["phh2o"], "depths": ["0-5cm"]},
            )
            assert r_weather.status_code == 200
            assert r_soil.status_code == 200
            assert not pooled_mock.is_closed
        finally:
            app.dependency_overrides.clear()
            asyncio.run(pooled_mock.aclose())

    assert real_pool_client.is_closed
    assert getattr(app.state, "http_client", None) is None
    assert len(mock_transport.requests) == 2


def test_shared_client_timeout_and_provider_error_attribution() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timed out", request=request)

    http = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test/1.0",
        transport=_TrackingTransport(timeout_handler),
    )

    with pytest.raises(ProviderTimeoutError) as exc_info:
        asyncio.run(http.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query"))
    assert isinstance(exc_info.value, ProviderConnectionError)
    assert exc_info.value.provider_name == "ISRIC SoilGrids"

    err_http_401 = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test/1.0",
        transport=_TrackingTransport(lambda req: httpx.Response(401, text="Unauthorized")),
    )
    with pytest.raises(ProviderAuthenticationError) as auth_exc:
        asyncio.run(err_http_401.get_json("https://api.open-meteo.com/v1/forecast"))
    assert auth_exc.value.provider_name == "Open-Meteo"

    err_http_429 = SharedHttpClient(
        provider_name="ISRIC SoilGrids",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test/1.0",
        transport=_TrackingTransport(
            lambda req: httpx.Response(429, headers={"Retry-After": "12"}, json={"detail": "slow down"})
        ),
    )
    with pytest.raises(ProviderRateLimitError) as rl_exc:
        asyncio.run(err_http_429.get_json("https://rest.isric.org/soilgrids/v2.0/properties/query"))
    assert rl_exc.value.retry_after_seconds == 12.0
    assert rl_exc.value.provider_name == "ISRIC SoilGrids"

    bad_json_http = SharedHttpClient(
        provider_name="Open-Meteo",
        connect_timeout_seconds=1.0,
        read_timeout_seconds=2.0,
        user_agent="AgriShield-Test/1.0",
        transport=_TrackingTransport(lambda req: httpx.Response(200, content=b"not-json")),
    )
    with pytest.raises(DataExtractionError) as json_exc:
        asyncio.run(bad_json_http.get_json("https://api.open-meteo.com/v1/forecast"))
    assert json_exc.value.provider_name == "Open-Meteo"
