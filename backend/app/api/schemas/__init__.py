"""API request and response schemas for AgriShield AI."""

from app.api.schemas.crop_water import CropWaterQuery
from app.api.schemas.soil import SoilProfileQuery
from app.api.schemas.water_balance import WaterBalanceQuery
from app.api.schemas.weather import (
    HistoricalWeatherQuery,
    WeatherForecastQuery,
    WeatherForecastResponse,
)

__all__ = [
    "CropWaterQuery",
    "HistoricalWeatherQuery",
    "SoilProfileQuery",
    "WaterBalanceQuery",
    "WeatherForecastQuery",
    "WeatherForecastResponse",
]
