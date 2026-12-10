import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from app.data.crop_coefficients import UnsupportedCropError
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
)
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyRainfallBalance,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.services.crop_water_service import CropWaterService


def _build_fake_water_balance(
    start: date,
    days: int,
    *,
    mode: WaterBalanceDataSource,
    et0_per_day: float = 4.5,
    rain_per_day: float = 1.0,
) -> PeriodWaterBalance:
    records = []
    for i in range(days):
        d = start + timedelta(days=i)
        records.append(
            DailyRainfallBalance(
                date=d,
                rainfall_mm=rain_per_day,
                et0_mm=et0_per_day,
                rainfall_minus_et0_mm=rain_per_day - et0_per_day,
                status=WaterBalanceCalculationStatus.VALID,
            )
        )

    return PeriodWaterBalance(
        assessment_id=f"wb-{mode.value}",
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        data_source_mode=mode,
        start_date=start,
        end_date=start + timedelta(days=days - 1),
        total_days=days,
        valid_days=days,
        missing_days=0,
        completeness_pct=100.0,
        is_complete=True,
        total_rainfall_mm=rain_per_day * days,
        total_et0_mm=et0_per_day * days,
        cumulative_balance_mm=(rain_per_day - et0_per_day) * days,
        daily_records=records,
        source=DataSourceMetadata(
            source_name="Open-Meteo",
            source_type=(
                DataSourceType.REANALYSIS
                if mode == WaterBalanceDataSource.HISTORICAL
                else DataSourceType.FORECAST
            ),
            retrieved_at=datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc),
            source_record_id=f"MOCK-{mode.value.upper()}",
        ),
    )


class _FakeWaterBalanceService:
    def __init__(self, result: PeriodWaterBalance | None = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls: list[dict] = []

    async def get_water_balance(self, **kwargs) -> PeriodWaterBalance:
        self.calls.append(kwargs)
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


def test_service_historical_and_forecast_modes_preserve_provenance():
    start = date(2024, 6, 1)
    planting = date(2024, 6, 1)

    hist_wb = _build_fake_water_balance(start, 5, mode=WaterBalanceDataSource.HISTORICAL, et0_per_day=5.0)
    fake_hist = _FakeWaterBalanceService(result=hist_wb)
    service = CropWaterService(water_balance_service=fake_hist)  # type: ignore[arg-type]

    hist_summary = asyncio.run(
        service.get_crop_water(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="rice",
            start_date=start,
            end_date=start + timedelta(days=4),
            planting_date=planting,
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
        )
    )
    assert len(fake_hist.calls) == 1
    assert hist_summary.data_source_mode == WaterBalanceDataSource.HISTORICAL
    assert hist_summary.weather_source.source_type == DataSourceType.REANALYSIS
    assert hist_summary.kc_source is not None
    assert hist_summary.kc_source.source_type == DataSourceType.DERIVED
    assert hist_summary.total_etc_mm == pytest.approx(5 * 5.0 * 1.05)

    fcst_start = date(2026, 12, 10)
    fcst_wb = _build_fake_water_balance(fcst_start, 3, mode=WaterBalanceDataSource.FORECAST, et0_per_day=4.0)
    fake_fcst = _FakeWaterBalanceService(result=fcst_wb)
    service_fcst = CropWaterService(water_balance_service=fake_fcst)  # type: ignore[arg-type]

    fcst_summary = asyncio.run(
        service_fcst.get_crop_water(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="maize",
            start_date=fcst_start,
            end_date=fcst_start + timedelta(days=2),
            planting_date=fcst_start,
            data_source_mode=WaterBalanceDataSource.FORECAST,
        )
    )
    assert fcst_summary.data_source_mode == WaterBalanceDataSource.FORECAST
    assert fcst_summary.weather_source.source_type == DataSourceType.FORECAST
    assert fcst_summary.total_etc_mm == pytest.approx(3 * 4.0 * 0.30)


def test_service_reuses_precomputed_water_balance_without_refetching():
    start = date(2024, 6, 1)
    precomputed = _build_fake_water_balance(start, 4, mode=WaterBalanceDataSource.HISTORICAL, et0_per_day=4.0)
    fake_wb = _FakeWaterBalanceService(result=precomputed)
    service = CropWaterService(water_balance_service=fake_wb)  # type: ignore[arg-type]

    res = asyncio.run(
        service.get_crop_water(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="groundnut",
            start_date=start,
            end_date=start + timedelta(days=3),
            planting_date=start,
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            water_balance=precomputed,
        )
    )
    assert fake_wb.calls == []
    assert res.total_etc_mm == pytest.approx(4 * 4.0 * 0.40)

    with pytest.raises(ValueError, match="data_source_mode"):
        asyncio.run(
            service.get_crop_water(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="groundnut",
                start_date=start,
                end_date=start + timedelta(days=3),
                planting_date=start,
                data_source_mode=WaterBalanceDataSource.FORECAST,
                water_balance=precomputed,
            )
        )


def test_service_rejects_unsupported_crop_before_weather_call():
    fake_wb = _FakeWaterBalanceService()
    service = CropWaterService(water_balance_service=fake_wb)  # type: ignore[arg-type]

    with pytest.raises(UnsupportedCropError, match="ratoon"):
        asyncio.run(
            service.get_crop_water(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="sugarcane",
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 5),
                planting_date=date(2024, 1, 1),
            )
        )
    assert fake_wb.calls == []


def test_service_missing_planting_date_returns_explicit_calendar_status():
    start = date(2024, 6, 1)
    hist_wb = _build_fake_water_balance(start, 3, mode=WaterBalanceDataSource.HISTORICAL, et0_per_day=5.0)
    service = CropWaterService(
        water_balance_service=_FakeWaterBalanceService(result=hist_wb),  # type: ignore[arg-type]
    )

    res = asyncio.run(
        service.get_crop_water(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="wheat",
            start_date=start,
            end_date=start + timedelta(days=2),
            planting_date=None,
        )
    )
    assert res.completeness_flag == "MISSING_CALENDAR"
    assert res.valid_days == 0
    assert res.total_etc_mm is None
    assert all(rec.et0_mm == pytest.approx(5.0) for rec in res.daily_records)
    assert all(rec.kc_value is None for rec in res.daily_records)


@pytest.mark.parametrize(
    "exc",
    [
        ProviderConnectionError("Network unreachable", provider_name="Open-Meteo ERA5"),
        ProviderRateLimitError("Rate limited", provider_name="Open-Meteo ERA5", retry_after_seconds=30.0),
        ProviderAuthenticationError("Invalid API key", provider_name="Open-Meteo ERA5"),
        DataExtractionError("Malformed upstream response", provider_name="Open-Meteo ERA5"),
    ],
)
def test_service_propagates_ingestion_errors(exc):
    service = CropWaterService(
        water_balance_service=_FakeWaterBalanceService(exc=exc),  # type: ignore[arg-type]
    )

    with pytest.raises(type(exc)):
        asyncio.run(
            service.get_crop_water(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="rice",
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 3),
                planting_date=date(2024, 1, 1),
            )
        )
