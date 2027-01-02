"""Open-Meteo Historical Weather API (ERA5) provider for AgriShield AI."""

import asyncio
from datetime import date, datetime, time as dt_time, timedelta, timezone
from enum import Enum
import math
import time
from types import TracebackType
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Type
import httpx
from pydantic import Field, ValidationError, field_validator, model_validator

from app.core.config import Settings, settings
from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    ProviderStatus,
    record_fetch_cache_metadata,
    resolve_normalization_cache_metadata,
    resolve_normalization_retrieved_at,
)
from app.ingestion.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    SchemaNormalizationError,
)
from app.ingestion.http_client import SharedHttpClient
from app.ingestion.observability import ProviderMetricsRegistry, get_active_operation_trace
from app.ingestion.providers.weather.open_meteo import OpenMeteoForecastProvider
from app.ingestion.response_cache import BoundedResponseCache, CachedJsonResult, ProviderCacheRegistry
from app.ingestion.retry import NowFn
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.location import LocationReference
from app.schemas.weather import (
    HistoricalChunkProvenance,
    HistoricalCompletenessMetadata,
    HistoricalCompletenessStatus,
    HistoricalWeatherPoint,
    HistoricalWeatherSeries,
)


ERA5_MIN_START_DATE = date(1940, 1, 1)
ERA5_SPATIAL_RESOLUTION_M = 25000.0
ERA5_DEFAULT_MAX_CONCURRENT_CHUNKS = 2


