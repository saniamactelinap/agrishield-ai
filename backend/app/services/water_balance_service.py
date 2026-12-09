"""Application service orchestrating FAO-56 daily ET0 and atmospheric P - ET0 balances."""

from datetime import date as dt_date, datetime, timezone
from typing import Any, Callable, List, Optional, Sequence

from app.ingestion.providers.weather import Era5Granularity, ForecastGranularity
from app.schemas.common import DataSourceMetadata, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.water_balance import (
    DailyEt0Result,
    PeriodWaterBalance,
    WaterBalanceDataSource,
)
from app.services.water_balance.et0 import evaluate_daily_et0, kmh_to_ms
from app.services.water_balance.rainfall_balance import (
    DailyRainfallRecord,
    calculate_period_rainfall_balance,
)
from app.services.weather_service import WeatherService


OPEN_METEO_WIND_MEASUREMENT_HEIGHT_M: float = 10.0
OPEN_METEO_MAX_FORECAST_HORIZON_DAYS: int = 16


class WaterBalanceService:
    """Coordinates weather retrieval, FAO-56 ET0 calculation, and rainfall balance aggregation.

    Strictly separates historical reanalysis (`DataSourceType.REANALYSIS`) from
    forward forecasts (`DataSourceType.FORECAST`) and never fabricates missing inputs.
    """

    def __init__(self, weather_service: Optional[WeatherService] = None) -> None:
        self._weather_service: WeatherService = weather_service or WeatherService()

    @property
    def weather_service(self) -> WeatherService:
        """Return the underlying WeatherService dependency."""
        return self._weather_service

    async def get_water_balance(
        self,
        *,
        latitude: float,
        longitude: float,
        start_date: dt_date,
        end_date: dt_date,
        data_source_mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
        elevation_m: Optional[float] = None,
        state_id: Optional[str] = None,
        state_name: Optional[str] = None,
        district_id: Optional[str] = None,
        district_name: Optional[str] = None,
        block_id: Optional[str] = None,
        block_name: Optional[str] = None,
        village_id: Optional[str] = None,
        village_name: Optional[str] = None,
        lgd_code: Optional[int] = None,
        verify_first: bool = False,
    ) -> PeriodWaterBalance:
        """Compute daily FAO-56 ET0 and cumulative atmospheric P - ET0 balance over [start_date, end_date]."""
        if end_date < start_date:
            raise ValueError(
                f"end_date ({end_date.isoformat()}) cannot precede start_date ({start_date.isoformat()})."
            )

        if data_source_mode == WaterBalanceDataSource.HISTORICAL:
            series = await self._weather_service.get_historical_weather(
                latitude=latitude,
                longitude=longitude,
                start_date=start_date,
                end_date=end_date,
                granularity=Era5Granularity.DAILY,
                state_id=state_id,
                state_name=state_name,
                district_id=district_id,
                district_name=district_name,
                block_id=block_id,
                block_name=block_name,
                village_id=village_id,
                village_name=village_name,
                lgd_code=lgd_code,
                verify_first=verify_first,
            )
            return self._compute_period_balance(
                points=series.points,
                series_location=series.location,
                series_source=series.source,
                data_source_mode=WaterBalanceDataSource.HISTORICAL,
                start_date=start_date,
                end_date=end_date,
                elevation_override_m=elevation_m,
                date_getter=lambda pt: pt.timestamp.astimezone(timezone.utc).date(),
                rain_getter=lambda pt: pt.rainfall_mm,
            )

        if data_source_mode == WaterBalanceDataSource.FORECAST:
            today_utc = datetime.now(timezone.utc).date()
            if start_date < today_utc:
                raise ValueError(
                    f"Forecast start_date ({start_date.isoformat()}) cannot precede current UTC date "
                    f"({today_utc.isoformat()}); use historical mode for past dates."
                )
            horizon_days = (end_date - today_utc).days + 1
            if horizon_days > OPEN_METEO_MAX_FORECAST_HORIZON_DAYS:
                raise ValueError(
                    f"Forecast end_date ({end_date.isoformat()}) exceeds supported "
                    f"{OPEN_METEO_MAX_FORECAST_HORIZON_DAYS}-day forecast horizon."
                )

            forecast_result = await self._weather_service.get_forecast(
                latitude=latitude,
                longitude=longitude,
                granularity=ForecastGranularity.DAILY,
                forecast_days=horizon_days,
                state_id=state_id,
                state_name=state_name,
                district_id=district_id,
                district_name=district_name,
                block_id=block_id,
                block_name=block_name,
                village_id=village_id,
                village_name=village_name,
                lgd_code=lgd_code,
                verify_first=verify_first,
            )
            series = forecast_result.data
            return self._compute_period_balance(
                points=series.points,
                series_location=series.location,
                series_source=series.source,
                data_source_mode=WaterBalanceDataSource.FORECAST,
                start_date=start_date,
                end_date=end_date,
                elevation_override_m=elevation_m,
                date_getter=lambda pt: pt.forecast_target_time.astimezone(timezone.utc).date(),
                rain_getter=lambda pt: pt.expected_rainfall_mm,
            )

        raise ValueError(f"Unsupported water balance data_source_mode: {data_source_mode!r}")

    def _resolve_point_elevation(
        self,
        *,
        elevation_override_m: Optional[float],
        point_location: LocationReference,
        series_location: LocationReference,
    ) -> Optional[float]:
        if elevation_override_m is not None:
            return elevation_override_m
        if point_location.coordinates is not None and point_location.coordinates.elevation_m is not None:
            return point_location.coordinates.elevation_m
        if series_location.coordinates is not None:
            return series_location.coordinates.elevation_m
        return None

    @staticmethod
    def _attach_elevation_to_location(
        location: LocationReference,
        elevation_m: Optional[float],
    ) -> LocationReference:
        if (
            elevation_m is None
            or location.coordinates is None
            or location.coordinates.elevation_m is not None
        ):
            return location
        updated_coords = GeoCoordinate(
            latitude=location.coordinates.latitude,
            longitude=location.coordinates.longitude,
            elevation_m=elevation_m,
        )
        return location.model_copy(update={"coordinates": updated_coords})

    def _compute_period_balance(
        self,
        *,
        points: Sequence[Any],
        series_location: LocationReference,
        series_source: Any,
        data_source_mode: WaterBalanceDataSource,
        start_date: dt_date,
        end_date: dt_date,
        elevation_override_m: Optional[float],
        date_getter: Any,
        rain_getter: Any,
    ) -> PeriodWaterBalance:
        coords = series_location.coordinates
        if coords is None:
            raise ValueError("Weather series location must include GeoCoordinate.")

        rainfall_records: List[DailyRainfallRecord] = []
        et0_results: List[DailyEt0Result] = []
        seen_dates: set[dt_date] = set()

        for pt in points:
            target_date = date_getter(pt)
            if target_date < start_date or target_date > end_date:
                continue
            if target_date in seen_dates:
                raise ValueError(
                    f"Duplicate {data_source_mode.value} daily weather record for date {target_date.isoformat()}."
                )
            seen_dates.add(target_date)

            resolved_elev = self._resolve_point_elevation(
                elevation_override_m=elevation_override_m,
                point_location=pt.location,
                series_location=series_location,
            )
            wind_ms = (
                kmh_to_ms(pt.wind_speed_mean_kmh)
                if pt.wind_speed_mean_kmh is not None
                else None
            )

            et0_res = evaluate_daily_et0(
                target_date=target_date,
                latitude_deg=coords.latitude,
                elevation_m=resolved_elev,
                temp_min_c=pt.temp_min_c,
                temp_max_c=pt.temp_max_c,
                wind_speed_ms=wind_ms,
                wind_measurement_height_m=OPEN_METEO_WIND_MEASUREMENT_HEIGHT_M,
                rh_min_pct=pt.relative_humidity_min_pct,
                rh_max_pct=pt.relative_humidity_max_pct,
                rh_mean_pct=pt.relative_humidity_pct,
                solar_radiation_mj_m2=pt.solar_radiation_mj_m2,
                source=pt.source,
            )
            et0_results.append(et0_res)
            rainfall_records.append(DailyRainfallRecord(date=target_date, rainfall_mm=rain_getter(pt)))

        location_out = self._attach_elevation_to_location(series_location, elevation_override_m)
        assessment_id = (
            f"wb-{data_source_mode.value}-{coords.latitude:.4f},{coords.longitude:.4f}-"
            f"{start_date.isoformat()}_{end_date.isoformat()}"
        )
        return calculate_period_rainfall_balance(
            assessment_id=assessment_id,
            location=location_out,
            data_source_mode=data_source_mode,
            start_date=start_date,
            end_date=end_date,
            rainfall_records=rainfall_records,
            et0_results=et0_results,
            source=series_source,
        )
