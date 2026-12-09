import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List
import httpx
import pytest

from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderConnectionError,
    ProviderRateLimitError,
)
from app.ingestion.providers.weather import (
    Era5HistoricalWeatherProvider,
    OpenMeteoForecastProvider,
)
from app.schemas.common import DataSourceType
from app.schemas.water_balance import (
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.services.water_balance_service import WaterBalanceService
from app.services.weather_service import WeatherService


def _make_historical_payload(
    dates: List[str],
    *,
    elevation: float | None = 59.0,
    include_fao56_fields: bool = True,
) -> Dict[str, Any]:
    n = len(dates)
    daily: Dict[str, Any] = {
        "time": dates,
        "temperature_2m_max": [33.0 + i for i in range(n)],
        "temperature_2m_min": [23.0 + i for i in range(n)],
        "precipitation_sum": [10.0 if i == 0 else 1.5 for i in range(n)],
        "precipitation_hours": [2.0 for _ in range(n)],
        "wind_speed_10m_max": [24.0 for _ in range(n)],
    }
    daily_units: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m_max": "°C",
        "temperature_2m_min": "°C",
        "precipitation_sum": "mm",
        "precipitation_hours": "h",
        "wind_speed_10m_max": "km/h",
    }
    if include_fao56_fields:
        daily["wind_speed_10m_mean"] = [10.8 for _ in range(n)]
        daily["relative_humidity_2m_mean"] = [68.0 for _ in range(n)]
        daily["relative_humidity_2m_min"] = [48.0 for _ in range(n)]
        daily["relative_humidity_2m_max"] = [86.0 for _ in range(n)]
        daily["shortwave_radiation_sum"] = [21.5 for _ in range(n)]
        daily_units["wind_speed_10m_mean"] = "km/h"
        daily_units["relative_humidity_2m_mean"] = "%"
        daily_units["relative_humidity_2m_min"] = "%"
        daily_units["relative_humidity_2m_max"] = "%"
        daily_units["shortwave_radiation_sum"] = "MJ/m²"

    payload: Dict[str, Any] = {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "daily_units": daily_units,
        "daily": daily,
    }
    if elevation is not None:
        payload["elevation"] = elevation
    return payload


def _make_forecast_payload(
    dates: List[str],
    *,
    elevation: float | None = 59.0,
) -> Dict[str, Any]:
    n = len(dates)
    payload: Dict[str, Any] = {
        "latitude": 10.75,
        "longitude": 79.125,
        "utc_offset_seconds": 0,
        "daily_units": {
            "time": "iso8601",
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "precipitation_sum": "mm",
            "precipitation_probability_max": "%",
            "relative_humidity_2m_mean": "%",
            "relative_humidity_2m_min": "%",
            "relative_humidity_2m_max": "%",
            "wind_speed_10m_max": "km/h",
            "wind_speed_10m_mean": "km/h",
            "shortwave_radiation_sum": "MJ/m²",
        },
        "daily": {
            "time": dates,
            "temperature_2m_min": [22.5 + i for i in range(n)],
            "temperature_2m_max": [32.0 + i for i in range(n)],
            "precipitation_sum": [6.0 if i == 0 else 0.0 for i in range(n)],
            "precipitation_probability_max": [70 if i == 0 else 10 for i in range(n)],
            "relative_humidity_2m_mean": [70.0 for _ in range(n)],
            "relative_humidity_2m_min": [52.0 for _ in range(n)],
            "relative_humidity_2m_max": [88.0 for _ in range(n)],
            "wind_speed_10m_max": [21.0 for _ in range(n)],
            "wind_speed_10m_mean": [9.5 for _ in range(n)],
            "shortwave_radiation_sum": [20.2 for _ in range(n)],
        },
    }
    if elevation is not None:
        payload["elevation"] = elevation
    return payload


def _build_service(
    *,
    forecast_handler: Callable[[httpx.Request], httpx.Response] | None = None,
    historical_handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> WaterBalanceService:
    fc_provider = OpenMeteoForecastProvider(
        transport=httpx.MockTransport(
            forecast_handler or (lambda req: httpx.Response(500, json={"reason": "unused"}))
        )
    )
    hist_provider = Era5HistoricalWeatherProvider(
        transport=httpx.MockTransport(
            historical_handler or (lambda req: httpx.Response(500, json={"reason": "unused"}))
        )
    )
    return WaterBalanceService(
        weather_service=WeatherService(
            provider=fc_provider,
            historical_provider=hist_provider,
        )
    )


def test_historical_water_balance_end_to_end_calculation() -> None:
    captured_requests: List[httpx.Request] = []
    dates = ["2024-01-01", "2024-01-02", "2024-01-03"]

    def hist_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=_make_historical_payload(dates))

    service = _build_service(historical_handler=hist_handler)
    summary = asyncio.run(
        service.get_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 3),
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            state_id="ST-TN",
            district_id="DT-TNJ",
        )
    )

    assert len(captured_requests) == 1
    assert captured_requests[0].url.params["start_date"] == "2024-01-01"
    assert captured_requests[0].url.params["end_date"] == "2024-01-03"

    assert summary.data_source_mode == WaterBalanceDataSource.HISTORICAL
    assert summary.source.source_type == DataSourceType.REANALYSIS
    assert summary.location.coordinates is not None
    assert summary.location.coordinates.elevation_m == pytest.approx(59.0)
    assert summary.total_days == 3
    assert summary.valid_days == 3
    assert summary.missing_days == 0
    assert summary.completeness_pct == 100.0
    assert summary.is_complete is True
    assert summary.total_rainfall_mm == pytest.approx(13.0)
    assert summary.total_et0_mm is not None and summary.total_et0_mm > 0.0
    assert summary.cumulative_balance_mm == pytest.approx(
        13.0 - summary.total_et0_mm, abs=1e-3
    )

    # Day 0 had 10.0 mm rainfall (> ET0), subsequent days 1.5 mm (< ET0)
    assert summary.daily_records[0].status == WaterBalanceCalculationStatus.VALID
    assert summary.daily_records[0].rainfall_minus_et0_mm is not None
    assert summary.daily_records[0].rainfall_minus_et0_mm > 0.0
    assert summary.daily_records[0].et0_details is not None
    assert summary.daily_records[0].et0_details.wind_height_m == 10.0


