"""Registry loader and validation utilities for sourced crop coefficient profiles."""

from functools import lru_cache
import json
from pathlib import Path
from typing import Dict, List, Optional

from app.schemas.crop_coefficient import CropCoefficientProfile

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent / "fao56_profiles.json"


class UnsupportedCropError(ValueError):
    """Raised when a requested crop is absent from the verified coefficient registry."""

    def __init__(self, crop_id: str, reason: Optional[str] = None) -> None:
        self.crop_id = crop_id
        self.reason = reason or f"No verified crop coefficient profile is available for crop '{crop_id}'."
        super().__init__(self.reason)


class CropCoefficientRegistry:
    """Validated in-memory registry of sourced FAO-56 crop coefficient profiles."""

    def __init__(
        self,
        *,
        dataset_version: str,
        reference_source: str,
        profiles: List[CropCoefficientProfile],
        unsupported_crops: Optional[Dict[str, str]] = None,
    ) -> None:
        if not dataset_version.strip():
            raise ValueError("dataset_version must not be blank")
        if not reference_source.strip():
            raise ValueError("reference_source must not be blank")

        self.dataset_version = dataset_version
        self.reference_source = reference_source
        self._profiles: Dict[str, CropCoefficientProfile] = {}

        for profile in profiles:
            key = self._normalize_crop_id(profile.crop_id)
            if key in self._profiles:
                raise ValueError(f"Duplicate crop_id detected in crop coefficient registry: '{key}'")
            self._profiles[key] = profile

        self._unsupported_crops: Dict[str, str] = {
            self._normalize_crop_id(k): str(v) for k, v in (unsupported_crops or {}).items()
        }

    @staticmethod
    def _normalize_crop_id(crop_id: str) -> str:
        return crop_id.strip().lower()

    @classmethod
    def from_json_file(cls, path: Path = DEFAULT_REGISTRY_PATH) -> "CropCoefficientRegistry":
        """Load and validate a crop coefficient registry from a JSON file."""
        raw_text = path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise ValueError("Crop coefficient registry root JSON must be an object")

        dataset_version = payload.get("dataset_version")
        reference_source = payload.get("reference_source")
        raw_profiles = payload.get("profiles")
        unsupported_crops = payload.get("unsupported_crops", {})

        if not isinstance(dataset_version, str) or not dataset_version.strip():
            raise ValueError("Registry must define a non-empty 'dataset_version'")
        if not isinstance(reference_source, str) or not reference_source.strip():
            raise ValueError("Registry must define a non-empty 'reference_source'")
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ValueError("Registry must contain a non-empty 'profiles' list")
        if not isinstance(unsupported_crops, dict):
            raise ValueError("Registry 'unsupported_crops' must be an object when present")

        validated_profiles = [CropCoefficientProfile.model_validate(item) for item in raw_profiles]
        return cls(
            dataset_version=dataset_version,
            reference_source=reference_source,
            profiles=validated_profiles,
            unsupported_crops=unsupported_crops,
        )

    def get_profile(self, crop_id: str) -> Optional[CropCoefficientProfile]:
        """Return the validated CropCoefficientProfile for crop_id, or None if unsupported."""
        if not crop_id or not crop_id.strip():
            return None
        return self._profiles.get(self._normalize_crop_id(crop_id))

    def require_profile(self, crop_id: str) -> CropCoefficientProfile:
        """Return CropCoefficientProfile for crop_id or raise UnsupportedCropError."""
        profile = self.get_profile(crop_id)
        if profile is None:
            raise UnsupportedCropError(crop_id, self.get_unsupported_reason(crop_id))
        return profile

    def get_unsupported_reason(self, crop_id: str) -> str:
        """Return an explicit scientific rationale if documented, or a generic unsupported message."""
        key = self._normalize_crop_id(crop_id) if crop_id else ""
        if key in self._unsupported_crops:
            return self._unsupported_crops[key]
        supported = ", ".join(sorted(self._profiles.keys()))
        return (
            f"Crop '{crop_id}' is not supported in dataset '{self.dataset_version}'. "
            f"Supported crops: {supported}."
        )

    def list_crop_ids(self) -> List[str]:
        """Return sorted supported crop identifiers."""
        return sorted(self._profiles.keys())

    def list_profiles(self) -> List[CropCoefficientProfile]:
        """Return all validated profiles sorted by crop_id."""
        return [self._profiles[k] for k in sorted(self._profiles.keys())]

    def list_unsupported_crops(self) -> Dict[str, str]:
        """Return documented unsupported candidate crops and exclusion reasons."""
        return dict(self._unsupported_crops)


@lru_cache(maxsize=1)
def get_default_registry() -> CropCoefficientRegistry:
    """Return the cached default FAO-56 crop coefficient registry."""
    return CropCoefficientRegistry.from_json_file(DEFAULT_REGISTRY_PATH)


def get_crop_profile(crop_id: str) -> Optional[CropCoefficientProfile]:
    """Lookup a crop coefficient profile from the default registry."""
    return get_default_registry().get_profile(crop_id)


def list_supported_crop_ids() -> List[str]:
    """List supported crop identifiers in the default registry."""
    return get_default_registry().list_crop_ids()


def list_crop_profiles() -> List[CropCoefficientProfile]:
    """List all crop coefficient profiles in the default registry."""
    return get_default_registry().list_profiles()


def get_unsupported_crop_reason(crop_id: str) -> str:
    """Explain why an unsupported crop cannot be resolved in the default registry."""
    return get_default_registry().get_unsupported_reason(crop_id)
