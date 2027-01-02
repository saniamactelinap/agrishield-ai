"""Abstract base classes and core contracts for AgriShield AI data ingestion."""

from abc import ABC, abstractmethod
from contextvars import ContextVar
from datetime import datetime, timezone
import time
from typing import Any, Dict, Generic, List, Optional, TypeVar
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.location import LocationReference
from app.ingestion.exceptions import ProviderAccessVerificationError
from app.ingestion.observability import (
    ProviderMetricsRegistry,
    begin_operation_trace,
    end_operation_trace,
)
from app.ingestion.response_cache import CacheMetadata

_ingest_cache_meta_var: ContextVar[Optional[List[CacheMetadata]]] = ContextVar(
    "agrishield_ingest_cache_meta",
    default=None,
)
_normalize_retrieved_at_var: ContextVar[Optional[datetime]] = ContextVar(
    "agrishield_normalize_retrieved_at",
    default=None,
)
_normalize_cache_meta_var: ContextVar[Optional[CacheMetadata]] = ContextVar(
    "agrishield_normalize_cache_meta",
    default=None,
)
_last_fetch_retrieved_at_var: ContextVar[Optional[datetime]] = ContextVar(
    "agrishield_last_fetch_retrieved_at",
    default=None,
)


def record_fetch_cache_metadata(cache_metadata: CacheMetadata) -> None:
    """Record retrieval/cache timing metadata in the active task context."""
    sink = _ingest_cache_meta_var.get()
    if sink is not None:
        sink.append(cache_metadata)
    else:
        _last_fetch_retrieved_at_var.set(cache_metadata.retrieved_at)


def resolve_normalization_cache_metadata() -> Optional[CacheMetadata]:
    """Return active task-scoped CacheMetadata during ``ingest()`` normalization, if present."""
    return _normalize_cache_meta_var.get()


def _aggregate_cache_metadata(items: List[CacheMetadata]) -> Optional[CacheMetadata]:
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    earliest_retrieved = min(item.retrieved_at for item in items)
    latest_accessed = max(item.accessed_at for item in items)
    all_from_cache = all(item.from_cache for item in items)
    max_age = max(item.cache_age_seconds for item in items)
    ttls = [item.ttl_seconds for item in items if item.ttl_seconds > 0.0]
    return CacheMetadata(
        from_cache=all_from_cache,
        retrieved_at=earliest_retrieved,
        accessed_at=latest_accessed,
        provider_name=items[0].provider_name,
        ttl_seconds=min(ttls) if ttls else 0.0,
        cache_key=None,
        cache_age_seconds=max_age,
        expires_in_seconds=None,
        coalesced=any(item.coalesced for item in items),
    )


def resolve_normalization_retrieved_at(
    explicit_retrieved_at: Optional[datetime] = None,
) -> datetime:
    """Resolve the UTC retrieval timestamp for normalization without fabricating cache-hit times."""
    if explicit_retrieved_at is not None:
        if explicit_retrieved_at.tzinfo is None or explicit_retrieved_at.utcoffset() is None:
            return explicit_retrieved_at.replace(tzinfo=timezone.utc)
        return explicit_retrieved_at.astimezone(timezone.utc)

    scoped_ts = _normalize_retrieved_at_var.get()
    if scoped_ts is not None:
        return scoped_ts

    fetched_ts = _last_fetch_retrieved_at_var.get()
    if fetched_ts is not None:
        _last_fetch_retrieved_at_var.set(None)
        return fetched_ts

    return datetime.now(timezone.utc)

T = TypeVar("T")  # Target normalized Pydantic model or collection
P = TypeVar("P", bound="IngestionParameters")  # Query parameters type


