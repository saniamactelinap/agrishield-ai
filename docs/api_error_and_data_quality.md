# AgriShield AI — API Error Handling & Data-Quality Reference

This document describes the centralized API error envelope, error codes, HTTP status mappings, request correlation IDs, and data-quality / freshness classifications implemented across the AgriShield AI FastAPI backend.

---

## 1. Request Traceability (`X-Request-ID`)

Every HTTP response emitted by the backend includes an `X-Request-ID` header via `RequestIdMiddleware` (`backend/app/core/request_context.py`):

- If the caller supplies a valid `X-Request-ID` matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, that identifier is propagated across async execution via `contextvars.ContextVar` (isolated per concurrent request), attached to structured application logs via `RequestIdLogFilter`, and echoed in error payloads and response headers.
- If the header is missing or fails sanitization, the middleware generates a unique 32-character hexadecimal UUID4 identifier.

---

## 2. Standard Error Response Envelope

All centralized exception handlers (`backend/app/api/errors.py`) return an `ErrorEnvelope` (`backend/app/core/exceptions.py`) containing both a structured `error` object and a backward-compatible `detail` field:

```json
{
  "error": {
    "code": "PROVIDER_RATE_LIMITED",
    "message": "Open-Meteo data provider rate limit exceeded. Please retry later.",
    "details": {
      "provider": "Open-Meteo",
      "retry_after_seconds": 45
    },
    "request_id": "trace-soil-123"
  },
  "detail": "Open-Meteo data provider rate limit exceeded. Please retry later."
}
```

### Security & Privacy Rules
- Sensitive keys (`token`, `secret`, `password`, `api_key`, `authorization`, `cookie`, etc.) are filtered out by `sanitize_error_details`.
- Raw upstream messages, internal URLs, hostnames, filesystem paths, and stack traces are never returned in HTTP responses; full exception context is logged server-side with `request_id`.

---

## 3. Error Codes and HTTP Status Mappings

| Error Code | HTTP Status | Source / Trigger Condition | Notes |
|---|---|---|---|
| `VALIDATION_ERROR` | `422` | FastAPI `RequestValidationError` (invalid query/path/JSON syntax, out-of-range coordinates, `NaN`/`Inf`, boolean coercion, blank strings) | `error.details.validation_errors` contains field-level issues; `detail` preserves FastAPI list |
| `INVALID_REQUEST` | `422` (or `400`/`404`/`405`) | Semantic parameter/domain `ValueError` or `InvalidRequestError` (e.g., `start_date > end_date`, invalid overrides) | Safe message preserved |
| `UNSUPPORTED_CROP` | `422` | `UnsupportedCropError`, `UnsupportedCropRootingError`, `UnsupportedCropApplicationError` | `error.details.crop_id` included when available |
| `INVALID_SUPPLY_DATA` | `422` | `WaterSourceRegistryError`, `InvalidSupplyDataError` (contradictory supply records or theoretical-only source marked `AVAILABLE`) | Prevents invented supply quantities |
| `DATA_EXPIRED` | `422` | `DataExpiredError` (input records past `valid_until`) | Never treated as valid supply or observation |
| `DATA_UNAVAILABLE` | `503` (configurable) | `DataUnavailableError` (missing required data that cannot be fabricated) | Explicit unavailability |
| `PROVIDER_TIMEOUT` | `503` | `ProviderTimeoutError` (`httpx.TimeoutException` from Open-Meteo, ERA5, or SoilGrids) | Attributes actual provider safely |
| `PROVIDER_UNAVAILABLE` | `503` | `ProviderConnectionError` (DNS/socket/connection failure) | Attributes actual provider safely |
| `PROVIDER_RATE_LIMITED` | `503` | `ProviderRateLimitError` (upstream HTTP `429`) | Preserves `Retry-After` response header |
| `PROVIDER_AUTH_FAILED` | `503` | `ProviderAuthenticationError` / `ProviderAccessVerificationError` (HTTP `401`/`403`) | Never leaks credentials |
| `UPSTREAM_BAD_RESPONSE` | `502` | `DataExtractionError` / `SchemaNormalizationError` (HTTP `4xx`/`5xx`, invalid JSON, incompatible units) | Prevents corrupted schema propagation |
| `INTERNAL_ERROR` | `500` | Unhandled `Exception` or unexpected internal Pydantic `ValidationError` | Generic safe message only |

