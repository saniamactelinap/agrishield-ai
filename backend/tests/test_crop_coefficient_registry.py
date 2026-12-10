import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.data.crop_coefficients import (
    CropCoefficientRegistry,
    UnsupportedCropError,
    get_crop_profile,
    get_default_registry,
    get_unsupported_crop_reason,
    list_crop_profiles,
    list_supported_crop_ids,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.crop_coefficient import CropCoefficientProfile


def _sample_metadata() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="FAO Irrigation and Drainage Paper No. 56",
        source_type=DataSourceType.DERIVED,
        retrieved_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
        source_record_id="FAO-TEST-1",
    )


def test_default_registry_loads_expected_crops_and_provenance():
    registry = get_default_registry()
    crop_ids = list_supported_crop_ids()
    assert crop_ids == ["cotton", "groundnut", "maize", "rice", "wheat"]
    assert registry.dataset_version == "fao56-v1.0.0"

    profiles = list_crop_profiles()
    assert len(profiles) == 5
    for profile in profiles:
        assert profile.source.source_type == DataSourceType.DERIVED
        assert profile.reference_source.startswith("FAO Irrigation and Drainage Paper No. 56")
        assert profile.source_publication_id
        assert "Tamil Nadu" in profile.geographic_applicability or "Generalized FAO-56" in profile.geographic_applicability


@pytest.mark.parametrize(
    ("crop_id", "kc_ini", "kc_mid", "kc_end", "total_days"),
    [
        ("rice", 1.05, 1.20, 0.90, 150),
        ("maize", 0.30, 1.20, 0.35, 125),
        ("wheat", 0.30, 1.15, 0.25, 120),
        ("groundnut", 0.40, 1.15, 0.60, 130),
        ("cotton", 0.35, 1.15, 0.70, 180),
    ],
)
def test_fao56_table_values_match_published_baselines(crop_id, kc_ini, kc_mid, kc_end, total_days):
    profile = get_crop_profile(crop_id.upper())
    assert profile is not None
    assert profile.crop_id == crop_id
    assert profile.kc_ini == pytest.approx(kc_ini)
    assert profile.kc_mid == pytest.approx(kc_mid)
    assert profile.kc_end == pytest.approx(kc_end)
    assert profile.total_cycle_days == total_days


def test_unsupported_crop_handled_explicitly():
    assert get_crop_profile("sugarcane") is None
    assert get_crop_profile("unknown_crop") is None

    sugarcane_reason = get_unsupported_crop_reason("sugarcane")
    assert "ratoon" in sugarcane_reason.lower()
    assert "270" in sugarcane_reason

    registry = get_default_registry()
    with pytest.raises(UnsupportedCropError, match="ratoon"):
        registry.require_profile("sugarcane")


def test_registry_rejects_duplicate_crop_ids(tmp_path: Path):
    base_profile = get_crop_profile("maize")
    assert base_profile is not None
    payload = {
        "dataset_version": "test-v1",
        "reference_source": "FAO-56",
        "profiles": [
            base_profile.model_dump(mode="json"),
            {**base_profile.model_dump(mode="json"), "crop_id": "MAIZE"},
        ],
    }
    bad_file = tmp_path / "dup.json"
    bad_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="Duplicate crop_id"):
        CropCoefficientRegistry.from_json_file(bad_file)


@pytest.mark.parametrize(
    "overrides",
    [
        {"kc_ini": 0.0},
        {"kc_mid": 2.5},
        {"kc_end": float("nan")},
        {"initial_stage_days": 0},
        {"kc_ini": 0.8, "kc_mid": 0.5, "crop_id": "maize"},
    ],
)
def test_crop_profile_validation_rejects_invalid_values(overrides):
    valid_kwargs = dict(
        crop_id="testcrop",
        crop_name="Test Crop",
        kc_ini=0.35,
        kc_mid=1.15,
        kc_end=0.5,
        initial_stage_days=20,
        development_stage_days=30,
        mid_season_stage_days=40,
        late_season_stage_days=25,
        dataset_version="test-v1",
        reference_source="FAO-56",
        source_publication_id="FAO-TEST",
        climatic_applicability="Sub-humid",
        geographic_applicability="Generic",
        source=_sample_metadata(),
    )
    valid_kwargs.update(overrides)

    with pytest.raises(ValidationError):
        CropCoefficientProfile(**valid_kwargs)