class IngestionParameters(BaseModel):
    """Standardized query parameters for ingestion requests."""

    location: LocationReference = Field(
        ...,
        description="Geographical target location for the ingestion query",
    )
    start_time: Optional[datetime] = Field(
        default=None,
        description="Start timestamp for temporal query window (UTC)",
    )
    end_time: Optional[datetime] = Field(
        default=None,
        description="End timestamp for temporal query window (UTC)",
    )
    extra_params: Dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-specific auxiliary configuration or query filters",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_time_window(self) -> "IngestionParameters":
        if self.start_time is not None and self.end_time is not None:
            start_is_aware = (
                self.start_time.tzinfo is not None
                and self.start_time.tzinfo.utcoffset(self.start_time) is not None
            )
            end_is_aware = (
                self.end_time.tzinfo is not None
                and self.end_time.tzinfo.utcoffset(self.end_time) is not None
            )

            if start_is_aware != end_is_aware:
                raise ValueError(
                    "start_time and end_time must have consistent timezone awareness: "
                    f"start_time is {'timezone-aware' if start_is_aware else 'timezone-naive'} but "
                    f"end_time is {'timezone-aware' if end_is_aware else 'timezone-naive'}."
                )

            if self.end_time < self.start_time:
                raise ValueError(
                    f"end_time ({self.end_time}) cannot precede start_time ({self.start_time})"
                )
        return self


class ProviderStatus(BaseModel):
    """Operational status report from a provider connectivity or pre-flight check."""

    provider_name: str = Field(..., description="Canonical provider identifier")
    is_accessible: bool = Field(..., description="True if provider endpoint and credentials are authenticated")
    checked_at: datetime = Field(..., description="Timestamp of the health/authorization probe")
    response_time_ms: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Round-trip latency in milliseconds",
    )
    status_message: Optional[str] = Field(
        default=None,
        description="Descriptive diagnostic details or upstream error message",
    )

    model_config = ConfigDict(extra="forbid")


class IngestionResult(BaseModel, Generic[T]):
    """Standardized envelope wrapping normalized domain data and technical provenance."""

    data: T = Field(..., description="Validated Pydantic domain schema or collection")
    metadata: DataSourceMetadata = Field(..., description="Auditable data source provenance metadata")
    duration_ms: float = Field(..., ge=0.0, description="Pipeline execution duration in milliseconds")
    fetched_at: datetime = Field(..., description="Timestamp when raw data was retrieved")
    raw_record_count: int = Field(default=1, ge=0, description="Number of raw input records processed")
    cache_metadata: Optional[CacheMetadata] = Field(
        default=None,
        description="Optional cache-hit and original upstream retrieval timing metadata",
    )

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")


