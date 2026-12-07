"""Soil data provider adapters for AgriShield AI."""

from app.ingestion.providers.soil.soilgrids import (
    DEFAULT_SOIL_DEPTHS,
    DEFAULT_SOIL_PROPERTIES,
    DEFAULT_SOIL_VALUES,
    SOILGRIDS_DATASET_NAME,
    SOILGRIDS_MODEL_VERSION,
    SOILGRIDS_SPATIAL_RESOLUTION_M,
    SOILGRIDS_UNCERTAINTY_SCALE,
    SoilDepthCode,
    SoilGridsParameters,
    SoilGridsProvider,
    SoilPropertyCode,
    SoilStatValue,
)

__all__ = [
    "DEFAULT_SOIL_DEPTHS",
    "DEFAULT_SOIL_PROPERTIES",
    "DEFAULT_SOIL_VALUES",
    "SOILGRIDS_DATASET_NAME",
    "SOILGRIDS_MODEL_VERSION",
    "SOILGRIDS_SPATIAL_RESOLUTION_M",
    "SOILGRIDS_UNCERTAINTY_SCALE",
    "SoilDepthCode",
    "SoilGridsParameters",
    "SoilGridsProvider",
    "SoilPropertyCode",
    "SoilStatValue",
]
