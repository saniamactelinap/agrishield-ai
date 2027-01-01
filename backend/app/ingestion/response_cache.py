"""Bounded, async-safe in-process response cache and single-flight coalescer for ingestion providers."""

import asyncio
from collections import OrderedDict
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

from app.core.config import Settings, settings
from app.core.request_context import get_logger


logger = get_logger("agrishield.response_cache")

MonotonicClockFn = Callable[[], float]
UtcNowFn = Callable[[], datetime]
AsyncPayloadFetcher = Callable[[], Awaitable[Tuple[Dict[str, Any], datetime]]]

# Query parameter names stripped from cache keys so credentials/tokens are never keyed.
SENSITIVE_QUERY_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "auth",
        "access_token",
        "authorization",
        "key",
        "password",
        "refresh_token",
        "secret",
        "sig",
        "signature",
        "token",
    }
)


@dataclass(frozen=True)
class CacheMetadata:
    """Provenance-preserving metadata describing upstream vs cache access timing."""

    from_cache: bool
    retrieved_at: datetime
    accessed_at: datetime
    provider_name: str
    ttl_seconds: float
    cache_key: Optional[str] = None
    cache_age_seconds: float = 0.0
    expires_in_seconds: Optional[float] = None
    coalesced: bool = False


@dataclass(frozen=True)
class CacheStats:
    """Point-in-time operational counters for a BoundedResponseCache instance."""

    hits: int
    misses: int
    expirations: int
    evictions: int
    coalesced_requests: int
    entries: int
    max_entries: int
    inflight: int


@dataclass(frozen=True)
class CachedJsonResult:
    """Decoded upstream JSON payload paired with cache/retrieval timing metadata."""

    payload: Dict[str, Any]
    cache_metadata: CacheMetadata


@dataclass
class _CacheEntry:
    payload: Dict[str, Any]
    retrieved_at: datetime
    cached_at_monotonic: float
    expires_at_monotonic: float
    ttl_seconds: float
    provider_name: str


@dataclass
class _InFlightRequest:
    task: asyncio.Task[Tuple[Dict[str, Any], datetime]]
    waiters: int = 0


def _ensure_utc_datetime(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonicalize_value(value: Any) -> Any:
    if isinstance(value, Enum):
        value = value.value
    if value is None or isinstance(value, (bool, str, int)):
        return [type(value).__name__, value]
    if isinstance(value, float):
        if not math.isfinite(value):
            return ["non_finite_float", str(value)]
        return ["float", repr(float(value))]
    if isinstance(value, datetime):
        return ["datetime", _ensure_utc_datetime(value).isoformat()]
    if hasattr(value, "isoformat"):
        return [type(value).__name__, value.isoformat()]
    if isinstance(value, (list, tuple)):
        return ["seq", [_canonicalize_value(item) for item in value]]
    if isinstance(value, dict):
        return [
            "map",
            [[str(k), _canonicalize_value(v)] for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))],
        ]
    return ["str", str(value)]


def _normalize_param_pairs(
    url_query: str,
    params: Optional[Any],
) -> List[Tuple[str, List[Any]]]:
    grouped: Dict[str, List[Any]] = {}

    def _add_pair(raw_key: Any, raw_val: Any) -> None:
        key_str = str(raw_key).strip()
        if not key_str or key_str.lower() in SENSITIVE_QUERY_KEYS:
            return
        if raw_val is None:
            return
        grouped.setdefault(key_str, []).append(_canonicalize_value(raw_val))

    if url_query:
        for k, v in parse_qsl(url_query, keep_blank_values=True):
            _add_pair(k, v)

    if isinstance(params, dict):
        for k, v in params.items():
            if isinstance(v, (list, tuple)):
                for item in v:
                    _add_pair(k, item)
            else:
                _add_pair(k, v)
    elif params is not None:
        for pair in params:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                _add_pair(pair[0], pair[1])

    return [(k, grouped[k]) for k in sorted(grouped.keys())]


