from datetime import date, datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.common import DataSourceMetadata
from app.schemas.location import LocationReference


class WeatherObservation(BaseModel):
    """Ground-truth or in-situ weather observation.
    
    All measurable variables use explicit standard units:
    temperature (°C), rainfall (mm), humidity (%), wind speed (km/h),
    wind direction (degrees), solar radiation (MJ/m²/day), and ET0 (mm/day).
    """

    observation_id: str = Field(..., description="Unique observation identifier")
    timestamp: datetime = Field(..., description="Date and time when measurements were recorded (UTC/ISO-8601)")
    location: LocationReference = Field(..., description="Geographic administrative location of the weather station or sensor")
    temperature_c: float = Field(
        ...,
        description="Current ambient dry-bulb temperature in °C",
    )
    temp_min_c: Optional[float] = Field(
        default=None,
        description="Minimum temperature recorded during the observation period in °C",
    )
    temp_max_c: Optional[float] = Field(
        default=None,
        description="Maximum temperature recorded during the observation period in °C",
    )
    relative_humidity_pct: float = Field(
        ...,
        ge=0.0,
        le=100.0,
        description="Relative humidity in percentage (0 - 100%)",
    )
    rainfall_mm: float = Field(
        ...,
        ge=0.0,
        description="Accumulated precipitation depth in millimeters (mm)",
    )
    wind_speed_kmh: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Wind speed in kilometers per hour (km/h)",
    )
    wind_direction_deg: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=360.0,
        description="Wind direction in degrees from true North (0 - 360°)",
    )
    solar_radiation_mj_m2: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Global daily solar radiation in megajoules per square meter (MJ/m²/day)",
    )
    reference_et0_mm: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="FAO-56 Penman-Monteith reference evapotranspiration in mm/day",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Provenance identifying the observation station and ingest timestamp",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_temperature_bounds(self) -> "WeatherObservation":
        if self.temp_min_c is not None and self.temp_max_c is not None:
            if self.temp_min_c > self.temp_max_c:
                raise ValueError(
                    f"temp_min_c ({self.temp_min_c}°C) cannot exceed temp_max_c ({self.temp_max_c}°C)"
                )
        return self


class WeatherForecastPoint(BaseModel):
    """Numerical weather forecast for a discrete target time."""

    forecast_generated_at: datetime = Field(
        ...,
        description="Model run initialization timestamp",
    )
    forecast_target_time: datetime = Field(
        ...,
        description="Projected valid timestamp for the weather conditions",
    )
    lead_time_hours: int = Field(
        ...,
        ge=0,
        description="Forecast horizon lead time in hours",
    )
    location: LocationReference = Field(..., description="Target geographical location")
    temp_min_c: float = Field(..., description="Projected minimum temperature in °C")
    temp_max_c: float = Field(..., description="Projected maximum temperature in °C")
    expected_rainfall_mm: float = Field(
        ...,
        ge=0.0,
        description="Quantitative precipitation forecast (QPF) in mm",
    )
    rainfall_probability_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Probability of precipitation (PoP) in percentage (0 - 100%)",
    )
    relative_humidity_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Projected mean relative humidity in %",
    )
    relative_humidity_min_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Projected daily minimum relative humidity at 2m in %",
    )
    relative_humidity_max_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Projected daily maximum relative humidity at 2m in %",
    )
    wind_speed_kmh: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Projected wind speed (or daily maximum wind speed) at 10m in km/h",
    )
    wind_speed_mean_kmh: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Projected daily mean wind speed at 10m in km/h",
    )
    solar_radiation_mj_m2: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Projected daily incoming shortwave solar radiation sum in MJ/m²/day",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Forecast model metadata (e.g. IMD GFS, ECMWF)",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_forecast_timings_and_temps(self) -> "WeatherForecastPoint":
        if self.forecast_target_time < self.forecast_generated_at:
            raise ValueError(
                f"forecast_target_time ({self.forecast_target_time}) cannot precede forecast_generated_at ({self.forecast_generated_at})"
            )
        if self.temp_min_c > self.temp_max_c:
            raise ValueError(
                f"temp_min_c ({self.temp_min_c}°C) cannot exceed temp_max_c ({self.temp_max_c}°C)"
            )
        if (
            self.relative_humidity_min_pct is not None
            and self.relative_humidity_max_pct is not None
            and self.relative_humidity_min_pct > self.relative_humidity_max_pct
        ):
            raise ValueError(
                f"relative_humidity_min_pct ({self.relative_humidity_min_pct}%) cannot exceed relative_humidity_max_pct ({self.relative_humidity_max_pct}%)"
            )
        return self


