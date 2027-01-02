"""Open-Meteo Weather Forecast API provider for AgriShield AI."""

from datetime import date, datetime, time as dt_time, timedelta, timezone
from enum import Enum
import math
import time
from types import TracebackType
from typing import Any, Dict, List, Optional, Sequence, Type
import httpx
from pydantic import Field, ValidationError

from app.core.config import Settings, settings
from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    ProviderStatus,
    record_fetch_cache_metadata,
    resolve_normalization_retrieved_at,
)
from app.ingestion.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    SchemaNormalizationError,
)
from app.ingestion.http_client import SharedHttpClient
from app.ingestion.observability import ProviderMetricsRegistry
from app.ingestion.response_cache import BoundedResponseCache, ProviderCacheRegistry
from app.ingestion.retry import NowFn
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.weather import WeatherForecastPoint, WeatherForecastSeries


class ForecastGranularity(str, Enum):
    """Supported temporal resolutions for Open-Meteo forecast queries."""

    HOURLY = "hourly"
    DAILY = "daily"


class OpenMeteoForecastParameters(IngestionParameters):
    """Query parameters tailored for the Open-Meteo Weather Forecast API."""

    granularity: ForecastGranularity = Field(
        default=ForecastGranularity.DAILY,
        description="Forecast temporal granularity: 'hourly' or 'daily'",
    )
    forecast_days: int = Field(
        default=7,
        ge=1,
        le=16,
        description="Forecast horizon length in days when explicit dates are omitted (1 - 16)",
    )


