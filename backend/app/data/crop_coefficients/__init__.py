"""Sourced FAO-56 crop coefficient dataset registry package."""

from app.data.crop_coefficients.registry import (
    DEFAULT_REGISTRY_PATH,
    CropCoefficientRegistry,
    UnsupportedCropError,
    get_crop_profile,
    get_default_registry,
    get_unsupported_crop_reason,
    list_crop_profiles,
    list_supported_crop_ids,
)

__all__ = [
    "DEFAULT_REGISTRY_PATH",
    "CropCoefficientRegistry",
    "UnsupportedCropError",
    "get_default_registry",
    "get_crop_profile",
    "list_supported_crop_ids",
    "list_crop_profiles",
    "get_unsupported_crop_reason",
]
