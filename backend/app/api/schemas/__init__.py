"""API request and response schemas for AgriShield AI."""

from app.api.schemas.crop_water import CropWaterQuery
from app.api.schemas.irrigation import IrrigationRecommendationQuery
from app.api.schemas.soil import SoilProfileQuery
from app.api.schemas.soil_water import SoilWaterBalanceQuery
from app.api.schemas.water_balance import WaterBalanceQuery
from app.api.schemas.water_supply import WaterSupplyAssessmentQuery
from app.api.schemas.weather import (
    HistoricalWeatherQuery,
    WeatherForecastQuery,
    WeatherForecastResponse,
)

__all__ = [
    "CropWaterQuery",
    "HistoricalWeatherQuery",
    "IrrigationRecommendationQuery",
    "SoilProfileQuery",
    "SoilWaterBalanceQuery",
    "WaterBalanceQuery",
    "WaterSupplyAssessmentQuery",
    "WeatherForecastQuery",
    "WeatherForecastResponse",
]
