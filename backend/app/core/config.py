import math
from typing import Any, List, Union
from urllib.parse import urlparse
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "AgriShield AI"
    DESCRIPTION: str = "AI-Powered Agricultural Intelligence and Water Security Network"
    VERSION: str = "0.1.0"
    API_V1_STR: str = "/api"
    ENVIRONMENT: str = "development"
    DEBUG: bool = True

    # Server configuration
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # CORS configuration
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # Weather provider configuration (Open-Meteo)
    OPEN_METEO_FORECAST_URL: str = Field(
        default="https://api.open-meteo.com/v1/forecast",
        description="Base endpoint URL for the Open-Meteo Weather Forecast API",
    )
    OPEN_METEO_ARCHIVE_URL: str = Field(
        default="https://archive-api.open-meteo.com/v1/archive",
        description="Base endpoint URL for the Open-Meteo Historical Weather Archive API",
    )
    OPEN_METEO_CONNECT_TIMEOUT_SECONDS: float = Field(
        default=5.0,
        gt=0.0,
        le=60.0,
        description="HTTP connection timeout in seconds for Open-Meteo API requests",
    )
    OPEN_METEO_READ_TIMEOUT_SECONDS: float = Field(
        default=15.0,
        gt=0.0,
        le=120.0,
        description="HTTP read timeout in seconds for Open-Meteo API requests",
    )
    OPEN_METEO_USER_AGENT: str = Field(
        default="AgriShield-AI/0.1.0",
        min_length=1,
        description="HTTP User-Agent header sent with Open-Meteo API requests",
    )

    # Soil provider configuration (ISRIC SoilGrids REST API v2.0)
    SOILGRIDS_API_URL: str = Field(
        default="https://rest.isric.org/soilgrids/v2.0",
        description="Base endpoint URL for the ISRIC SoilGrids REST API v2.0",
    )
    SOILGRIDS_CONNECT_TIMEOUT_SECONDS: float = Field(
        default=5.0,
        gt=0.0,
        le=60.0,
        description="HTTP connection timeout in seconds for ISRIC SoilGrids API requests",
    )
    SOILGRIDS_READ_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        gt=0.0,
        le=120.0,
        description="HTTP read timeout in seconds for ISRIC SoilGrids API requests",
    )
    SOILGRIDS_USER_AGENT: str = Field(
        default="AgriShield-AI/0.1.0",
        min_length=1,
        description="HTTP User-Agent header sent with ISRIC SoilGrids API requests",
    )

    # Shared HTTP connection pooling, response safety, and bounded retry configuration
    HTTP_MAX_CONNECTIONS: int = Field(
        default=50,
        ge=1,
        le=500,
        description="Maximum total concurrent HTTP connections in the shared client pool",
    )
    HTTP_MAX_KEEPALIVE_CONNECTIONS: int = Field(
        default=20,
        ge=1,
        le=500,
        description="Maximum idle keep-alive connections retained in the shared pool (must be <= HTTP_MAX_CONNECTIONS)",
    )
    HTTP_MAX_RESPONSE_BYTES: int = Field(
        default=10 * 1024 * 1024,
        ge=1024,
        le=100 * 1024 * 1024,
        description="Maximum permitted upstream HTTP response payload size in bytes (1 KiB - 100 MiB)",
    )
    HTTP_RETRY_MAX_ATTEMPTS: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum total request attempts per upstream call (including initial attempt)",
    )
    HTTP_RETRY_BACKOFF_BASE_SECONDS: float = Field(
        default=0.25,
        ge=0.0,
        le=10.0,
        description="Initial exponential backoff delay in seconds before the first retry",
    )
    HTTP_RETRY_BACKOFF_MAX_SECONDS: float = Field(
        default=4.0,
        ge=0.0,
        le=60.0,
        description="Maximum per-retry backoff delay in seconds (must be >= HTTP_RETRY_BACKOFF_BASE_SECONDS)",
    )
    HTTP_RETRY_MAX_TOTAL_SECONDS: float = Field(
        default=10.0,
        gt=0.0,
        le=120.0,
        description="Upper bound on cumulative retry sleep duration in seconds for a single request",
    )
    HTTP_RETRY_JITTER_FACTOR: float = Field(
        default=0.2,
        ge=0.0,
        le=0.5,
        description="Bounded symmetric jitter fraction applied to retry delays (0.0 - 0.5)",
    )

    # Bounded in-process provider response cache configuration (0 disables TTL caching per provider)
    WEATHER_FORECAST_CACHE_TTL_SECONDS: float = Field(
        default=900.0,
        ge=0.0,
        le=86_400.0,
        description="TTL in seconds for cached Open-Meteo weather forecast responses (default 15 minutes)",
    )
    ERA5_CACHE_TTL_SECONDS: float = Field(
        default=3600.0,
        ge=0.0,
        le=604_800.0,
        description="TTL in seconds for cached Open-Meteo ERA5 historical reanalysis responses (default 1 hour)",
    )
    SOILGRIDS_CACHE_TTL_SECONDS: float = Field(
        default=86_400.0,
        ge=0.0,
        le=604_800.0,
        description="TTL in seconds for cached static ISRIC SoilGrids soil profile responses (default 24 hours)",
    )
    PROVIDER_CACHE_MAX_ENTRIES: int = Field(
        default=256,
        ge=1,
        le=10_000,
        description="Maximum number of cached entries retained in bounded LRU memory per provider cache",
    )

    # ERA5 historical weather query chunking and span bounds
    ERA5_CHUNK_DAYS: int = Field(
        default=366,
        ge=1,
        le=3660,
        description="Maximum calendar days fetched per upstream ERA5 archive HTTP chunk (must be <= ERA5_MAX_RANGE_DAYS)",
    )
    ERA5_MAX_RANGE_DAYS: int = Field(
        default=1827,
        ge=1,
        le=7305,
        description="Maximum total calendar days permitted in a single ERA5 historical weather request (~5 years)",
    )

    # Provider-specific circuit breaker and controlled recovery settings
    PROVIDER_CIRCUIT_BREAKER_ENABLED: bool = Field(
        default=True,
        description="Enable per-provider circuit breaking to halt repeated requests during upstream outages",
    )
    PROVIDER_CIRCUIT_FAILURE_THRESHOLD: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Consecutive countable upstream failures required to trip a CLOSED breaker to OPEN",
    )
    PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        gt=0.0,
        le=3600.0,
        description="Monotonic cooldown duration in seconds before an OPEN breaker allows a HALF_OPEN trial",
    )
    PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS: int = Field(
        default=1,
        ge=1,
        le=20,
        description="Maximum concurrent trial calls permitted while a breaker is HALF_OPEN",
    )

    @field_validator("OPEN_METEO_FORECAST_URL", "OPEN_METEO_ARCHIVE_URL", "SOILGRIDS_API_URL")
    @classmethod
    def validate_provider_url(cls, v: str) -> str:
        cleaned = v.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "Provider endpoint URL must be a valid HTTP or HTTPS URL"
            )
        return cleaned

    @field_validator("OPEN_METEO_USER_AGENT", "SOILGRIDS_USER_AGENT")
    @classmethod
    def validate_user_agent(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Provider User-Agent must not be blank")
        return cleaned

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @field_validator(
        "HTTP_MAX_CONNECTIONS",
        "HTTP_MAX_KEEPALIVE_CONNECTIONS",
        "HTTP_MAX_RESPONSE_BYTES",
        "HTTP_RETRY_MAX_ATTEMPTS",
        "HTTP_RETRY_BACKOFF_BASE_SECONDS",
        "HTTP_RETRY_BACKOFF_MAX_SECONDS",
        "HTTP_RETRY_MAX_TOTAL_SECONDS",
        "HTTP_RETRY_JITTER_FACTOR",
        "WEATHER_FORECAST_CACHE_TTL_SECONDS",
        "ERA5_CACHE_TTL_SECONDS",
        "SOILGRIDS_CACHE_TTL_SECONDS",
        "PROVIDER_CACHE_MAX_ENTRIES",
        "ERA5_CHUNK_DAYS",
        "ERA5_MAX_RANGE_DAYS",
        "PROVIDER_CIRCUIT_FAILURE_THRESHOLD",
        "PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS",
        "PROVIDER_CIRCUIT_HALF_OPEN_MAX_CALLS",
        mode="before",
    )
    @classmethod
    def reject_boolean_resilience_settings(cls, v: Any, info) -> Any:
        if isinstance(v, bool):
            raise ValueError(f"{info.field_name} must be numeric, not boolean.")
        return v

    @field_validator(
        "HTTP_RETRY_BACKOFF_BASE_SECONDS",
        "HTTP_RETRY_BACKOFF_MAX_SECONDS",
        "HTTP_RETRY_MAX_TOTAL_SECONDS",
        "HTTP_RETRY_JITTER_FACTOR",
        "WEATHER_FORECAST_CACHE_TTL_SECONDS",
        "ERA5_CACHE_TTL_SECONDS",
        "SOILGRIDS_CACHE_TTL_SECONDS",
        "PROVIDER_CIRCUIT_RECOVERY_TIMEOUT_SECONDS",
    )
    @classmethod
    def require_finite_resilience_floats(cls, v: float, info) -> float:
        if not math.isfinite(v):
            raise ValueError(f"{info.field_name} must be finite.")
        return v

    @model_validator(mode="after")
    def validate_resilience_relationships(self) -> "Settings":
        if self.HTTP_MAX_KEEPALIVE_CONNECTIONS > self.HTTP_MAX_CONNECTIONS:
            raise ValueError(
                "HTTP_MAX_KEEPALIVE_CONNECTIONS cannot exceed HTTP_MAX_CONNECTIONS."
            )
        if self.HTTP_RETRY_BACKOFF_MAX_SECONDS < self.HTTP_RETRY_BACKOFF_BASE_SECONDS:
            raise ValueError(
                "HTTP_RETRY_BACKOFF_MAX_SECONDS cannot be less than HTTP_RETRY_BACKOFF_BASE_SECONDS."
            )
        if self.ERA5_CHUNK_DAYS > self.ERA5_MAX_RANGE_DAYS:
            raise ValueError(
                "ERA5_CHUNK_DAYS cannot exceed ERA5_MAX_RANGE_DAYS."
            )
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
