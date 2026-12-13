"""Sourced FAO-56 Table 22 crop rooting depth and depletion fraction registry."""

from app.data.crop_rooting.registry import (
    DEFAULT_ROOTING_REGISTRY_PATH,
    CropRootingRegistry,
    UnsupportedCropRootingError,
    get_crop_rooting_profile,
    get_default_rooting_registry,
    get_unsupported_rooting_reason,
    list_crop_rooting_profiles,
    list_supported_rooting_crop_ids,
)

__all__ = [
    "DEFAULT_ROOTING_REGISTRY_PATH",
    "CropRootingRegistry",
    "UnsupportedCropRootingError",
    "get_default_rooting_registry",
    "get_crop_rooting_profile",
    "list_supported_rooting_crop_ids",
    "list_crop_rooting_profiles",
    "get_unsupported_rooting_reason",
]