class WeatherForecastSeries(BaseModel):
    """Ordered collection of sequential forecast points for a multi-day window."""

    series_id: str = Field(..., description="Unique identifier for the forecast bundle")
    generated_at: datetime = Field(..., description="Creation timestamp of the forecast package")
    location: LocationReference = Field(..., description="Target geographic jurisdiction")
    points: List[WeatherForecastPoint] = Field(
        ...,
        min_length=1,
        description="Sequential list of forecast timesteps",
    )
    source: DataSourceMetadata = Field(..., description="Forecast issuing authority / model")

    model_config = ConfigDict(extra="forbid")


class HistoricalWeatherPoint(BaseModel):
    """Single historical weather timestep from reanalysis or archival weather products.

    Distinct from `WeatherObservation` (in-situ physical sensors) and
    `WeatherForecastPoint` (future predictions). Standard units:
    temperature (°C), rainfall (mm), precipitation duration (hours),
    relative humidity (%), and wind speed (km/h).
    """

    timestamp: datetime = Field(
        ...,
        description="Timezone-aware UTC timestamp of the historical hour or calendar day start",
    )
    location: LocationReference = Field(..., description="Target geographical location")
    temperature_c: Optional[float] = Field(
        default=None,
        description="Air temperature at 2m in °C (populated for hourly records or daily mean)",
    )
    temp_min_c: Optional[float] = Field(
        default=None,
        description="Minimum daily air temperature at 2m in °C",
    )
    temp_max_c: Optional[float] = Field(
        default=None,
        description="Maximum daily air temperature at 2m in °C",
    )
    relative_humidity_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Mean relative humidity at 2m in percentage (0 - 100%)",
    )
    relative_humidity_min_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Minimum daily relative humidity at 2m in percentage (0 - 100%)",
    )
    relative_humidity_max_pct: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Maximum daily relative humidity at 2m in percentage (0 - 100%)",
    )
    rainfall_mm: float = Field(
        ...,
        ge=0.0,
        description="Total precipitation (rain + showers + snowmelt) in millimeters (mm)",
    )
    precipitation_hours: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=24.0,
        description="Number of hours with measurable precipitation within the day (hours)",
    )
    wind_speed_kmh: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Wind speed (or daily maximum wind speed) at 10m in km/h",
    )
    wind_speed_mean_kmh: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily mean wind speed at 10m in km/h",
    )
    solar_radiation_mj_m2: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Daily incoming shortwave solar radiation sum in MJ/m²/day",
    )
    source: DataSourceMetadata = Field(
        ...,
        description="Provenance metadata identifying the reanalysis dataset and retrieval timestamp",
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_temperatures(self) -> "HistoricalWeatherPoint":
        if self.temp_min_c is not None and self.temp_max_c is not None:
            if self.temp_min_c > self.temp_max_c:
                raise ValueError(
                    f"temp_min_c ({self.temp_min_c}°C) cannot exceed temp_max_c ({self.temp_max_c}°C)"
                )
        if self.temperature_c is None and (
            self.temp_min_c is None or self.temp_max_c is None
        ):
            raise ValueError(
                "HistoricalWeatherPoint requires temperature_c or both temp_min_c and temp_max_c."
            )
        if (
            self.relative_humidity_min_pct is not None
            and self.relative_humidity_max_pct is not None
            and self.relative_humidity_min_pct > self.relative_humidity_max_pct
        ):
            raise ValueError(
                f"relative_humidity_min_pct ({self.relative_humidity_min_pct}%) cannot exceed relative_humidity_max_pct ({self.relative_humidity_max_pct}%)"
            )
        return self


class HistoricalWeatherSeries(BaseModel):
    """Ordered collection of historical weather reanalysis points over a date window."""

    series_id: str = Field(..., description="Unique identifier for the historical weather bundle")
    dataset: str = Field(..., description="Reanalysis dataset identifier (e.g., 'ERA5')")
    granularity: Literal["hourly", "daily"] = Field(
        ...,
        description="Temporal granularity of the series ('hourly' or 'daily')",
    )
    start_date: date = Field(..., description="Inclusive start date of the historical series")
    end_date: date = Field(..., description="Inclusive end date of the historical series")
    location: LocationReference = Field(..., description="Target geographic jurisdiction")
    points: List[HistoricalWeatherPoint] = Field(
        ...,
        min_length=1,
        description="Sequential list of historical weather points",
    )
    source: DataSourceMetadata = Field(..., description="Reanalysis provider and dataset provenance")

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_date_window(self) -> "HistoricalWeatherSeries":
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot precede start_date ({self.start_date})"
            )
        return self