class BaseIngestionProvider(ABC, Generic[T, P]):
    """Abstract generic contract for all external agricultural data providers.
    
    Enforces clean separation between raw data retrieval (network/API communication)
    and schema normalization (parsing, cleaning, and Pydantic validation).
    """

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Canonical display name or provider code (e.g., 'IMD', 'Sentinel-2')."""
        pass

    @property
    @abstractmethod
    def source_type(self) -> DataSourceType:
        """Provenance classification (OBSERVED, FORECAST, ESTIMATED, DERIVED)."""
        pass

    @property
    def telemetry_key(self) -> str:
        """Canonical metrics identifier for this provider (overridden when multi-endpoint)."""
        return self.provider_name

    @property
    def metrics_registry(self) -> Optional[ProviderMetricsRegistry]:
        """Optional ProviderMetricsRegistry collecting telemetry for this provider."""
        return None

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        """Default spatial resolution in meters if applicable (for satellite/gridded data)."""
        return None

    def build_metadata(
        self,
        source_record_id: Optional[str] = None,
        confidence_score: Optional[float] = None,
        spatial_resolution_m: Optional[float] = None,
        retrieved_at: Optional[datetime] = None,
    ) -> DataSourceMetadata:
        """Generate standardized DataSourceMetadata preserving exact provenance."""
        return DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=retrieved_at or _normalize_retrieved_at_var.get() or datetime.now(timezone.utc),
            source_record_id=source_record_id,
            spatial_resolution_m=spatial_resolution_m or self.default_spatial_resolution_m,
            confidence_score=confidence_score,
        )

    @abstractmethod
    async def verify_access(self) -> ProviderStatus:
        """Pre-flight check to verify endpoint reachability, credentials, and API quota.
        
        Must never assume external telemetry or proprietary endpoints are open without checking.
        """
        pass

    @abstractmethod
    async def fetch_raw(self, params: P) -> Any:
        """Fetch raw unparsed data from external source (HTTP response payload, JSON, GeoJSON, text).
        
        Must not perform schema validation or business logic.
        """
        pass

    @abstractmethod
    def normalize(self, raw_data: Any, params: P) -> T:
        """Transform raw extracted payload into the target validated Pydantic model(s).
        
        Must be pure data mapping and schema validation without external side-effects.
        """
        pass

    async def ingest(self, params: P, verify_first: bool = False) -> IngestionResult[T]:
        """Orchestrate the complete ingestion cycle: fetch_raw -> normalize -> IngestionResult.
        
        If verify_first is True, checks verify_access() before requesting data.
        """
        if verify_first:
            status = await self.verify_access()
            if not status.is_accessible:
                raise ProviderAccessVerificationError(
                    message=f"Pre-flight verification failed for {self.provider_name}: {status.status_message}",
                    provider_name=self.provider_name,
                    details={"status": status.model_dump()},
                )

        start_time = time.perf_counter()
        trace_token, trace = begin_operation_trace(
            provider_key=self.telemetry_key,
            operation_name="ingest",
        )
        meta_sink: List[CacheMetadata] = []
        sink_token = _ingest_cache_meta_var.set(meta_sink)
        try:
            try:
                raw_data = await self.fetch_raw(params)
            finally:
                _ingest_cache_meta_var.reset(sink_token)

            cache_meta = _aggregate_cache_metadata(meta_sink)
            effective_fetched_at = (
                cache_meta.retrieved_at if cache_meta is not None else datetime.now(timezone.utc)
            )

            ts_token = _normalize_retrieved_at_var.set(effective_fetched_at)
            meta_token = _normalize_cache_meta_var.set(cache_meta)
            try:
                normalized_data = self.normalize(raw_data, params)
            finally:
                _normalize_cache_meta_var.reset(meta_token)
                _normalize_retrieved_at_var.reset(ts_token)

            duration_ms = (time.perf_counter() - start_time) * 1000.0
            completeness = getattr(normalized_data, "completeness", None)
            if completeness is not None:
                status_obj = getattr(completeness, "status", None)
                trace.completeness_status = (
                    status_obj.value if hasattr(status_obj, "value") else str(status_obj)
                )
                trace.completeness_ratio = getattr(completeness, "completeness_ratio", None)
                chunk_cnt = getattr(completeness, "chunk_count", None)
                if isinstance(chunk_cnt, int) and chunk_cnt > 0 and trace.chunk_count == 0:
                    trace.chunk_count = chunk_cnt
                    trace.chunks_succeeded = chunk_cnt

            if self.metrics_registry is not None:
                self.metrics_registry.record_operation_outcome(
                    provider_key=self.telemetry_key,
                    provider_name=self.provider_name,
                    source_type=self.source_type,
                    operation_name="ingest",
                    duration_ms=duration_ms,
                    success=True,
                    trace=trace,
                )

            metadata = self.build_metadata(retrieved_at=effective_fetched_at)
            return IngestionResult(
                data=normalized_data,
                metadata=metadata,
                duration_ms=duration_ms,
                fetched_at=effective_fetched_at,
                cache_metadata=cache_meta,
            )
        except Exception as exc:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            if self.metrics_registry is not None:
                self.metrics_registry.record_operation_outcome(
                    provider_key=self.telemetry_key,
                    provider_name=self.provider_name,
                    source_type=self.source_type,
                    operation_name="ingest",
                    duration_ms=duration_ms,
                    success=False,
                    error=exc,
                    trace=trace,
                )
            raise
        finally:
            end_operation_trace(trace_token)

