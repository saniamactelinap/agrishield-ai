from typing import List, Union
from urllib.parse import urlparse
from pydantic import Field, field_validator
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

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