def test_forecast_water_balance_calculation_and_date_alignment() -> None:
    today_utc = datetime.now(timezone.utc).date()
    start = today_utc + timedelta(days=1)
    end = today_utc + timedelta(days=3)
    fc_dates = [
        start.isoformat(),
        (start + timedelta(days=1)).isoformat(),
        end.isoformat(),
    ]
    captured: List[httpx.Request] = []

    def fc_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_make_forecast_payload(fc_dates))

    service = _build_service(forecast_handler=fc_handler)
    summary = asyncio.run(
        service.get_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            start_date=start,
            end_date=end,
            data_source_mode=WaterBalanceDataSource.FORECAST,
        )
    )

    assert len(captured) == 1
    assert captured[0].url.params["forecast_days"] == "4"
    assert summary.data_source_mode == WaterBalanceDataSource.FORECAST
    assert summary.source.source_type == DataSourceType.FORECAST
    assert summary.valid_days == 3
    assert summary.is_complete is True
    assert [rec.date for rec in summary.daily_records] == [
        start,
        start + timedelta(days=1),
        end,
    ]


def test_missing_fao56_inputs_not_substituted_with_max_wind_or_zero() -> None:
    # Missing humidity, radiation, mean wind speed (only wind_speed_10m_max present), and elevation
    payload = _make_historical_payload(
        ["2024-02-01", "2024-02-02"],
        elevation=None,
        include_fao56_fields=False,
    )
    service = _build_service(
        historical_handler=lambda req: httpx.Response(200, json=payload)
    )

    summary = asyncio.run(
        service.get_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 2, 1),
            end_date=date(2024, 2, 3),  # 2024-02-03 omitted upstream -> trailing missing day
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
        )
    )

    assert summary.total_days == 3
    assert summary.valid_days == 0
    assert summary.missing_days == 3
    assert summary.completeness_pct == 0.0
    assert summary.is_complete is False
    assert summary.total_rainfall_mm is None
    assert summary.total_et0_mm is None
    assert summary.cumulative_balance_mm is None

    rec0 = summary.daily_records[0]
    assert rec0.status == WaterBalanceCalculationStatus.UNAVAILABLE
    assert rec0.et0_mm is None
    assert rec0.rainfall_minus_et0_mm is None
    assert rec0.et0_details is not None
    assert "wind_speed_ms" in rec0.et0_details.input_completeness.missing_inputs
    assert "elevation_m" in rec0.et0_details.input_completeness.missing_inputs
    assert any("solar_radiation" in m for m in rec0.et0_details.input_completeness.missing_inputs)


def test_partial_period_missing_trailing_day_flagged_incomplete() -> None:
    payload = _make_historical_payload(["2024-03-01", "2024-03-02"])
    service = _build_service(
        historical_handler=lambda req: httpx.Response(200, json=payload)
    )

    summary = asyncio.run(
        service.get_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            start_date=date(2024, 3, 1),
            end_date=date(2024, 3, 3),  # 2024-03-03 omitted
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
        )
    )

    assert summary.total_days == 3
    assert summary.valid_days == 2
    assert summary.missing_days == 1
    assert summary.completeness_pct == pytest.approx(66.67, abs=0.01)
    assert summary.is_complete is False
    assert summary.daily_records[2].status == WaterBalanceCalculationStatus.UNAVAILABLE


@pytest.mark.parametrize(
    "handler,expected_exc",
    [
        (lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline", request=req)), ProviderConnectionError),
        (lambda req: httpx.Response(429, headers={"Retry-After": "30"}), ProviderRateLimitError),
        (lambda req: httpx.Response(502, text="bad gateway"), DataExtractionError),
    ],
)
def test_provider_errors_propagate_without_fallback(
    handler: Callable[[httpx.Request], httpx.Response],
    expected_exc: type[Exception],
) -> None:
    service = _build_service(historical_handler=handler)
    with pytest.raises(expected_exc):
        asyncio.run(
            service.get_water_balance(
                latitude=10.7867,
                longitude=79.1378,
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 2),
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
            )
        )


def test_no_historical_forecast_mixing_allowed() -> None:
    today_utc = datetime.now(timezone.utc).date()
    service = _build_service()

    # Requesting past dates in forecast mode rejected immediately
    with pytest.raises(ValueError, match="use historical mode"):
        asyncio.run(
            service.get_water_balance(
                latitude=10.7867,
                longitude=79.1378,
                start_date=today_utc - timedelta(days=2),
                end_date=today_utc + timedelta(days=2),
                data_source_mode=WaterBalanceDataSource.FORECAST,
            )
        )

    # Exceeding 16-day forecast horizon rejected
    with pytest.raises(ValueError, match="exceeds supported"):
        asyncio.run(
            service.get_water_balance(
                latitude=10.7867,
                longitude=79.1378,
                start_date=today_utc + timedelta(days=1),
                end_date=today_utc + timedelta(days=20),
                data_source_mode=WaterBalanceDataSource.FORECAST,
            )
        )
