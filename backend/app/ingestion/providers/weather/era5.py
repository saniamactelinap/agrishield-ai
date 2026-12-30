"""Open-Meteo Historical Weather API (ERA5) provider for AgriShield AI."""

from datetime import date, datetime, time as dt_time, timedelta, timezone
from enum import Enum
import math
import time
from typing import Any, Dict, List, Optional, Sequence
import httpx
from pydantic import Field, ValidationError, field_validator, model_validator

from app.core.config import Settings, settings
from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    ProviderStatus,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    SchemaNormalizationError,
)
from app.ingestion.providers.weather.open_meteo import OpenMeteoForecastProvider
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.location import LocationReference
from app.schemas.weather import HistoricalWeatherPoint, HistoricalWeatherSeries


ERA5_MIN_START_DATE = date(1940, 1, 1)
ERA5_SPATIAL_RESOLUTION_M = 25000.0


class Era5Granularity(str, Enum):
    """Supported temporal resolutions for ERA5 historical weather queries."""

    HOURLY = "hourly"
    DAILY = "daily"


class Era5Dataset(str, Enum):
    """Supported reanalysis dataset identifiers on Open-Meteo Archive API."""

    ERA5 = "era5"


class Era5Parameters(IngestionParameters):
    """Validated query parameters for Open-Meteo ERA5 historical weather queries."""

    start_date: date = Field(
        ...,
        description="Inclusive historical start date in YYYY-MM-DD format (from 1940-01-01 onward)",
    )
    end_date: date = Field(
        ...,
        description="Inclusive historical end date in YYYY-MM-DD format (not in the future)",
    )
    granularity: Era5Granularity = Field(
        default=Era5Granularity.DAILY,
        description="Historical temporal granularity: 'hourly' or 'daily'",
    )
    dataset: Era5Dataset = Field(
        default=Era5Dataset.ERA5,
        description="Reanalysis dataset model identifier (initially ERA5)",
    )

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def enforce_date_only_input(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            raise ValueError(
                "Expected a calendar date (YYYY-MM-DD), not a datetime object."
            )
        if isinstance(value, (int, float, bool)):
            raise ValueError(
                "Expected an ISO-8601 date string (YYYY-MM-DD) or date object."
            )
        return value

    @model_validator(mode="after")
    def validate_era5_parameters(self) -> "Era5Parameters":
        coords = self.location.coordinates
        if coords is None:
            raise ValueError(
                "LocationReference must include valid GeoCoordinate (latitude and longitude) for ERA5 queries."
            )
        if not (math.isfinite(coords.latitude) and math.isfinite(coords.longitude)):
            raise ValueError(
                "Location coordinates must contain finite numeric latitude and longitude values."
            )

        if self.start_date < ERA5_MIN_START_DATE:
            raise ValueError(
                f"start_date ({self.start_date}) precedes ERA5 availability ({ERA5_MIN_START_DATE})."
            )
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})."
            )

        today_utc = datetime.now(timezone.utc).date()
        if self.end_date > today_utc:
            raise ValueError(
                f"end_date ({self.end_date}) cannot be in the future for historical reanalysis."
            )
        return self


