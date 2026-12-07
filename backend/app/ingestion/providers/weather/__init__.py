"""Weather data provider adapters for AgriShield AI."""

from app.ingestion.providers.weather.era5 import (
    Era5Dataset,
    Era5Granularity,
    Era5HistoricalWeatherProvider,
    Era5Parameters,
)
from app.ingestion.providers.weather.open_meteo import (
    ForecastGranularity,
    OpenMeteoForecastParameters,
    OpenMeteoForecastProvider,
)

__all__ = [
    "Era5Dataset",
    "Era5Granularity",
    "Era5HistoricalWeatherProvider",
    "Era5Parameters",
    "ForecastGranularity",
    "OpenMeteoForecastParameters",
    "OpenMeteoForecastProvider",
]