class OpenMeteoForecastProvider(
    BaseIngestionProvider[WeatherForecastSeries, OpenMeteoForecastParameters]
):
    """Asynchronous client and deterministic normalizer for Open-Meteo forecasts.

    Source documentation: https://open-meteo.com/en/docs
    All forecast points are stamped with `DataSourceType.FORECAST` provenance
    and normalized to timezone-aware UTC datetimes.
    """

    HOURLY_VARIABLES: tuple[str, ...] = (
        "temperature_2m",
        "precipitation",
        "precipitation_probability",
        "relative_humidity_2m",
        "wind_speed_10m",
    )
    DAILY_VARIABLES: tuple[str, ...] = (
        "temperature_2m_min",
        "temperature_2m_max",
        "precipitation_sum",
        "precipitation_probability_max",
        "relative_humidity_2m_mean",
        "relative_humidity_2m_min",
        "relative_humidity_2m_max",
        "wind_speed_10m_max",
        "wind_speed_10m_mean",
        "shortwave_radiation_sum",
    )

    EXPECTED_HOURLY_UNITS: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m": "°C",
        "precipitation": "mm",
        "precipitation_probability": "%",
        "relative_humidity_2m": "%",
        "wind_speed_10m": "km/h",
    }
    EXPECTED_DAILY_UNITS: Dict[str, str] = {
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
    }

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        app_settings: Optional[Settings] = None,
        response_cache: Optional[BoundedResponseCache] = None,
        cache_ttl_seconds: Optional[float] = None,
        now_fn: Optional[NowFn] = None,
        metrics_registry: Optional[ProviderMetricsRegistry] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        self._client = client
        self._transport = transport
        self._settings = app_settings or settings
        self._metrics = metrics_registry
        self._circuit_breaker = (
            circuit_breaker
            if circuit_breaker is not None
            else CircuitBreaker(
                provider_key=ProviderCacheRegistry.FORECAST_SCOPE,
                provider_name="Open-Meteo Forecast",
                config=CircuitBreakerConfig.from_settings(self._settings),
            )
        )
        self._cache = (
            response_cache
            if response_cache is not None
            else BoundedResponseCache(max_entries=self._settings.PROVIDER_CACHE_MAX_ENTRIES)
        )
        ttl_seconds = (
            self._settings.WEATHER_FORECAST_CACHE_TTL_SECONDS
            if cache_ttl_seconds is None
            else cache_ttl_seconds
        )
        self._http = SharedHttpClient(
            provider_name=self.provider_name,
            connect_timeout_seconds=self._settings.OPEN_METEO_CONNECT_TIMEOUT_SECONDS,
            read_timeout_seconds=self._settings.OPEN_METEO_READ_TIMEOUT_SECONDS,
            user_agent=self._settings.OPEN_METEO_USER_AGENT,
            client=client,
            transport=transport,
            app_settings=self._settings,
            api_error_extractor=self._extract_api_error_reason,
            rate_limit_message="Open-Meteo rate limit exceeded (HTTP 429).",
            error_reason_keys=("reason",),
            now_fn=now_fn,
            response_cache=self._cache,
            cache_ttl_seconds=ttl_seconds,
            cache_namespace=ProviderCacheRegistry.FORECAST_SCOPE,
            metrics_registry=self._metrics,
            circuit_breaker=self._circuit_breaker,
        )

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        """Return the CircuitBreaker protecting this provider."""
        return self._circuit_breaker

    @property
    def response_cache(self) -> BoundedResponseCache:
        """Return the bounded response cache bound to this provider."""
        return self._cache

    @property
    def telemetry_key(self) -> str:
        return ProviderCacheRegistry.FORECAST_SCOPE

    @property
    def metrics_registry(self) -> Optional[ProviderMetricsRegistry]:
        return self._metrics

    @staticmethod
    def _extract_api_error_reason(payload: Dict[str, Any]) -> Optional[str]:
        if payload.get("error") is True:
            return str(payload.get("reason") or "Unspecified API error")
        return None

    async def __aenter__(self) -> "OpenMeteoForecastProvider":
        await self._http.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        await self._http.__aexit__(exc_type, exc, tb)

    async def aclose(self) -> None:
        """Close any HTTP client owned by this provider without closing caller-injected clients."""
        await self._http.aclose()

    @property
    def provider_name(self) -> str:
        return "Open-Meteo"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.FORECAST

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        # Open-Meteo dynamically blends national/global models per coordinate;
        # no single fixed grid resolution applies across all regions.
        return None

    async def _get_json(
        self,
        query_params: Dict[str, Any],
        *,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """Execute an HTTP GET request against Open-Meteo and return parsed JSON."""
        result = await self._http.get_json_with_metadata(
            self._settings.OPEN_METEO_FORECAST_URL,
            params=query_params,
            use_cache=use_cache,
        )
        record_fetch_cache_metadata(result.cache_metadata)
        return result.payload

    async def verify_access(self) -> ProviderStatus:
        """Verify Open-Meteo endpoint reachability with a lightweight forecast probe."""
        checked_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        probe_params = {
            "latitude": 0.0,
            "longitude": 0.0,
            "hourly": "temperature_2m",
            "forecast_days": 1,
            "timezone": "UTC",
        }

        try:
            await self._get_json(probe_params, use_cache=False)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=True,
                checked_at=checked_at,
                response_time_ms=round(elapsed_ms, 2),
                status_message="Open-Meteo Forecast API is accessible.",
            )
        except IngestionError as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=False,
                checked_at=checked_at,
                response_time_ms=round(elapsed_ms, 2),
                status_message=str(exc),
            )

    def _validate_coordinates(self, params: OpenMeteoForecastParameters) -> tuple[float, float]:
        coords = params.location.coordinates
        if coords is None:
            raise DataExtractionError(
                message="LocationReference must include GeoCoordinate (latitude and longitude) for Open-Meteo queries.",
                provider_name=self.provider_name,
            )
        if not (math.isfinite(coords.latitude) and math.isfinite(coords.longitude)):
            raise DataExtractionError(
                message="Location coordinates must be finite numeric latitude and longitude values.",
                provider_name=self.provider_name,
            )
        return coords.latitude, coords.longitude

    def _build_query_params(self, params: OpenMeteoForecastParameters) -> Dict[str, Any]:
        lat, lon = self._validate_coordinates(params)

        query: Dict[str, Any] = {
            "latitude": lat,
            "longitude": lon,
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
            "timezone": "UTC",
        }

        if params.granularity == ForecastGranularity.HOURLY:
            query["hourly"] = ",".join(self.HOURLY_VARIABLES)
        else:
            query["daily"] = ",".join(self.DAILY_VARIABLES)

        if params.start_time is not None or params.end_time is not None:
            if params.start_time is None or params.end_time is None:
                raise DataExtractionError(
                    message="Both start_time and end_time must be provided when specifying a custom date range.",
                    provider_name=self.provider_name,
                )
            if (
                params.start_time.tzinfo is None
                or params.start_time.tzinfo.utcoffset(params.start_time) is None
                or params.end_time.tzinfo is None
                or params.end_time.tzinfo.utcoffset(params.end_time) is None
            ):
                raise DataExtractionError(
                    message="start_time and end_time must be timezone-aware for Open-Meteo date queries.",
                    provider_name=self.provider_name,
                )
            query["start_date"] = params.start_time.astimezone(timezone.utc).date().isoformat()
            query["end_date"] = params.end_time.astimezone(timezone.utc).date().isoformat()
        else:
            query["forecast_days"] = params.forecast_days

        return query

    async def fetch_raw(self, params: OpenMeteoForecastParameters) -> Dict[str, Any]:
        """Fetch raw forecast JSON from Open-Meteo without normalizing or mutating values."""
        query_params = self._build_query_params(params)
        return await self._get_json(query_params)

    def normalize(
        self,
        raw_data: Any,
        params: OpenMeteoForecastParameters,
        *,
        retrieved_at: Optional[datetime] = None,
    ) -> WeatherForecastSeries:
        """Synchronously validate and normalize raw Open-Meteo JSON into WeatherForecastSeries.

        Daily period note:
            Open-Meteo represents daily forecast buckets as calendar dates (YYYY-MM-DD),
            corresponding to 00:00:00 in the payload timezone. When normalized during an
            intraday run, the current day's 00:00:00 timestamp precedes `reference_time`
            because that day is already underway. Rather than shifting timestamps or
            weakening schema checks, periods earlier than `reference_time` are filtered out.
        """
        if not isinstance(raw_data, dict):
            raise SchemaNormalizationError(
                message="Raw Open-Meteo payload must be a JSON object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        if raw_data.get("error") is True:
            reason = str(raw_data.get("reason") or "Unspecified API error")
            raise SchemaNormalizationError(
                message=f"Cannot normalize Open-Meteo error payload: {reason}",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        source_tz = self._extract_source_timezone(raw_data)
        reference_time = resolve_normalization_retrieved_at(retrieved_at)
        granularity = getattr(params, "granularity", ForecastGranularity.DAILY)

        lat = raw_data.get("latitude")
        lon = raw_data.get("longitude")
        if params.location.coordinates is not None:
            lat = params.location.coordinates.latitude
            lon = params.location.coordinates.longitude
        coord_tag = (
            f"{float(lat):.4f},{float(lon):.4f}"
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float))
            else "unknown"
        )

        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=reference_time,
            source_record_id=f"open-meteo:{granularity.value}:{coord_tag}",
            spatial_resolution_m=self.default_spatial_resolution_m,
            confidence_score=None,
        )

        resolved_location = self._resolve_location_with_elevation(params.location, raw_data)

        if granularity == ForecastGranularity.HOURLY:
            points = self._normalize_hourly(
                raw_data, resolved_location, source_tz, reference_time, metadata
            )
        else:
            points = self._normalize_daily(
                raw_data, resolved_location, source_tz, reference_time, metadata
            )

        if not points:
            raise SchemaNormalizationError(
                message="No valid non-expired forecast periods remain after filtering against the reference timestamp.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        series_id = (
            f"open-meteo-{granularity.value}-{coord_tag}-"
            f"{reference_time.strftime('%Y%m%dT%H%M%SZ')}"
        )

        try:
            return WeatherForecastSeries(
                series_id=series_id,
                generated_at=reference_time,
                location=resolved_location,
                points=points,
                source=metadata,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message="Normalized Open-Meteo forecast series failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

    @staticmethod
    def _resolve_location_with_elevation(
        location: LocationReference,
        raw_data: Dict[str, Any],
    ) -> LocationReference:
        coords = location.coordinates
        if coords is None or coords.elevation_m is not None:
            return location
        raw_elevation = raw_data.get("elevation")
        if (
            raw_elevation is None
            or isinstance(raw_elevation, bool)
            or not isinstance(raw_elevation, (int, float))
        ):
            return location
        elevation_m = float(raw_elevation)
        if not math.isfinite(elevation_m):
            return location
        updated_coords = GeoCoordinate(
            latitude=coords.latitude,
            longitude=coords.longitude,
            elevation_m=elevation_m,
        )
        return location.model_copy(update={"coordinates": updated_coords})

    def _extract_source_timezone(self, raw_data: Dict[str, Any]) -> timezone:
        offset_seconds = raw_data.get("utc_offset_seconds")
        if isinstance(offset_seconds, bool) or not isinstance(offset_seconds, int):
            raise SchemaNormalizationError(
                message="Missing or invalid 'utc_offset_seconds' integer in Open-Meteo payload.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        try:
            return timezone(timedelta(seconds=offset_seconds))
        except ValueError as exc:
            raise SchemaNormalizationError(
                message=f"Out-of-range 'utc_offset_seconds' value: {offset_seconds}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            ) from exc

    def _validate_units_and_arrays(
        self,
        raw_data: Dict[str, Any],
        block_key: str,
        units_key: str,
        expected_units: Dict[str, str],
        required_keys: Sequence[str],
        optional_keys: Sequence[str],
    ) -> tuple[Dict[str, List[Any]], int]:
        block = raw_data.get(block_key)
        units = raw_data.get(units_key)

        if not isinstance(block, dict) or not isinstance(units, dict):
            raise SchemaNormalizationError(
                message=f"Open-Meteo payload must include '{block_key}' and '{units_key}' objects.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        for key in required_keys:
            if key not in block:
                raise SchemaNormalizationError(
                    message=f"Missing required field '{block_key}.{key}' in Open-Meteo payload.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if key not in units:
                raise SchemaNormalizationError(
                    message=f"Missing required unit '{units_key}.{key}' in Open-Meteo payload.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )

        for key, expected_unit in expected_units.items():
            if key in units and units[key] != expected_unit:
                raise SchemaNormalizationError(
                    message=(
                        f"Incompatible unit for '{units_key}.{key}': "
                        f"expected '{expected_unit}', got '{units[key]}'."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )

        series_length: Optional[int] = None
        present_arrays: Dict[str, List[Any]] = {}

        for key in (*required_keys, *optional_keys):
            if key not in block:
                continue
            values = block[key]
            if not isinstance(values, list):
                raise SchemaNormalizationError(
                    message=f"Field '{block_key}.{key}' must be a list.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if series_length is None:
                series_length = len(values)
            elif len(values) != series_length:
                raise SchemaNormalizationError(
                    message=(
                        f"Mismatched array lengths in '{block_key}': "
                        f"'{key}' has length {len(values)}, expected {series_length}."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            present_arrays[key] = values

        if series_length is None or series_length == 0:
            raise SchemaNormalizationError(
                message=f"Open-Meteo '{block_key}' arrays contain no forecast entries.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        return present_arrays, series_length

    def _parse_required_float(
        self,
        value: Any,
        field_name: str,
        index: int,
        raw_data: Dict[str, Any],
    ) -> float:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SchemaNormalizationError(
                message=f"Missing or non-numeric required value for '{field_name}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise SchemaNormalizationError(
                message=f"Non-finite value for '{field_name}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        return numeric

    def _parse_optional_float(
        self,
        array: Optional[List[Any]],
        field_name: str,
        index: int,
        raw_data: Dict[str, Any],
    ) -> Optional[float]:
        if array is None:
            return None
        value = array[index]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SchemaNormalizationError(
                message=f"Invalid non-numeric optional value for '{field_name}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise SchemaNormalizationError(
                message=f"Non-finite optional value for '{field_name}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        return numeric

    def _parse_hourly_timestamp(
        self,
        raw_time: Any,
        source_tz: timezone,
        index: int,
        raw_data: Dict[str, Any],
    ) -> datetime:
        if not isinstance(raw_time, str):
            raise SchemaNormalizationError(
                message=f"Invalid hourly timestamp at index {index}: expected ISO-8601 string.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        try:
            parsed = datetime.fromisoformat(raw_time)
        except ValueError as exc:
            raise SchemaNormalizationError(
                message=f"Unparseable hourly ISO-8601 timestamp '{raw_time}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            ) from exc

        if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
            parsed = parsed.replace(tzinfo=source_tz)
        return parsed.astimezone(timezone.utc)

    def _parse_daily_timestamp(
        self,
        raw_date: Any,
        source_tz: timezone,
        index: int,
        raw_data: Dict[str, Any],
    ) -> datetime:
        if not isinstance(raw_date, str):
            raise SchemaNormalizationError(
                message=f"Invalid daily date string at index {index}: expected YYYY-MM-DD.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        try:
            parsed_date = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise SchemaNormalizationError(
                message=f"Unparseable daily ISO date '{raw_date}' at index {index}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            ) from exc

        return datetime.combine(parsed_date, dt_time.min, tzinfo=source_tz).astimezone(timezone.utc)

    def _normalize_hourly(
        self,
        raw_data: Dict[str, Any],
        location: LocationReference,
        source_tz: timezone,
        reference_time: datetime,
        metadata: DataSourceMetadata,
    ) -> List[WeatherForecastPoint]:
        arrays, length = self._validate_units_and_arrays(
            raw_data=raw_data,
            block_key="hourly",
            units_key="hourly_units",
            expected_units=self.EXPECTED_HOURLY_UNITS,
            required_keys=("time", "temperature_2m", "precipitation"),
            optional_keys=("precipitation_probability", "relative_humidity_2m", "wind_speed_10m"),
        )

        points: List[WeatherForecastPoint] = []
        times = arrays["time"]
        temps = arrays["temperature_2m"]
        precips = arrays["precipitation"]
        precip_probs = arrays.get("precipitation_probability")
        humidities = arrays.get("relative_humidity_2m")
        winds = arrays.get("wind_speed_10m")

        for i in range(length):
            target_time_utc = self._parse_hourly_timestamp(times[i], source_tz, i, raw_data)
            if target_time_utc < reference_time:
                continue

            temp_c = self._parse_required_float(temps[i], "hourly.temperature_2m", i, raw_data)
            precip_mm = self._parse_required_float(precips[i], "hourly.precipitation", i, raw_data)
            precip_prob = self._parse_optional_float(
                precip_probs, "hourly.precipitation_probability", i, raw_data
            )
            humidity = self._parse_optional_float(
                humidities, "hourly.relative_humidity_2m", i, raw_data
            )
            wind_kmh = self._parse_optional_float(winds, "hourly.wind_speed_10m", i, raw_data)

            lead_time_hours = int((target_time_utc - reference_time).total_seconds() // 3600)

            try:
                point = WeatherForecastPoint(
                    forecast_generated_at=reference_time,
                    forecast_target_time=target_time_utc,
                    lead_time_hours=lead_time_hours,
                    location=location,
                    # Hourly forecasts provide a single 2m air temperature; map identically
                    # without fabricating diurnal spread.
                    temp_min_c=temp_c,
                    temp_max_c=temp_c,
                    expected_rainfall_mm=precip_mm,
                    rainfall_probability_pct=precip_prob,
                    relative_humidity_pct=humidity,
                    wind_speed_kmh=wind_kmh,
                    source=metadata,
                )
            except ValidationError as exc:
                raise SchemaNormalizationError(
                    message=f"Hourly forecast point at index {i} failed schema validation.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                    validation_errors=exc.errors(),
                ) from exc

            points.append(point)

        return points

    def _normalize_daily(
        self,
        raw_data: Dict[str, Any],
        location: LocationReference,
        source_tz: timezone,
        reference_time: datetime,
        metadata: DataSourceMetadata,
    ) -> List[WeatherForecastPoint]:
        arrays, length = self._validate_units_and_arrays(
            raw_data=raw_data,
            block_key="daily",
            units_key="daily_units",
            expected_units=self.EXPECTED_DAILY_UNITS,
            required_keys=("time", "temperature_2m_min", "temperature_2m_max", "precipitation_sum"),
            optional_keys=(
                "precipitation_probability_max",
                "relative_humidity_2m_mean",
                "relative_humidity_2m_min",
                "relative_humidity_2m_max",
                "wind_speed_10m_max",
                "wind_speed_10m_mean",
                "shortwave_radiation_sum",
            ),
        )

        points: List[WeatherForecastPoint] = []
        times = arrays["time"]
        temp_mins = arrays["temperature_2m_min"]
        temp_maxs = arrays["temperature_2m_max"]
        precips = arrays["precipitation_sum"]
        precip_probs = arrays.get("precipitation_probability_max")
        humidities = arrays.get("relative_humidity_2m_mean")
        humidity_mins = arrays.get("relative_humidity_2m_min")
        humidity_maxs = arrays.get("relative_humidity_2m_max")
        winds = arrays.get("wind_speed_10m_max")
        wind_means = arrays.get("wind_speed_10m_mean")
        radiations = arrays.get("shortwave_radiation_sum")

        for i in range(length):
            target_time_utc = self._parse_daily_timestamp(times[i], source_tz, i, raw_data)
            if target_time_utc < reference_time:
                continue

            t_min = self._parse_required_float(
                temp_mins[i], "daily.temperature_2m_min", i, raw_data
            )
            t_max = self._parse_required_float(
                temp_maxs[i], "daily.temperature_2m_max", i, raw_data
            )
            precip_mm = self._parse_required_float(
                precips[i], "daily.precipitation_sum", i, raw_data
            )
            precip_prob = self._parse_optional_float(
                precip_probs, "daily.precipitation_probability_max", i, raw_data
            )
            humidity = self._parse_optional_float(
                humidities, "daily.relative_humidity_2m_mean", i, raw_data
            )
            humidity_min = self._parse_optional_float(
                humidity_mins, "daily.relative_humidity_2m_min", i, raw_data
            )
            humidity_max = self._parse_optional_float(
                humidity_maxs, "daily.relative_humidity_2m_max", i, raw_data
            )
            wind_kmh = self._parse_optional_float(winds, "daily.wind_speed_10m_max", i, raw_data)
            wind_mean_kmh = self._parse_optional_float(
                wind_means, "daily.wind_speed_10m_mean", i, raw_data
            )
            radiation_mj_m2 = self._parse_optional_float(
                radiations, "daily.shortwave_radiation_sum", i, raw_data
            )

            lead_time_hours = int((target_time_utc - reference_time).total_seconds() // 3600)

            try:
                point = WeatherForecastPoint(
                    forecast_generated_at=reference_time,
                    forecast_target_time=target_time_utc,
                    lead_time_hours=lead_time_hours,
                    location=location,
                    temp_min_c=t_min,
                    temp_max_c=t_max,
                    expected_rainfall_mm=precip_mm,
                    rainfall_probability_pct=precip_prob,
                    relative_humidity_pct=humidity,
                    relative_humidity_min_pct=humidity_min,
                    relative_humidity_max_pct=humidity_max,
                    wind_speed_kmh=wind_kmh,
                    wind_speed_mean_kmh=wind_mean_kmh,
                    solar_radiation_mj_m2=radiation_mj_m2,
                    source=metadata,
                )
            except ValidationError as exc:
                raise SchemaNormalizationError(
                    message=f"Daily forecast point at index {i} failed schema validation.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                    validation_errors=exc.errors(),
                ) from exc

            points.append(point)

        return points