class Era5HistoricalWeatherProvider(
    BaseIngestionProvider[HistoricalWeatherSeries, Era5Parameters]
):
    """Asynchronous client and normalizer for Open-Meteo Historical Weather API (ERA5).

    Documentation: https://open-meteo.com/en/docs/historical-weather-api
    Returns `HistoricalWeatherSeries` stamped with `DataSourceType.REANALYSIS` provenance.
    """

    HOURLY_VARIABLES: tuple[str, ...] = (
        "temperature_2m",
        "relative_humidity_2m",
        "precipitation",
        "wind_speed_10m",
    )
    DAILY_VARIABLES: tuple[str, ...] = (
        "temperature_2m_max",
        "temperature_2m_min",
        "precipitation_sum",
        "precipitation_hours",
        "wind_speed_10m_max",
        "wind_speed_10m_mean",
        "relative_humidity_2m_mean",
        "relative_humidity_2m_min",
        "relative_humidity_2m_max",
        "shortwave_radiation_sum",
    )

    EXPECTED_HOURLY_UNITS: Dict[str, str] = {
        "time": "iso8601",
        "temperature_2m": "°C",
        "relative_humidity_2m": "%",
        "precipitation": "mm",
        "wind_speed_10m": "km/h",
    }
    EXPECTED_DAILY_UNITS: Dict[str, str] = {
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
        "shortwave_radiation_sum": "MJ/m²",
    }

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        app_settings: Optional[Settings] = None,
    ) -> None:
        self._client = client
        self._transport = transport
        self._settings = app_settings or settings

    @property
    def provider_name(self) -> str:
        return "Open-Meteo"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.REANALYSIS

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        return ERA5_SPATIAL_RESOLUTION_M

    def _build_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self._settings.OPEN_METEO_CONNECT_TIMEOUT_SECONDS,
            read=self._settings.OPEN_METEO_READ_TIMEOUT_SECONDS,
            write=self._settings.OPEN_METEO_READ_TIMEOUT_SECONDS,
            pool=self._settings.OPEN_METEO_CONNECT_TIMEOUT_SECONDS,
        )

    def _build_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self._settings.OPEN_METEO_USER_AGENT,
            "Accept": "application/json",
        }

    def _create_managed_client(self) -> httpx.AsyncClient:
        client_kwargs: Dict[str, Any] = {
            "timeout": self._build_timeout(),
            "headers": self._build_headers(),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        return httpx.AsyncClient(**client_kwargs)

    async def _get_json(self, query_params: Dict[str, Any]) -> Dict[str, Any]:
        """Execute an HTTP GET request against the Open-Meteo Archive API."""
        url = self._settings.OPEN_METEO_ARCHIVE_URL
        try:
            if self._client is not None:
                response = await self._client.get(
                    url,
                    params=query_params,
                    timeout=self._build_timeout(),
                    headers=self._build_headers(),
                )
            else:
                async with self._create_managed_client() as client:
                    response = await client.get(url, params=query_params)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                message=f"Request to Open-Meteo Archive API timed out: {exc}",
                provider_name=self.provider_name,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(
                message=f"Network failure while contacting Open-Meteo Archive API: {exc}",
                provider_name=self.provider_name,
            ) from exc

        return self._handle_response(response)

    def _handle_response(self, response: httpx.Response) -> Dict[str, Any]:
        status_code = response.status_code

        if status_code in (401, 403):
            raise ProviderAuthenticationError(
                message=f"Authentication or authorization failed (HTTP {status_code}).",
                provider_name=self.provider_name,
                details={"status_code": status_code},
            )

        if status_code == 429:
            retry_after = self._parse_retry_after(response.headers.get("Retry-After"))
            raise ProviderRateLimitError(
                message="Open-Meteo Archive API rate limit exceeded (HTTP 429).",
                provider_name=self.provider_name,
                retry_after_seconds=retry_after,
                details={"status_code": status_code},
            )

        if status_code >= 400:
            reason = self._extract_error_reason(response)
            raise DataExtractionError(
                message=f"Open-Meteo Archive API request failed (HTTP {status_code}): {reason}",
                provider_name=self.provider_name,
                details={"status_code": status_code, "reason": reason},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise DataExtractionError(
                message="Open-Meteo Archive API returned invalid JSON.",
                provider_name=self.provider_name,
            ) from exc

        if not isinstance(payload, dict):
            raise DataExtractionError(
                message="Open-Meteo Archive API response JSON must be an object.",
                provider_name=self.provider_name,
            )

        if payload.get("error") is True:
            reason = str(payload.get("reason") or "Unspecified API error")
            raise DataExtractionError(
                message=f"Open-Meteo Archive API returned an error: {reason}",
                provider_name=self.provider_name,
                details={"reason": reason},
            )

        return payload

    @staticmethod
    def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
        if not header_value:
            return None
        try:
            seconds = float(header_value.strip())
            return seconds if seconds >= 0.0 else None
        except ValueError:
            return None

    @staticmethod
    def _extract_error_reason(response: httpx.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("reason"):
                return str(payload["reason"])
        except ValueError:
            pass
        text = response.text.strip()
        return text if text else f"HTTP {response.status_code}"

    async def verify_access(self) -> ProviderStatus:
        """Verify Open-Meteo Archive API reachability with a minimal historical probe."""
        checked_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        probe_params = {
            "latitude": 0.0,
            "longitude": 0.0,
            "start_date": "2020-01-01",
            "end_date": "2020-01-01",
            "daily": "temperature_2m_max",
            "models": Era5Dataset.ERA5.value,
            "timezone": "UTC",
        }

        try:
            await self._get_json(probe_params)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=True,
                checked_at=checked_at,
                response_time_ms=round(elapsed_ms, 2),
                status_message="Open-Meteo Historical Archive API (ERA5) is accessible.",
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

    def _build_query_params(self, params: Era5Parameters) -> Dict[str, Any]:
        coords = params.location.coordinates
        if coords is None:
            raise DataExtractionError(
                message="LocationReference must include valid GeoCoordinate (latitude and longitude).",
                provider_name=self.provider_name,
            )

        query: Dict[str, Any] = {
            "latitude": coords.latitude,
            "longitude": coords.longitude,
            "start_date": params.start_date.isoformat(),
            "end_date": params.end_date.isoformat(),
            "models": params.dataset.value,
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
            "timezone": "UTC",
        }

        if params.granularity == Era5Granularity.HOURLY:
            query["hourly"] = ",".join(self.HOURLY_VARIABLES)
        else:
            query["daily"] = ",".join(self.DAILY_VARIABLES)

        return query

    async def fetch_raw(self, params: Era5Parameters) -> Dict[str, Any]:
        """Fetch raw historical reanalysis JSON from Open-Meteo Archive API."""
        query_params = self._build_query_params(params)
        return await self._get_json(query_params)

    def normalize(
        self,
        raw_data: Any,
        params: Era5Parameters,
    ) -> HistoricalWeatherSeries:
        """Synchronously validate and normalize ERA5 JSON into HistoricalWeatherSeries."""
        if not isinstance(raw_data, dict):
            raise SchemaNormalizationError(
                message="Raw Open-Meteo Archive payload must be a JSON object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        if raw_data.get("error") is True:
            reason = str(raw_data.get("reason") or "Unspecified API error")
            raise SchemaNormalizationError(
                message=f"Cannot normalize Open-Meteo Archive error payload: {reason}",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        source_tz = self._extract_source_timezone(raw_data)
        retrieved_at = datetime.now(timezone.utc)

        coords = params.location.coordinates
        coord_tag = (
            f"{coords.latitude:.4f},{coords.longitude:.4f}"
            if coords is not None
            else "unknown"
        )

        spatial_resolution_m = (
            ERA5_SPATIAL_RESOLUTION_M
            if params.dataset == Era5Dataset.ERA5
            else None
        )

        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=retrieved_at,
            source_record_id=(
                f"open-meteo:{params.dataset.value}:{params.granularity.value}:{coord_tag}"
            ),
            spatial_resolution_m=spatial_resolution_m,
            confidence_score=None,
        )

        resolved_location = OpenMeteoForecastProvider._resolve_location_with_elevation(
            params.location, raw_data
        )

        if params.granularity == Era5Granularity.HOURLY:
            points = self._normalize_hourly(raw_data, resolved_location, source_tz, metadata)
        else:
            points = self._normalize_daily(raw_data, resolved_location, source_tz, metadata)

        if not points:
            raise SchemaNormalizationError(
                message="No historical reanalysis weather points found in payload.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        series_id = (
            f"open-meteo-{params.dataset.value}-{params.granularity.value}-"
            f"{coord_tag}-{params.start_date.isoformat()}_{params.end_date.isoformat()}"
        )

        try:
            return HistoricalWeatherSeries(
                series_id=series_id,
                dataset=params.dataset.value.upper(),
                granularity=params.granularity.value,
                start_date=params.start_date,
                end_date=params.end_date,
                location=resolved_location,
                points=points,
                source=metadata,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message="Normalized ERA5 historical weather series failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

    def _extract_source_timezone(self, raw_data: Dict[str, Any]) -> timezone:
        offset_seconds = raw_data.get("utc_offset_seconds")
        if isinstance(offset_seconds, bool) or not isinstance(offset_seconds, int):
            raise SchemaNormalizationError(
                message="Missing or invalid 'utc_offset_seconds' integer in ERA5 payload.",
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
                message=f"ERA5 payload must include '{block_key}' and '{units_key}' objects.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        for key in required_keys:
            if key not in block:
                raise SchemaNormalizationError(
                    message=f"Missing required field '{block_key}.{key}' in ERA5 payload.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if key not in units:
                raise SchemaNormalizationError(
                    message=f"Missing required unit '{units_key}.{key}' in ERA5 payload.",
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
                message=f"ERA5 '{block_key}' arrays contain no historical entries.",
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
        metadata: DataSourceMetadata,
    ) -> List[HistoricalWeatherPoint]:
        arrays, length = self._validate_units_and_arrays(
            raw_data=raw_data,
            block_key="hourly",
            units_key="hourly_units",
            expected_units=self.EXPECTED_HOURLY_UNITS,
            required_keys=("time", "temperature_2m", "precipitation"),
            optional_keys=("relative_humidity_2m", "wind_speed_10m"),
        )

        points: List[HistoricalWeatherPoint] = []
        times = arrays["time"]
        temps = arrays["temperature_2m"]
        precips = arrays["precipitation"]
        humidities = arrays.get("relative_humidity_2m")
        winds = arrays.get("wind_speed_10m")

        for i in range(length):
            timestamp_utc = self._parse_hourly_timestamp(times[i], source_tz, i, raw_data)
            temp_c = self._parse_required_float(temps[i], "hourly.temperature_2m", i, raw_data)
            precip_mm = self._parse_required_float(precips[i], "hourly.precipitation", i, raw_data)
            humidity = self._parse_optional_float(
                humidities, "hourly.relative_humidity_2m", i, raw_data
            )
            wind_kmh = self._parse_optional_float(winds, "hourly.wind_speed_10m", i, raw_data)

            try:
                point = HistoricalWeatherPoint(
                    timestamp=timestamp_utc,
                    location=location,
                    temperature_c=temp_c,
                    relative_humidity_pct=humidity,
                    rainfall_mm=precip_mm,
                    wind_speed_kmh=wind_kmh,
                    source=metadata,
                )
            except ValidationError as exc:
                raise SchemaNormalizationError(
                    message=f"Hourly ERA5 point at index {i} failed schema validation.",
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
        metadata: DataSourceMetadata,
    ) -> List[HistoricalWeatherPoint]:
        arrays, length = self._validate_units_and_arrays(
            raw_data=raw_data,
            block_key="daily",
            units_key="daily_units",
            expected_units=self.EXPECTED_DAILY_UNITS,
            required_keys=("time", "temperature_2m_max", "temperature_2m_min", "precipitation_sum"),
            optional_keys=(
                "precipitation_hours",
                "wind_speed_10m_max",
                "wind_speed_10m_mean",
                "relative_humidity_2m_mean",
                "relative_humidity_2m_min",
                "relative_humidity_2m_max",
                "shortwave_radiation_sum",
            ),
        )

        points: List[HistoricalWeatherPoint] = []
        times = arrays["time"]
        temp_maxs = arrays["temperature_2m_max"]
        temp_mins = arrays["temperature_2m_min"]
        precips = arrays["precipitation_sum"]
        precip_hours = arrays.get("precipitation_hours")
        winds = arrays.get("wind_speed_10m_max")
        wind_means = arrays.get("wind_speed_10m_mean")
        humidities = arrays.get("relative_humidity_2m_mean")
        humidity_mins = arrays.get("relative_humidity_2m_min")
        humidity_maxs = arrays.get("relative_humidity_2m_max")
        radiations = arrays.get("shortwave_radiation_sum")

        for i in range(length):
            timestamp_utc = self._parse_daily_timestamp(times[i], source_tz, i, raw_data)
            t_max = self._parse_required_float(
                temp_maxs[i], "daily.temperature_2m_max", i, raw_data
            )
            t_min = self._parse_required_float(
                temp_mins[i], "daily.temperature_2m_min", i, raw_data
            )
            precip_mm = self._parse_required_float(
                precips[i], "daily.precipitation_sum", i, raw_data
            )
            p_hours = self._parse_optional_float(
                precip_hours, "daily.precipitation_hours", i, raw_data
            )
            wind_kmh = self._parse_optional_float(winds, "daily.wind_speed_10m_max", i, raw_data)
            wind_mean_kmh = self._parse_optional_float(
                wind_means, "daily.wind_speed_10m_mean", i, raw_data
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
            radiation_mj_m2 = self._parse_optional_float(
                radiations, "daily.shortwave_radiation_sum", i, raw_data
            )

            try:
                point = HistoricalWeatherPoint(
                    timestamp=timestamp_utc,
                    location=location,
                    temp_min_c=t_min,
                    temp_max_c=t_max,
                    relative_humidity_pct=humidity,
                    relative_humidity_min_pct=humidity_min,
                    relative_humidity_max_pct=humidity_max,
                    rainfall_mm=precip_mm,
                    precipitation_hours=p_hours,
                    wind_speed_kmh=wind_kmh,
                    wind_speed_mean_kmh=wind_mean_kmh,
                    solar_radiation_mj_m2=radiation_mj_m2,
                    source=metadata,
                )
            except ValidationError as exc:
                raise SchemaNormalizationError(
                    message=f"Daily ERA5 point at index {i} failed schema validation.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                    validation_errors=exc.errors(),
                ) from exc

            points.append(point)

        return points