---

## 4. Data-Quality & Provenance Classifications

Provenance and quality metadata (`backend/app/schemas/common.py`, `backend/app/schemas/data_quality.py`, `backend/app/core/data_quality.py`) explicitly separate factual observations from predictions, models, and assumptions:

### `DataSourceType` Classifications

| Value | Meaning & Scientific Boundary |
|---|---|
| `OBSERVED` | Physical in-situ sensors, weather stations, or verified ground measurements |
| `FORECAST` | Numerical weather predictions (`Open-Meteo` Forecast API); forward-looking uncertainty grows with lead time |
| `REANALYSIS` | Gridded historical atmospheric reanalysis (`ERA5` Archive API); assimilated gridded data, not a station sensor |
| `MODELLED` | Gridded spatial predictions (`ISRIC SoilGrids v2.0`); digital soil mapping estimates, not lab soil tests |
| `DERIVED` | Analytical scientific calculations (FAO-56 `ET₀`, `ETc`, root-zone water accounting, supply reconciliation) |
| `ESTIMATED` | Proxy estimates or explicit scenario assumptions (e.g., scenario depletion presets) |
| `USER_PROVIDED` | Caller-supplied inputs (e.g., operational farm source declarations, efficiency values) |
| `UNAVAILABLE` | Explicitly missing or unverified input where data could not be obtained (never zero-filled or fabricated) |

### Freshness & Availability Semantics

- **`DataAvailabilityStatus`:** `AVAILABLE`, `PARTIAL` (when `missing_indicators` exist or `0 < completeness_ratio < 1.0`), `EXPIRED` (`eval_time > valid_until`), `UNAVAILABLE`.
- **`DataFreshnessStatus`:** `FRESH` (within `fresh_within_seconds`, default 24h), `AGING` (within `stale_after_seconds`, default 7d), `STALE` (older than staleness window), `EXPIRED` (`valid_until` elapsed), `STATIC_REFERENCE` (fixed published reference tables such as FAO-56), `UNKNOWN` (no retrieval timestamp).
- **Anti-Fabrication Invariants (`DataQualityMetadata`):**
  - `FORECAST`, `MODELLED`, `ESTIMATED`, `USER_PROVIDED`, `UNAVAILABLE`, and `EXPIRED` datasets cannot be marked `is_verified=True`.
  - Missing values remain `None` / listed in `missing_indicators` rather than silently replaced by zero.
  - `confidence_score` is never fabricated.

---

## 5. Example API Responses

### Example Success Response (`GET /api/health`)

Response headers include `X-Request-ID: agri-req-001`.

```json
{
  "name": "AgriShield AI",
  "status": "healthy",
  "version": "0.1.0"
}
```

### Example Validation Error Response (`422 Unprocessable Content`)