def split_date_range_into_chunks(
    start_date: date,
    end_date: date,
    chunk_days: int,
) -> List[Tuple[date, date]]:
    """Split an inclusive calendar date range into contiguous non-overlapping ``<= chunk_days`` chunks."""
    if isinstance(chunk_days, bool) or not isinstance(chunk_days, int) or chunk_days < 1:
        raise ValueError("chunk_days must be a positive integer (>= 1).")
    if end_date < start_date:
        raise ValueError(
            f"end_date ({end_date.isoformat()}) cannot precede start_date ({start_date.isoformat()})."
        )

    chunks: List[Tuple[date, date]] = []
    cursor = start_date
    while cursor <= end_date:
        chunk_end = min(cursor + timedelta(days=chunk_days - 1), end_date)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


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

        total_days = (self.end_date - self.start_date).days + 1
        if total_days > settings.ERA5_MAX_RANGE_DAYS:
            raise ValueError(
                f"Requested range ({total_days} days) exceeds maximum ERA5 range of {settings.ERA5_MAX_RANGE_DAYS} days."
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
        response_cache: Optional[BoundedResponseCache] = None,
        cache_ttl_seconds: Optional[float] = None,
        now_fn: Optional[NowFn] = None,
        max_concurrent_chunks: int = ERA5_DEFAULT_MAX_CONCURRENT_CHUNKS,
        metrics_registry: Optional[ProviderMetricsRegistry] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        if (
            isinstance(max_concurrent_chunks, bool)
            or not isinstance(max_concurrent_chunks, int)
            or max_concurrent_chunks < 1
        ):
            raise ValueError("max_concurrent_chunks must be a positive integer (>= 1).")
        self._client = client
        self._transport = transport
        self._settings = app_settings or settings
        self._max_concurrent_chunks = max_concurrent_chunks
        self._metrics = metrics_registry
        self._circuit_breaker = (
            circuit_breaker
            if circuit_breaker is not None
            else CircuitBreaker(
                provider_key=ProviderCacheRegistry.ERA5_SCOPE,
                provider_name="Open-Meteo ERA5 Historical",
                config=CircuitBreakerConfig.from_settings(self._settings),
            )
        )
        self._cache = (
            response_cache
            if response_cache is not None
            else BoundedResponseCache(max_entries=self._settings.PROVIDER_CACHE_MAX_ENTRIES)
        )
        ttl_seconds = (
            self._settings.ERA5_CACHE_TTL_SECONDS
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
            rate_limit_message="Open-Meteo Archive API rate limit exceeded (HTTP 429).",
            error_reason_keys=("reason",),
            now_fn=now_fn,
            response_cache=self._cache,
            cache_ttl_seconds=ttl_seconds,
            cache_namespace=ProviderCacheRegistry.ERA5_SCOPE,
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
        return ProviderCacheRegistry.ERA5_SCOPE

    @property
    def metrics_registry(self) -> Optional[ProviderMetricsRegistry]:
        return self._metrics

    @staticmethod
    def _extract_api_error_reason(payload: Dict[str, Any]) -> Optional[str]:
        if payload.get("error") is True:
            return str(payload.get("reason") or "Unspecified API error")
        return None

    async def __aenter__(self) -> "Era5HistoricalWeatherProvider":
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
        return DataSourceType.REANALYSIS

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        return ERA5_SPATIAL_RESOLUTION_M

    async def _get_json_with_metadata(
        self,
        query_params: Dict[str, Any],
        *,
        use_cache: bool = True,
    ) -> CachedJsonResult:
        """Execute an HTTP GET request against the Open-Meteo Archive API with cache timing metadata."""
        result = await self._http.get_json_with_metadata(
            self._settings.OPEN_METEO_ARCHIVE_URL,
            params=query_params,
            use_cache=use_cache,
        )
        record_fetch_cache_metadata(result.cache_metadata)
        return result

    async def _get_json(
        self,
        query_params: Dict[str, Any],
        *,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """Execute an HTTP GET request against the Open-Meteo Archive API."""
        result = await self._get_json_with_metadata(query_params, use_cache=use_cache)
        return result.payload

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
            await self._get_json(probe_params, use_cache=False)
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

    def _build_query_params(
        self,
        params: Era5Parameters,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        coords = params.location.coordinates
        if coords is None:
            raise DataExtractionError(
                message="LocationReference must include valid GeoCoordinate (latitude and longitude).",
                provider_name=self.provider_name,
            )

        effective_start = start_date or params.start_date
        effective_end = end_date or params.end_date

        query: Dict[str, Any] = {
            "latitude": coords.latitude,
            "longitude": coords.longitude,
            "start_date": effective_start.isoformat(),
            "end_date": effective_end.isoformat(),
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

    def _plan_chunks(self, params: Era5Parameters) -> List[Tuple[date, date]]:
        total_days = (params.end_date - params.start_date).days + 1
        if total_days > self._settings.ERA5_MAX_RANGE_DAYS:
            raise DataExtractionError(
                message=(
                    f"Requested ERA5 range ({total_days} days) exceeds configured maximum "
                    f"of {self._settings.ERA5_MAX_RANGE_DAYS} days."
                ),
                provider_name=self.provider_name,
                details={
                    "requested_days": total_days,
                    "max_range_days": self._settings.ERA5_MAX_RANGE_DAYS,
                },
            )
        return split_date_range_into_chunks(
            params.start_date,
            params.end_date,
            self._settings.ERA5_CHUNK_DAYS,
        )

    async def fetch_raw(self, params: Era5Parameters) -> Dict[str, Any]:
        """Fetch raw historical reanalysis JSON from Open-Meteo Archive API (chunked when > ERA5_CHUNK_DAYS)."""
        trace = get_active_operation_trace()
        chunks = self._plan_chunks(params)
        if len(chunks) == 1:
            c_start, c_end = chunks[0]
            query_params = self._build_query_params(
                params,
                start_date=c_start,
                end_date=c_end,
            )
            if trace is not None and trace.provider_key == self.telemetry_key:
                trace.chunk_count += 1
            try:
                payload = await self._get_json(query_params)
            except Exception:
                if trace is not None and trace.provider_key == self.telemetry_key:
                    trace.chunks_failed += 1
                raise
            if trace is not None and trace.provider_key == self.telemetry_key:
                trace.chunks_succeeded += 1
            return payload

        semaphore = asyncio.Semaphore(self._max_concurrent_chunks)

        async def _fetch_chunk(c_start: date, c_end: date) -> Dict[str, Any]:
            async with semaphore:
                q = self._build_query_params(params, start_date=c_start, end_date=c_end)
                if trace is not None and trace.provider_key == self.telemetry_key:
                    trace.chunk_count += 1
                try:
                    res = await self._get_json_with_metadata(q)
                except Exception:
                    if trace is not None and trace.provider_key == self.telemetry_key:
                        trace.chunks_failed += 1
                    raise
                if trace is not None and trace.provider_key == self.telemetry_key:
                    trace.chunks_succeeded += 1
                return {
                    "start_date": c_start.isoformat(),
                    "end_date": c_end.isoformat(),
                    "payload": res.payload,
                    "retrieved_at": res.cache_metadata.retrieved_at.isoformat(),
                    "from_cache": res.cache_metadata.from_cache,
                    "cache_age_seconds": res.cache_metadata.cache_age_seconds,
                }

        chunk_results = await asyncio.gather(
            *[_fetch_chunk(c_start, c_end) for c_start, c_end in chunks]
        )
        return {
            "_agrishield_chunked_era5": True,
            "chunks": list(chunk_results),
        }

    def normalize(
        self,
        raw_data: Any,
        params: Era5Parameters,
        *,
        retrieved_at: Optional[datetime] = None,
    ) -> HistoricalWeatherSeries:
        """Synchronously validate and normalize single or chunked ERA5 JSON into HistoricalWeatherSeries."""
        if not isinstance(raw_data, dict):
            raise SchemaNormalizationError(
                message="Raw Open-Meteo Archive payload must be a JSON object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        total_days = (params.end_date - params.start_date).days + 1
        if total_days > self._settings.ERA5_MAX_RANGE_DAYS:
            raise SchemaNormalizationError(
                message=(
                    f"Requested ERA5 range ({total_days} days) exceeds configured maximum "
                    f"of {self._settings.ERA5_MAX_RANGE_DAYS} days."
                ),
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        default_retrieved_at = resolve_normalization_retrieved_at(retrieved_at)
        active_cache_meta = resolve_normalization_cache_metadata()

        if raw_data.get("_agrishield_chunked_era5") is True:
            raw_chunks = raw_data.get("chunks")
            if not isinstance(raw_chunks, list) or not raw_chunks:
                raise SchemaNormalizationError(
                    message="Chunked ERA5 envelope must contain a non-empty 'chunks' list.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            chunk_specs: List[Tuple[date, date, Dict[str, Any], datetime, bool, Optional[float]]] = []
            for idx, item in enumerate(raw_chunks):
                if not isinstance(item, dict) or not isinstance(item.get("payload"), dict):
                    raise SchemaNormalizationError(
                        message=f"Malformed ERA5 chunk entry at index {idx}.",
                        provider_name=self.provider_name,
                        raw_payload=raw_data,
                    )
                try:
                    c_start = date.fromisoformat(str(item["start_date"]))
                    c_end = date.fromisoformat(str(item["end_date"]))
                    c_ret = datetime.fromisoformat(str(item["retrieved_at"]))
                    if c_ret.tzinfo is None or c_ret.utcoffset() is None:
                        c_ret = c_ret.replace(tzinfo=timezone.utc)
                    else:
                        c_ret = c_ret.astimezone(timezone.utc)
                except (KeyError, ValueError, TypeError) as exc:
                    raise SchemaNormalizationError(
                        message=f"Invalid chunk date or retrieval timestamp at index {idx}.",
                        provider_name=self.provider_name,
                        raw_payload=raw_data,
                    ) from exc
                chunk_specs.append(
                    (
                        c_start,
                        c_end,
                        item["payload"],
                        c_ret,
                        bool(item.get("from_cache", False)),
                        float(item["cache_age_seconds"])
                        if item.get("cache_age_seconds") is not None
                        else None,
                    )
                )
        else:
            chunk_specs = [
                (
                    params.start_date,
                    params.end_date,
                    raw_data,
                    default_retrieved_at,
                    bool(active_cache_meta.from_cache) if active_cache_meta is not None else False,
                    active_cache_meta.cache_age_seconds if active_cache_meta is not None else None,
                )
            ]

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
        base_record_id = (
            f"open-meteo:{params.dataset.value}:{params.granularity.value}:{coord_tag}"
        )

        all_points: List[HistoricalWeatherPoint] = []
        chunk_provenances: List[HistoricalChunkProvenance] = []
        seen_timestamps: Set[datetime] = set()
        seen_daily_dates: Set[date] = set()
        hourly_counts_by_date: Dict[date, int] = {}
        missing_vars_accum: Set[str] = set()
        prev_timestamp: Optional[datetime] = None
        resolved_location: Optional[LocationReference] = None

        for c_start, c_end, payload, c_retrieved_at, c_from_cache, c_age_s in chunk_specs:
            if payload.get("error") is True:
                reason = str(payload.get("reason") or "Unspecified API error")
                raise SchemaNormalizationError(
                    message=f"Cannot normalize Open-Meteo Archive error payload: {reason}",
                    provider_name=self.provider_name,
                    raw_payload=payload,
                )

            source_tz = self._extract_source_timezone(payload)
            if resolved_location is None:
                resolved_location = OpenMeteoForecastProvider._resolve_location_with_elevation(
                    params.location, payload
                )

            chunk_record_id = (
                f"{base_record_id}:{c_start.isoformat()}_{c_end.isoformat()}"
                if len(chunk_specs) > 1
                else base_record_id
            )
            chunk_metadata = DataSourceMetadata(
                source_name=self.provider_name,
                source_type=self.source_type,
                retrieved_at=c_retrieved_at,
                source_record_id=chunk_record_id,
                spatial_resolution_m=spatial_resolution_m,
                confidence_score=None,
            )

            if params.granularity == Era5Granularity.HOURLY:
                pts, chunk_missing_vars, prev_timestamp = self._normalize_hourly(
                    payload,
                    resolved_location,
                    source_tz,
                    chunk_metadata,
                    expected_start=c_start,
                    expected_end=c_end,
                    seen_timestamps=seen_timestamps,
                    hourly_counts_by_date=hourly_counts_by_date,
                    prev_timestamp=prev_timestamp,
                )
            else:
                pts, chunk_missing_vars, prev_timestamp = self._normalize_daily(
                    payload,
                    resolved_location,
                    source_tz,
                    chunk_metadata,
                    expected_start=c_start,
                    expected_end=c_end,
                    seen_timestamps=seen_timestamps,
                    seen_daily_dates=seen_daily_dates,
                    prev_timestamp=prev_timestamp,
                )

            if not pts:
                raise SchemaNormalizationError(
                    message=(
                        f"ERA5 chunk {c_start.isoformat()} to {c_end.isoformat()} "
                        "returned zero historical records."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=payload,
                )

            all_points.extend(pts)
            missing_vars_accum.update(chunk_missing_vars)
            chunk_provenances.append(
                HistoricalChunkProvenance(
                    start_date=c_start,
                    end_date=c_end,
                    record_count=len(pts),
                    retrieved_at=c_retrieved_at,
                    from_cache=c_from_cache,
                    cache_age_seconds=c_age_s,
                    source_record_id=chunk_record_id,
                )
            )

        if not all_points or resolved_location is None:
            raise SchemaNormalizationError(
                message="No historical reanalysis weather points found in payload.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        earliest_retrieved = min(cp.retrieved_at for cp in chunk_provenances)
        series_metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=earliest_retrieved,
            source_record_id=base_record_id,
            spatial_resolution_m=spatial_resolution_m,
            confidence_score=None,
        )

        completeness = self._build_completeness_metadata(
            params=params,
            received_records=len(all_points),
            seen_daily_dates=seen_daily_dates,
            hourly_counts_by_date=hourly_counts_by_date,
            missing_variables=sorted(missing_vars_accum),
            chunk_provenances=chunk_provenances,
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
                points=all_points,
                source=series_metadata,
                completeness=completeness,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message="Normalized ERA5 historical weather series failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

    def _build_completeness_metadata(
        self,
        *,
        params: Era5Parameters,
        received_records: int,
        seen_daily_dates: Set[date],
        hourly_counts_by_date: Dict[date, int],
        missing_variables: List[str],
        chunk_provenances: List[HistoricalChunkProvenance],
    ) -> HistoricalCompletenessMetadata:
        total_days = (params.end_date - params.start_date).days + 1
        expected_dates = [params.start_date + timedelta(days=offset) for offset in range(total_days)]

        if params.granularity == Era5Granularity.DAILY:
            expected_records = total_days
            missing_dates = [d for d in expected_dates if d not in seen_daily_dates]
        else:
            expected_records = total_days * 24
            missing_dates = [d for d in expected_dates if hourly_counts_by_date.get(d, 0) < 24]

        missing_records = max(0, expected_records - received_records)
        completeness_ratio = round(min(1.0, received_records / expected_records), 6)

        warnings: List[str] = []
        if missing_records > 0 or missing_dates:
            warnings.append(
                f"Historical ERA5 series is partial: received {received_records} of "
                f"{expected_records} expected {params.granularity.value} records "
                f"across {len(missing_dates)} incomplete/missing day(s)."
            )
        if missing_variables:
            warnings.append(
                "Some requested meteorological variables were absent or null: "
                + ", ".join(missing_variables)
                + "."
            )

        is_complete = (
            missing_records == 0
            and not missing_dates
            and not missing_variables
        )
        status = (
            HistoricalCompletenessStatus.COMPLETE
            if is_complete
            else HistoricalCompletenessStatus.PARTIAL
        )

        return HistoricalCompletenessMetadata(
            status=status,
            expected_records=expected_records,
            received_records=received_records,
            missing_records=missing_records,
            completeness_ratio=completeness_ratio,
            missing_dates=missing_dates,
            missing_variables=missing_variables,
            chunk_count=len(chunk_provenances),
            chunks=chunk_provenances,
            warnings=warnings,
        )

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
        *,
        expected_start: date,
        expected_end: date,
        seen_timestamps: Set[datetime],
        hourly_counts_by_date: Dict[date, int],
        prev_timestamp: Optional[datetime],
    ) -> Tuple[List[HistoricalWeatherPoint], Set[str], Optional[datetime]]:
        arrays, length = self._validate_units_and_arrays(
            raw_data=raw_data,
            block_key="hourly",
            units_key="hourly_units",
            expected_units=self.EXPECTED_HOURLY_UNITS,
            required_keys=("time", "temperature_2m", "precipitation"),
            optional_keys=("relative_humidity_2m", "wind_speed_10m"),
        )

        missing_vars: Set[str] = {
            var for var in self.HOURLY_VARIABLES if var not in arrays
        }
        points: List[HistoricalWeatherPoint] = []
        times = arrays["time"]
        temps = arrays["temperature_2m"]
        precips = arrays["precipitation"]
        humidities = arrays.get("relative_humidity_2m")
        winds = arrays.get("wind_speed_10m")

        for i in range(length):
            timestamp_utc = self._parse_hourly_timestamp(times[i], source_tz, i, raw_data)
            local_date = timestamp_utc.astimezone(source_tz).date()

            if local_date < expected_start or local_date > expected_end:
                raise SchemaNormalizationError(
                    message=(
                        f"Hourly ERA5 timestamp '{times[i]}' falls outside requested chunk window "
                        f"[{expected_start.isoformat()}, {expected_end.isoformat()}]."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if timestamp_utc in seen_timestamps:
                raise SchemaNormalizationError(
                    message=f"Duplicate hourly ERA5 timestamp '{timestamp_utc.isoformat()}' at index {i}.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if prev_timestamp is not None and timestamp_utc <= prev_timestamp:
                raise SchemaNormalizationError(
                    message=(
                        f"Out-of-order hourly ERA5 timestamp '{timestamp_utc.isoformat()}' "
                        f"(precedes/equals '{prev_timestamp.isoformat()}')."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )

            seen_timestamps.add(timestamp_utc)
            prev_timestamp = timestamp_utc
            hourly_counts_by_date[local_date] = hourly_counts_by_date.get(local_date, 0) + 1

            temp_c = self._parse_required_float(temps[i], "hourly.temperature_2m", i, raw_data)
            precip_mm = self._parse_required_float(precips[i], "hourly.precipitation", i, raw_data)
            humidity = self._parse_optional_float(
                humidities, "hourly.relative_humidity_2m", i, raw_data
            )
            wind_kmh = self._parse_optional_float(winds, "hourly.wind_speed_10m", i, raw_data)
            if humidities is not None and humidity is None:
                missing_vars.add("relative_humidity_2m")
            if winds is not None and wind_kmh is None:
                missing_vars.add("wind_speed_10m")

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

        return points, missing_vars, prev_timestamp

    def _normalize_daily(
        self,
        raw_data: Dict[str, Any],
        location: LocationReference,
        source_tz: timezone,
        metadata: DataSourceMetadata,
        *,
        expected_start: date,
        expected_end: date,
        seen_timestamps: Set[datetime],
        seen_daily_dates: Set[date],
        prev_timestamp: Optional[datetime],
    ) -> Tuple[List[HistoricalWeatherPoint], Set[str], Optional[datetime]]:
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

        missing_vars: Set[str] = {
            var for var in self.DAILY_VARIABLES if var not in arrays
        }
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
            local_date = timestamp_utc.astimezone(source_tz).date()

            if local_date < expected_start or local_date > expected_end:
                raise SchemaNormalizationError(
                    message=(
                        f"Daily ERA5 record '{times[i]}' falls outside requested chunk window "
                        f"[{expected_start.isoformat()}, {expected_end.isoformat()}]."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if timestamp_utc in seen_timestamps or local_date in seen_daily_dates:
                raise SchemaNormalizationError(
                    message=f"Duplicate daily ERA5 record for '{times[i]}' at index {i}.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )
            if prev_timestamp is not None and timestamp_utc <= prev_timestamp:
                raise SchemaNormalizationError(
                    message=(
                        f"Out-of-order daily ERA5 record '{times[i]}' "
                        f"(precedes/equals '{prev_timestamp.isoformat()}')."
                    ),
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                )

            seen_timestamps.add(timestamp_utc)
            seen_daily_dates.add(local_date)
            prev_timestamp = timestamp_utc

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

            for var_name, val, arr in (
                ("precipitation_hours", p_hours, precip_hours),
                ("wind_speed_10m_max", wind_kmh, winds),
                ("wind_speed_10m_mean", wind_mean_kmh, wind_means),
                ("relative_humidity_2m_mean", humidity, humidities),
                ("relative_humidity_2m_min", humidity_min, humidity_mins),
                ("relative_humidity_2m_max", humidity_max, humidity_maxs),
                ("shortwave_radiation_sum", radiation_mj_m2, radiations),
            ):
                if arr is not None and val is None:
                    missing_vars.add(var_name)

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

        return points, missing_vars, prev_timestamp
