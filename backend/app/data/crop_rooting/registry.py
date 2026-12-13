"""Registry loader and lookup helpers for FAO-56 Table 22 crop rooting profiles."""

from functools import lru_cache
import json
from pathlib import Path
from typing import Dict, List, Optional

from app.schemas.soil_water import CropRootingProfile

DEFAULT_ROOTING_REGISTRY_PATH = Path(__file__).resolve().parent / "fao56_rooting_profiles.json"


class UnsupportedCropRootingError(ValueError):
    """Raised when a requested crop lacks a verified rooting depth profile."""

    def __init__(self, crop_id: str, reason: Optional[str] = None) -> None:
        self.crop_id = crop_id
        self.reason = reason or f"No verified crop rooting depth profile is available for crop '{crop_id}'."
        super().__init__(self.reason)


class CropRootingRegistry:
    """Validated in-memory registry of sourced FAO-56 crop rooting profiles."""

    def __init__(
        self,
        *,
        dataset_version: str,
        source_publication: str,
        profiles: List[CropRootingProfile],
        unsupported_crops: Optional[Dict[str, str]] = None,
    ) -> None:
        if not dataset_version.strip():
            raise ValueError("dataset_version must not be blank")
        if not source_publication.strip():
            raise ValueError("source_publication must not be blank")

        self.dataset_version = dataset_version
        self.source_publication = source_publication
        self._profiles: Dict[str, CropRootingProfile] = {}

        for profile in profiles:
            key = self._normalize_crop_id(profile.crop_id)
            if key in self._profiles:
                raise ValueError(f"Duplicate crop_id detected in crop rooting registry: '{key}'")
            self._profiles[key] = profile

        self._unsupported_crops: Dict[str, str] = {
            self._normalize_crop_id(k): str(v) for k, v in (unsupported_crops or {}).items()
        }

    @staticmethod
    def _normalize_crop_id(crop_id: str) -> str:
        return crop_id.strip().lower()

    @classmethod
    def from_json_file(cls, path: Path = DEFAULT_ROOTING_REGISTRY_PATH) -> "CropRootingRegistry":
        """Load and validate a crop rooting registry from JSON."""
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Crop rooting registry JSON root must be an object")

        dataset_version = payload.get("dataset_version")
        source_publication = payload.get("source_publication")
        raw_profiles = payload.get("profiles")
        unsupported_crops = payload.get("unsupported_crops", {})

        if not isinstance(dataset_version, str) or not dataset_version.strip():
            raise ValueError("Rooting registry must define a non-empty 'dataset_version'")
        if not isinstance(source_publication, str) or not source_publication.strip():
            raise ValueError("Rooting registry must define a non-empty 'source_publication'")
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ValueError("Rooting registry must contain a non-empty 'profiles' list")
        if not isinstance(unsupported_crops, dict):
            raise ValueError("Rooting registry 'unsupported_crops' must be an object when present")

        validated = [CropRootingProfile.model_validate(item) for item in raw_profiles]
        return cls(
            dataset_version=dataset_version,
            source_publication=source_publication,
            profiles=validated,
            unsupported_crops=unsupported_crops,
        )

    def get_profile(self, crop_id: str) -> Optional[CropRootingProfile]:
        """Return CropRootingProfile for crop_id or None if unsupported."""
        if not crop_id or not crop_id.strip():
            return None
        return self._profiles.get(self._normalize_crop_id(crop_id))

    def require_profile(self, crop_id: str) -> CropRootingProfile:
        """Return CropRootingProfile for crop_id or raise UnsupportedCropRootingError."""
        profile = self.get_profile(crop_id)
        if profile is None:
            raise UnsupportedCropRootingError(crop_id, self.get_unsupported_reason(crop_id))
        return profile

    def get_unsupported_reason(self, crop_id: str) -> str:
        """Return explicit rationale for an unsupported crop."""
        key = self._normalize_crop_id(crop_id) if crop_id else ""
        if key in self._unsupported_crops:
            return self._unsupported_crops[key]
        supported = ", ".join(sorted(self._profiles.keys()))
        return (
            f"Crop '{crop_id}' has no verified rooting depth profile in '{self.dataset_version}'. "
            f"Supported crops: {supported}."
        )

    def list_crop_ids(self) -> List[str]:
        """Return sorted supported crop identifiers."""
        return sorted(self._profiles.keys())

    def list_profiles(self) -> List[CropRootingProfile]:
        """Return all validated profiles sorted by crop_id."""
        return [self._profiles[k] for k in sorted(self._profiles.keys())]


@lru_cache(maxsize=1)
def get_default_rooting_registry() -> CropRootingRegistry:
    """Return cached default FAO-56 Table 22 crop rooting registry."""
    return CropRootingRegistry.from_json_file(DEFAULT_ROOTING_REGISTRY_PATH)


def get_crop_rooting_profile(crop_id: str) -> Optional[CropRootingProfile]:
    """Lookup crop rooting profile from default registry."""
    return get_default_rooting_registry().get_profile(crop_id)


def list_supported_rooting_crop_ids() -> List[str]:
    """List supported crop IDs in default rooting registry."""
    return get_default_rooting_registry().list_crop_ids()


def list_crop_rooting_profiles() -> List[CropRootingProfile]:
    """List all validated profiles in default rooting registry."""
    return get_default_rooting_registry().list_profiles()


def get_unsupported_rooting_reason(crop_id: str) -> str:
    """Explain why a crop is unsupported in the rooting registry."""
    return get_default_rooting_registry().get_unsupported_reason(crop_id)