Request: `GET /api/water-balance?latitude=nan&longitude=79.13&start_date=2024-06-01&end_date=2024-06-03`

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed.",
    "details": {
      "validation_errors": [
        {
          "field": "latitude",
          "message": "Value error, latitude must be a finite numeric value.",
          "type": "value_error"
        }
      ]
    },
    "request_id": "9f8c2a1b4d7e4a8f9b0c1d2e3f4a5b6c"
  },
  "detail": [
    {
      "type": "value_error",
      "loc": ["query", "latitude"],
      "msg": "Value error, latitude must be a finite numeric value.",
      "input": "nan",
      "ctx": {
        "error": "latitude must be a finite numeric value."
      }
    }
  ]
}
```

### Example Upstream Timeout Error Response (`503 Service Unavailable`)

```json
{
  "error": {
    "code": "PROVIDER_TIMEOUT",
    "message": "ISRIC SoilGrids data provider request timed out and is temporarily unavailable.",
    "details": {
      "provider": "ISRIC SoilGrids"
    },
    "request_id": "trace-soil-123"
  },
  "detail": "ISRIC SoilGrids data provider request timed out and is temporarily unavailable."
}
```

---

## 6. Shared HTTP Client Lifecycle & Connection Pooling

All external data providers (`OpenMeteoForecastProvider`, `Era5HistoricalWeatherProvider`, and `SoilGridsProvider`) share common asynchronous HTTP communication infrastructure (`backend/app/ingestion/http_client.py` and `backend/app/core/http_pool.py`):

- **FastAPI Lifespan Pool:** On application startup, `app_lifespan` initializes a pooled `httpx.AsyncClient` stored on `app.state.http_client` with `httpx.Limits(max_connections=HTTP_MAX_CONNECTIONS, max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS)` (defaults: `50` max connections, `20` keep-alive connections). On application shutdown, `close_http_pool` awaits `aclose()` and clears `app.state.http_client`.
- **Dependency Injection Chain:** Route dependencies (`get_weather_service`, `get_soil_service`, `get_water_balance_service`, `get_crop_water_service`, `get_soil_water_service`, `get_irrigation_service`, `get_water_supply_service`) pass `get_shared_http_client(request)` down into providers, reusing the pooled client across concurrent requests without mutating global request state.
- **Standalone & Test Lifecycles:**
  - When an external `client` is passed into a provider, `SharedHttpClient` reuses it across calls and never closes it.
  - When used with `async with Provider(...)`, `SharedHttpClient` allocates one pooled client for the context scope and closes it cleanly on exit.
  - When invoked standalone without an active context or injected client, a bounded ephemeral client is opened and immediately closed after the request completes so transports are not leaked.
- **Provider-Specific Timeouts:** Explicit `connect`, `read`, `write`, and `pool` timeouts are applied per request using each provider's configured timeouts (`OPEN_METEO_*_TIMEOUT_SECONDS` or `SOILGRIDS_*_TIMEOUT_SECONDS`).

---

## 7. Retry, Exponential Backoff & Rate-Limit Policy

Transient upstream transport and server failures are handled centrally in `SharedHttpClient` using `RetryPolicy` (`backend/app/ingestion/retry.py`):

- **Idempotency Guard:** Automated retries apply only to safe, idempotent methods (`GET`, `HEAD`, `OPTIONS`). Non-idempotent requests (e.g., `POST`) fail immediately without automatic retries.
- **Eligible Transient Failures:** `httpx.TimeoutException` (Connect/Read/Write/Pool timeouts), `httpx.RequestError` (DNS/socket/connection errors), HTTP `429` (rate limit), and HTTP `500`, `502`, `503`, `504`.
- **Permanent Failures (Zero Retries):** HTTP `400`, `401`, `403`, `404`, `422`, other non-429 `4xx` responses, malformed JSON bodies, non-object JSON payloads, and provider-level error flags (`error: true` or SoilGrids error payloads) fail after a single attempt.
- **Exponential Backoff & Bounded Jitter:** Delay follows $\min(\text{base} \times 2^{\text{retry\_index}}, \text{max\_backoff})$ (`HTTP_RETRY_BACKOFF_BASE_SECONDS=0.25`, `HTTP_RETRY_BACKOFF_MAX_SECONDS=4.0`), adjusted by symmetric jitter within $\pm \text{HTTP\_RETRY\_JITTER\_FACTOR}$ (`0.2`) and clamped to `[0.0, HTTP_RETRY_BACKOFF_MAX_SECONDS]`.
- **Maximum Attempts & Cumulative Budget:** Retries stop once `HTTP_RETRY_MAX_ATTEMPTS` (`3` total attempts) is reached or when the next sleep would exceed remaining `HTTP_RETRY_MAX_TOTAL_SECONDS` (`10.0`s).
- **`Retry-After` Semantics:** `parse_retry_after` parses both numeric seconds and RFC 7231 HTTP-date headers (UTC-normalized; past dates clamp to `0.0`s; malformed values safely return `None`). If an upstream `Retry-After` delay exceeds either `HTTP_RETRY_BACKOFF_MAX_SECONDS` or the remaining cumulative budget, retries abort immediately so requests never stall, preserving `retry_after_seconds` on `ProviderRateLimitError`.
- **Provider Error Preservation:** Exhausted retries raise provider-attributed `ProviderTimeoutError` (subclass of `ProviderConnectionError`), `ProviderConnectionError`, `ProviderRateLimitError`, `ProviderAuthenticationError`, or `DataExtractionError` mapped by centralized API error handlers without exposing credentials or raw upstream payloads.

---

## 8. Bounded Provider Response Caching & Cache-Hit Provenance

Successful idempotent upstream provider responses (`GET` / `HEAD`) are cached in-process using `BoundedResponseCache` and `ProviderCacheRegistry` (`backend/app/ingestion/response_cache.py`) integrated into `SharedHttpClient` (`backend/app/ingestion/http_client.py`) and FastAPI lifespan (`backend/app/core/http_pool.py`):

- **Provider Isolation & Cache Registry:** `ProviderCacheRegistry` allocates an independent bounded cache per provider (`open_meteo_forecast`, `open_meteo_era5`, `soilgrids`). Responses are deep-copied on write and read, and canonical cache keys (`build_provider_cache_key`) isolate requests by provider namespace, HTTP method, endpoint URL, coordinates, date ranges, granularity, dataset, variables, depth intervals, and statistical layers while stripping sensitive query names and ignoring request headers.
- **Provider-Specific TTL Settings:**
  - `WEATHER_FORECAST_CACHE_TTL_SECONDS` (`900.0`s / 15 minutes default for Open-Meteo Forecast)
  - `ERA5_CACHE_TTL_SECONDS` (`3600.0`s / 1 hour default for Open-Meteo ERA5 Archive)
  - `SOILGRIDS_CACHE_TTL_SECONDS` (`86400.0`s / 24 hours default for static modelled ISRIC SoilGrids v2.0 profiles)
- **Disabling Caching:** Setting a provider's TTL to `0` (`0.0`), passing `use_cache=False` (used by `verify_access()` health probes), or invoking non-idempotent HTTP methods bypasses cache lookup and storage.
- **Bounded LRU & Monotonic Expiration:** Each provider cache enforces `PROVIDER_CACHE_MAX_ENTRIES` (`256` default) with LRU eviction (`collections.OrderedDict`), purges expired entries using a monotonic clock (`time.monotonic`), and clears on FastAPI lifespan shutdown.
- **Single-Flight Concurrency:** Concurrent identical cache misses coalesce onto a single upstream request so duplicate API bursts are avoided, while partial waiter cancellation preserves active followers and upstream exceptions/cancellations leave zero stuck pending entries.
- **Failure Safety:** Connection errors, timeouts, HTTP error statuses (`4xx`/`5xx`), malformed JSON, non-object JSON, and provider error payloads are never cached; existing bounded retries still execute on cache misses and only validated successes enter cache.
- **Cache-Hit Provenance & Freshness Integrity:** Cache hits preserve the original upstream `retrieved_at` UTC timestamp (and original `source_name`, `source_type`, `spatial_resolution_m`, and `confidence_score`) without overwriting `retrieved_at` with cache-hit access time. When exposed on `IngestionResult.cache_metadata`, `retrieved_at` (upstream fetch time), `accessed_at` (cache read time), `cache_age_seconds`, and `from_cache` are kept distinct. Data freshness (`assess_source_metadata_quality`) evaluates age against the original upstream `retrieved_at`, and neither SoilGrids (`MODELLED`) nor ERA5 (`REANALYSIS`) cached payloads are reclassified as live field observations.
- **Known Limitations:** `BoundedResponseCache` is strictly an **in-process, per-worker** memory cache. It does **not** share cached entries or provide invalidation consistency across multiple Gunicorn/Uvicorn worker processes, containers, or distributed hosts.

---

## 9. Upstream Response Safety & Resource Protection

`SharedHttpClient` (`backend/app/ingestion/http_client.py`) and `response_safety.py` (`backend/app/ingestion/response_safety.py`) protect application memory and parsers when consuming upstream provider responses via streaming (`client.stream`):

- **Streaming Response-Size Limit (`HTTP_MAX_RESPONSE_BYTES`):**
  - Default maximum payload size is `10485760` bytes (10 MiB; configurable from 1 KiB to 100 MiB).
  - Declared `Content-Length` headers exceeding `HTTP_MAX_RESPONSE_BYTES` abort immediately before reading any body bytes.
  - Missing, blank, conflicting, or malformed `Content-Length` headers are safely ignored with a warning rather than causing unhandled parser crashes; actual streamed chunks are strictly accounted byte-by-byte via `aiter_bytes()`.
  - Exceeding `HTTP_MAX_RESPONSE_BYTES` raises `ResponseSizeLimitError` (a `DataExtractionError` subclass translated to sanitized HTTP `502 UPSTREAM_BAD_RESPONSE` without exposing raw response bodies or payloads) and immediately closes the HTTP stream.
- **Content-Type Validation:**
  - Successful (`2xx`/`3xx`) responses with a `Content-Type` header must advertise a JSON media type (`application/json`, `text/json`, or `application/<subtype>+json` such as `application/geo+json`), ignoring harmless charset parameters such as `; charset=utf-8`.
  - Unexpected `text/html`, `text/plain`, `application/octet-stream`, `application/xml`, or blank/malformed media types raise `DataExtractionError` before body consumption.
- **Safe JSON & Structure Guards:**
  - Enforces bounded nesting depth (`DEFAULT_MAX_JSON_NESTING_DEPTH = 64`), rejects non-standard `NaN`/`Infinity`/`-Infinity` JSON constants, catches malformed UTF-8 / JSON / `RecursionError` failures as `DataExtractionError`, and requires a top-level JSON object (`dict`).
- **Retry & Cache Interaction:**
  - Retryable upstream HTTP statuses (`429`, `500`, `502`, `503`, `504` — including HTML `502`/`503` gateway error pages) are evaluated from headers before successful-response Content-Type/JSON checks, closing the stream prior to backoff sleep.
  - Permanent failures (`ResponseSizeLimitError`, invalid `Content-Type`, malformed JSON, non-object JSON) are neither retried unnecessarily nor stored in `BoundedResponseCache`.
- **Known Limitations:** Stream-byte accounting protects per-request memory after transport decompression. Content-encoding compression bombs are guarded by keeping `HTTP_MAX_RESPONSE_BYTES` bounded per request; malformed or missing `Content-Length` headers rely on streamed chunk limits rather than rejecting responses upfront.

---

## 10. ERA5 Historical Reanalysis Chunking & Completeness Policy

`Era5HistoricalWeatherProvider` (`backend/app/ingestion/providers/weather/era5.py`) and `HistoricalWeatherSeries` (`backend/app/schemas/weather.py`) enforce strict historical integrity without altering downstream FAO-56 scientific formulas:

- **Bounds & Chunked Date-Range Splitting:**
  - `ERA5_MIN_START_DATE = 1940-01-01`; `end_date` cannot precede `start_date` or exceed current UTC date.
  - Requests exceeding `ERA5_MAX_RANGE_DAYS` (`1827` days / ~5 years default) are rejected prior to network execution (`422` at API boundary, `DataExtractionError` in provider).
  - Ranges spanning more than `ERA5_CHUNK_DAYS` (`366` days default) are split by `split_date_range_into_chunks` into contiguous, non-overlapping, gap-free inclusive `[start, end]` windows executed through `SharedHttpClient` with bounded concurrency (`ERA5_DEFAULT_MAX_CONCURRENT_CHUNKS = 2`) so retries, caching, and response-safety limits apply independently per chunk. Single-chunk queries execute directly as one upstream request.
- **Chronological, Duplicate & Window Validation:**
  - Every chunk payload converts source timestamps using `utc_offset_seconds` to UTC, rejects records outside the requested chunk calendar window or overlapping another chunk, and raises `SchemaNormalizationError` on empty chunks, duplicate timestamps/dates, out-of-order timestamps, non-finite numeric values, or null required fields.
  - Valid zero-valued measurements (e.g., `rainfall_mm = 0.0`, `precipitation_hours = 0.0`, `wind_speed_kmh = 0.0`, `solar_radiation_mj_m2 = 0.0`) are preserved as valid measurements and never misclassified as missing.
- **Partial-Data & Completeness Representation (`HistoricalCompletenessMetadata`):**
  - `COMPLETE`: Every expected timestep (`1/day` for daily, `24/day` for hourly) and all requested ERA5 variables for that granularity are present and finite.
  - `PARTIAL`: Valid historical records are missing expected dates/hours (e.g., ERA5 publication lag or upstream gaps) or requested optional variables are absent/`None`; explicit `missing_dates`, `missing_variables`, `completeness_ratio`, and human-readable `warnings` are attached without interpolating or fabricating missing records.
  - `UNAVAILABLE`: Schema invariant status for zero-record results; zero-record responses and failed/malformed chunks fail fast (`SchemaNormalizationError` / `IngestionError`) rather than silently dropping failed chunks.
- **Provenance & Chunk Caching:**
  - Every chunk preserves `DataSourceType.REANALYSIS` provenance (`25000.0`m ERA5 spatial resolution) and its own `HistoricalChunkProvenance` (`start_date`, `end_date`, `record_count`, original upstream `retrieved_at`, `from_cache`, `cache_age_seconds`).
  - Series-level `source.retrieved_at` and `IngestionResult.fetched_at` track the earliest chunk's original upstream `retrieved_at`, ensuring partial or cached chunks cannot mask stale age behind newer requests.
- **Known Limitations:** Hourly day-completeness checks evaluate UTC/fixed-offset 24-hour blocks because Open-Meteo Archive requests pass `timezone=UTC`. Partial-series usability depends on downstream consumers inspecting `completeness` (or `WaterBalanceService` per-day availability checks) rather than assuming contiguous full coverage.

---

## 11. Provider Observability, Diagnostics & Operational Health

Process-local operational visibility is provided by `ProviderMetricsRegistry` (`backend/app/ingestion/observability.py`) and exposed via read-only diagnostics (`GET /api/diagnostics/providers` in `backend/app/api/routes/diagnostics.py`):

- **Metrics Separation (Operations vs Attempts):**
  - Logical provider operations (`operations_total`, `operations_succeeded`, `operations_failed`, rolling latency summary) are tracked once per `BaseIngestionProvider.ingest` call (and never inflated by internal retries).
  - Transport wire attempts (`http_requests_total`, `http_attempts_total`), `retry_attempts_total`, `retry_exhausted_total`, `timeout_errors_total`, `connection_errors_total`, `rate_limit_429_total`, `retryable_http_errors_total`, `response_size_rejections_total`, and cache outcomes (`cache_hits_total`, `cache_misses_total`, `cache_coalesced_total`) are tracked at the `SharedHttpClient` boundary.
  - ERA5 additionally records `chunks_total`, `chunks_succeeded`, `chunks_failed`, `complete_series_total`, `partial_series_total`, and latest completeness metrics.
- **Cardinality & Thread Safety:** Metrics are keyed strictly by canonical provider identifier (`open_meteo_forecast`, `open_meteo_era5`, `soilgrids`), protected by `threading.Lock`, with a fixed-capacity ring buffer (`deque(maxlen=20)`) of recent outcomes so memory stays bounded.
- **Structured Correlation Logging:** Uses `RequestIdLogFilter` under `agrishield.provider`, logging `provider`, `operation`, `request_id`, `outcome`, `cache_status`, `retry_count`, `duration_ms`, `error_category`, and `completeness` without logging credentials, URLs, raw payloads, or per-day records (`DEBUG` on clean cache hits, `INFO` on live successes, `WARNING` on retries, partial completeness, or failures).
- **Evidence-Based Health States (`HEALTHY`, `DEGRADED`, `UNAVAILABLE`, `UNKNOWN`):**
  - `UNKNOWN`: No observed provider operations since startup, or latest activity exceeds the staleness threshold (`3600s` default) — idle startup and old history never report `HEALTHY`.
  - `HEALTHY`: Recent clean success within active window (`900s` default) with zero recent failures, retries, or rate-limit events.
  - `DEGRADED`: Recent intermittent failures, HTTP retries, or `429` rate limits within the observation window.
  - `UNAVAILABLE`: Latest failure with no recent successes (or `>= 3` consecutive failures).
- **Read-Only Endpoint:** `GET /api/diagnostics/providers` never issues upstream network probes and reflects only telemetry collected inside the current backend worker process.

---

## 12. Per-Provider Circuit Breaker & Controlled Recovery

To avoid hammering failing upstream APIs during prolonged outages while preserving safe recovery, `CircuitBreaker` and `ProviderCircuitBreakerRegistry` (`backend/app/ingestion/circuit_breaker.py`) wrap live upstream HTTP calls in `SharedHttpClient`:

- **Isolated State Machines:** `ProviderCircuitBreakerRegistry` maintains independent breaker instances for `open_meteo_forecast`, `open_meteo_era5`, and `soilgrids`, initialized during `app_lifespan` and reset cleanly on shutdown.
- **Configuration & Conservative Defaults (`backend/app/core/config.py`):**
  - `PROVIDER_CIRCUIT_BREAKER_ENABLED=True` (allows explicit opt-out)
  - `PROVIDER_CIRCUIT_FAILURE_THRESHOLD=5` (avoids tripping on minor blips already absorbed by retries)
  - `PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS=30.0` (monotonic cooldown before recovery trial)
  - `PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS=1` (single bounded recovery probe by default)
- **Failure Accounting Rules (`is_circuit_countable_failure`):**
  - Counts upstream `ProviderTimeoutError`, `ProviderConnectionError`, `ProviderRateLimitError`, `ProviderAuthenticationError`/`ProviderAccessVerificationError`, `ResponseSizeLimitError`, and HTTP `5xx` `DataExtractionError`s once per logical upstream call (internal retry attempts inside `SharedHttpClient` count as one logical breaker outcome).
  - Never counts caller `asyncio.CancelledError`, local coordinate/parameter validation errors, schema normalization issues, HTTP `4xx` client rejections (`400`/`404`/`422`), or circuit-open rejections themselves.
- **States & Cache Interaction:**
  - `CLOSED` admits upstream requests; reaching `failure_threshold` trips to `OPEN`.
  - `OPEN` blocks live requests immediately with `ProviderCircuitOpenError` (mapped by FastAPI error handlers to sanitized HTTP `503 PROVIDER_UNAVAILABLE` with `Retry-After`) until monotonic `recovery_timeout_seconds` elapses (`time.monotonic`, immune to wall-clock jumps).
  - `HALF_OPEN` admits at most `half_open_max_calls` concurrent trial probes: success transitions to `CLOSED`, while failure reopens to `OPEN` and restarts cooldown.
  - Cache hits from `BoundedResponseCache` never close an `OPEN` breaker or count as proof of live provider recovery, while expired or missing cache misses must clear `before_call()` before touching upstream.
- **Diagnostics:** `GET /api/diagnostics/providers` exposes per-provider `circuit_breaker` state, consecutive failures, opens, half-open transitions, recoveries, rejections while open, transition timestamp, and `recovery_eligible` without triggering external calls, keeping circuit state distinct from `health_status`.