def build_provider_cache_key(
    *,
    namespace: str,
    method: str,
    url: str,
    params: Optional[Any] = None,
) -> str:
    """Build a deterministic, credential-free cache key isolating providers and query parameters."""
    clean_namespace = namespace.strip()
    if not clean_namespace:
        raise ValueError("Cache key namespace must not be blank.")
    clean_method = method.strip().upper()
    parsed = urlsplit(url.strip())
    normalized_pairs = _normalize_param_pairs(parsed.query, params)

    canonical_doc = {
        "namespace": clean_namespace,
        "method": clean_method,
        "scheme": parsed.scheme.lower(),
        "netloc": parsed.netloc.lower(),
        "path": parsed.path,
        "params": normalized_pairs,
    }
    encoded = json.dumps(
        canonical_doc,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=True,
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return f"{clean_namespace}:{clean_method}:{parsed.netloc.lower()}{parsed.path}:{digest}"


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        try:
            task.exception()
        except asyncio.CancelledError:
            pass


class BoundedResponseCache:
    """Bounded async-safe in-memory LRU+TTL cache with single-flight request coalescing.

    Intended strictly for process-local response caching of safe idempotent GET calls.
    """

    def __init__(
        self,
        *,
        max_entries: Optional[int] = None,
        clock: Optional[MonotonicClockFn] = None,
        utc_now: Optional[UtcNowFn] = None,
    ) -> None:
        resolved_max = (
            settings.PROVIDER_CACHE_MAX_ENTRIES if max_entries is None else max_entries
        )
        if isinstance(resolved_max, bool) or not isinstance(resolved_max, int) or resolved_max < 1:
            raise ValueError("max_entries must be a positive integer (>= 1).")

        self._max_entries: int = resolved_max
        self._clock: MonotonicClockFn = clock or time.monotonic
        self._utc_now: UtcNowFn = utc_now or (lambda: datetime.now(timezone.utc))
        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._inflight: Dict[str, _InFlightRequest] = {}
        self._lock = asyncio.Lock()
        self._epoch: int = 0

        self._hits: int = 0
        self._misses: int = 0
        self._expirations: int = 0
        self._evictions: int = 0
        self._coalesced_requests: int = 0

    @property
    def max_entries(self) -> int:
        """Maximum number of entries permitted in this cache."""
        return self._max_entries

    def _purge_expired_locked(self, now_mono: float) -> None:
        expired_keys = [
            key
            for key, entry in self._entries.items()
            if now_mono >= entry.expires_at_monotonic
        ]
        for key in expired_keys:
            del self._entries[key]
            self._expirations += 1

    def _get_locked(self, key: str) -> Optional[CachedJsonResult]:
        entry = self._entries.get(key)
        if entry is None:
            return None

        now_mono = self._clock()
        if now_mono >= entry.expires_at_monotonic:
            del self._entries[key]
            self._expirations += 1
            return None

        self._entries.move_to_end(key, last=True)
        self._hits += 1
        accessed_at = _ensure_utc_datetime(self._utc_now())
        age_seconds = max(0.0, round(now_mono - entry.cached_at_monotonic, 6))
        expires_in = max(0.0, round(entry.expires_at_monotonic - now_mono, 6))

        return CachedJsonResult(
            payload=copy.deepcopy(entry.payload),
            cache_metadata=CacheMetadata(
                from_cache=True,
                retrieved_at=entry.retrieved_at,
                accessed_at=accessed_at,
                provider_name=entry.provider_name,
                ttl_seconds=entry.ttl_seconds,
                cache_key=key,
                cache_age_seconds=age_seconds,
                expires_in_seconds=expires_in,
                coalesced=False,
            ),
        )

    def _store_locked(
        self,
        *,
        key: str,
        payload: Dict[str, Any],
        retrieved_at: datetime,
        ttl_seconds: float,
        provider_name: str,
    ) -> Optional[CacheMetadata]:
        if isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0.0:
            return None
        if not isinstance(payload, dict):
            return None

        now_mono = self._clock()
        self._purge_expired_locked(now_mono)

        if key in self._entries:
            del self._entries[key]
        else:
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1

        utc_retrieved = _ensure_utc_datetime(retrieved_at)
        entry = _CacheEntry(
            payload=copy.deepcopy(payload),
            retrieved_at=utc_retrieved,
            cached_at_monotonic=now_mono,
            expires_at_monotonic=now_mono + ttl_seconds,
            ttl_seconds=float(ttl_seconds),
            provider_name=provider_name,
        )
        self._entries[key] = entry
        self._entries.move_to_end(key, last=True)

        return CacheMetadata(
            from_cache=False,
            retrieved_at=utc_retrieved,
            accessed_at=utc_retrieved,
            provider_name=provider_name,
            ttl_seconds=float(ttl_seconds),
            cache_key=key,
            cache_age_seconds=0.0,
            expires_in_seconds=float(ttl_seconds),
            coalesced=False,
        )

    async def get(self, key: str) -> Optional[CachedJsonResult]:
        """Retrieve a non-expired cached entry or return None if missing/expired."""
        async with self._lock:
            result = self._get_locked(key)
            if result is None:
                self._misses += 1
            return result

    async def set(
        self,
        key: str,
        payload: Dict[str, Any],
        *,
        ttl_seconds: float,
        retrieved_at: Optional[datetime] = None,
        provider_name: str = "",
    ) -> Optional[CacheMetadata]:
        """Store a JSON object payload when ``ttl_seconds > 0`` with bounded LRU eviction."""
        resolved_ts = _ensure_utc_datetime(retrieved_at or self._utc_now())
        async with self._lock:
            return self._store_locked(
                key=key,
                payload=payload,
                retrieved_at=resolved_ts,
                ttl_seconds=ttl_seconds,
                provider_name=provider_name,
            )

    async def get_or_fetch(
        self,
        *,
        key: str,
        ttl_seconds: float,
        provider_name: str,
        fetcher: AsyncPayloadFetcher,
    ) -> CachedJsonResult:
        """Return a valid cached response or coalesce concurrent misses into a single fetch.

        When ``ttl_seconds <= 0``, caching and coalescing are bypassed so upstream calls
        execute directly without storing results.
        """
        if isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0.0:
            payload, retrieved_at = await fetcher()
            utc_ts = _ensure_utc_datetime(retrieved_at)
            return CachedJsonResult(
                payload=copy.deepcopy(payload),
                cache_metadata=CacheMetadata(
                    from_cache=False,
                    retrieved_at=utc_ts,
                    accessed_at=utc_ts,
                    provider_name=provider_name,
                    ttl_seconds=0.0,
                    cache_key=key,
                    cache_age_seconds=0.0,
                    expires_in_seconds=0.0,
                    coalesced=False,
                ),
            )

        is_leader = False
        async with self._lock:
            cached = self._get_locked(key)
            if cached is not None:
                return cached

            flight = self._inflight.get(key)
            if flight is None:
                is_leader = True
                self._misses += 1
                epoch_at_start = self._epoch

                async def _run_and_store() -> Tuple[Dict[str, Any], datetime]:
                    try:
                        raw_payload, raw_retrieved_at = await fetcher()
                        utc_ts = _ensure_utc_datetime(raw_retrieved_at)
                        if self._epoch == epoch_at_start and ttl_seconds > 0.0:
                            self._store_locked(
                                key=key,
                                payload=raw_payload,
                                retrieved_at=utc_ts,
                                ttl_seconds=ttl_seconds,
                                provider_name=provider_name,
                            )
                        return raw_payload, utc_ts
                    finally:
                        current = self._inflight.get(key)
                        if current is not None and current.task is asyncio.current_task():
                            del self._inflight[key]

                task = asyncio.create_task(_run_and_store())
                task.add_done_callback(_consume_task_exception)
                flight = _InFlightRequest(task=task)
                self._inflight[key] = flight
            else:
                self._coalesced_requests += 1

            flight.waiters += 1

        try:
            payload, retrieved_at = await asyncio.shield(flight.task)
        except BaseException:
            flight.waiters -= 1
            if flight.waiters <= 0 and not flight.task.done():
                current = self._inflight.get(key)
                if current is flight:
                    del self._inflight[key]
                flight.task.cancel()
            raise

        flight.waiters -= 1
        accessed_at = retrieved_at if is_leader else _ensure_utc_datetime(self._utc_now())
        return CachedJsonResult(
            payload=copy.deepcopy(payload),
            cache_metadata=CacheMetadata(
                from_cache=False,
                retrieved_at=retrieved_at,
                accessed_at=accessed_at,
                provider_name=provider_name,
                ttl_seconds=float(ttl_seconds),
                cache_key=key,
                cache_age_seconds=0.0,
                expires_in_seconds=float(ttl_seconds),
                coalesced=not is_leader,
            ),
        )

    async def clear(self) -> int:
        """Clear all stored entries and bump cache epoch so stale in-flight fetches do not store."""
        async with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._epoch += 1
            return count

    async def stats(self) -> CacheStats:
        """Return current cache counters and entry counts (without counting expired entries)."""
        async with self._lock:
            self._purge_expired_locked(self._clock())
            return CacheStats(
                hits=self._hits,
                misses=self._misses,
                expirations=self._expirations,
                evictions=self._evictions,
                coalesced_requests=self._coalesced_requests,
                entries=len(self._entries),
                max_entries=self._max_entries,
                inflight=len(self._inflight),
            )


class ProviderCacheRegistry:
    """Process-local registry maintaining isolated bounded caches per external data provider."""

    FORECAST_SCOPE = "open_meteo_forecast"
    ERA5_SCOPE = "open_meteo_era5"
    SOILGRIDS_SCOPE = "soilgrids"

    def __init__(
        self,
        *,
        app_settings: Optional[Settings] = None,
        clock: Optional[MonotonicClockFn] = None,
        utc_now: Optional[UtcNowFn] = None,
    ) -> None:
        cfg = app_settings or settings
        self._max_entries = cfg.PROVIDER_CACHE_MAX_ENTRIES
        self._clock = clock
        self._utc_now = utc_now
        self._caches: Dict[str, BoundedResponseCache] = {
            self.FORECAST_SCOPE: self._new_cache(),
            self.ERA5_SCOPE: self._new_cache(),
            self.SOILGRIDS_SCOPE: self._new_cache(),
        }

    def _new_cache(self) -> BoundedResponseCache:
        return BoundedResponseCache(
            max_entries=self._max_entries,
            clock=self._clock,
            utc_now=self._utc_now,
        )

    def get_cache(self, scope: str) -> BoundedResponseCache:
        """Return the isolated bounded cache for ``scope``, creating it on demand if needed."""
        clean_scope = scope.strip()
        if not clean_scope:
            raise ValueError("Provider cache scope must not be blank.")
        cache = self._caches.get(clean_scope)
        if cache is None:
            cache = self._new_cache()
            self._caches[clean_scope] = cache
        return cache

    @property
    def forecast(self) -> BoundedResponseCache:
        """Bounded cache dedicated to Open-Meteo Forecast requests."""
        return self.get_cache(self.FORECAST_SCOPE)

    @property
    def era5(self) -> BoundedResponseCache:
        """Bounded cache dedicated to Open-Meteo ERA5 archive requests."""
        return self.get_cache(self.ERA5_SCOPE)

    @property
    def soilgrids(self) -> BoundedResponseCache:
        """Bounded cache dedicated to ISRIC SoilGrids requests."""
        return self.get_cache(self.SOILGRIDS_SCOPE)

    async def clear_all(self) -> int:
        """Clear all registered provider caches and return total cleared entries."""
        total = 0
        for cache in self._caches.values():
            total += await cache.clear()
        return total

    async def stats(self) -> Dict[str, CacheStats]:
        """Return current CacheStats keyed by provider cache scope."""
        snapshot: Dict[str, CacheStats] = {}
        for scope, cache in self._caches.items():
            snapshot[scope] = await cache.stats()
        return snapshot
