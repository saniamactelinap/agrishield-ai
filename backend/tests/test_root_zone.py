from datetime import date, datetime, timezone

import pytest

from app.data.crop_coefficients import get_crop_profile
from app.data.crop_rooting import (
    UnsupportedCropRootingError,
    get_crop_rooting_profile,
    get_default_rooting_registry,
    get_unsupported_rooting_reason,
    list_supported_rooting_crop_ids,
)
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.soil import (
    ModelledSoilProfile,
    SoilDepthInterval,
    SoilDepthProfileSummary,
    SoilPropertyDepthObservation,
    SoilPropertyLayer,
    SoilStatisticSet,
)
from app.schemas.soil_water import (
    InitialConditionSourceType,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.services.soil_water.root_zone import (
    adjust_depletion_fraction_p,
    build_root_zone_state,
    calculate_effective_rooting_depth,
    calculate_raw_mm,
    calculate_remaining_available_water_mm,
    calculate_taw_mm,
    classify_stress_threshold,
    integrate_root_zone_hydraulics,
)


def _modelled_soil_meta() -> DataSourceMetadata:
    return DataSourceMetadata(
        source_name="ISRIC SoilGrids 2.0",
        source_type=DataSourceType.MODELLED,
        retrieved_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        source_record_id="SG-TEST",
        spatial_resolution_m=250.0,
    )


def _make_soil_profile(
    depths_spec: list[tuple[str, float, float, float, float, float, float, float]],
    *,
    masked_pixel: bool = False,
) -> ModelledSoilProfile:
    # depths_spec: (label, top_cm, bot_cm, sand, clay, silt, soc_g_kg, bdod)
    meta = _modelled_soil_meta()
    summaries = []
    obs = []
    for label, top_cm, bot_cm, sand, clay, silt, soc, bdod in depths_spec:
        interval = SoilDepthInterval(label=label, top_depth_cm=top_cm, bottom_depth_cm=bot_cm)
        summaries.append(
            SoilDepthProfileSummary(
                depth=interval,
                sand_pct=sand,
                clay_pct=clay,
                silt_pct=silt,
                organic_carbon_g_kg=soc,
                bulk_density_kg_dm3=bdod,
            )
        )
        obs.append(
            SoilPropertyDepthObservation(
                depth=interval,
                values=SoilStatisticSet(mean=clay),
                raw_values=SoilStatisticSet(mean=clay * 10.0),
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
            )
        )

    return ModelledSoilProfile(
        profile_id="sg-test-profile",
        location=LocationReference(
            state_id="ST-TN",
            district_id="DT-TNJ",
            coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
        ),
        masked_pixel=masked_pixel,
        layers=[
            SoilPropertyLayer(
                property_code="clay",
                property_name="Clay Content",
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
                depths=obs,
            )
        ],
        depth_summaries=summaries,
        source=meta,
    )


def test_rooting_registry_fao56_table22_and_unsupported():
    assert list_supported_rooting_crop_ids() == ["cotton", "groundnut", "maize", "rice", "wheat"]
    maize_r = get_crop_rooting_profile("maize")
    cotton_r = get_crop_rooting_profile("cotton")
    assert maize_r is not None and cotton_r is not None
    assert maize_r.max_rooting_depth_m == pytest.approx(1.0)
    assert maize_r.base_depletion_fraction_p == pytest.approx(0.55)
    assert cotton_r.base_depletion_fraction_p == pytest.approx(0.65)

    assert get_crop_rooting_profile("sugarcane") is None
    assert "ratoon" in get_unsupported_rooting_reason("sugarcane").lower()
    with pytest.raises(UnsupportedCropRootingError):
        get_default_rooting_registry().require_profile("sugarcane")


def test_taw_raw_eq83_remaining_water_and_threshold_classification():
    taw = calculate_taw_mm(
        field_capacity_m3_m3=0.32,
        wilting_point_m3_m3=0.14,
        rooting_depth_m=1.0,
    )
    assert taw == pytest.approx(180.0)

    # At ETc = 5 mm/day, Eq. 83 yields p_table; at ETc = 10 mm/day -> p - 0.20; bounded [0.1, 0.8]
    assert adjust_depletion_fraction_p(base_p=0.55, etc_mm=5.0) == pytest.approx(0.55)
    assert adjust_depletion_fraction_p(base_p=0.55, etc_mm=10.0) == pytest.approx(0.35)
    assert adjust_depletion_fraction_p(base_p=0.20, etc_mm=12.0) == pytest.approx(0.10)
    assert adjust_depletion_fraction_p(base_p=0.65, etc_mm=0.0) == pytest.approx(0.80)

    raw = calculate_raw_mm(taw_mm=taw, depletion_fraction_p=0.55)
    assert raw == pytest.approx(99.0)

    assert calculate_remaining_available_water_mm(taw_mm=taw, depletion_mm=50.0) == pytest.approx(130.0)
    assert calculate_remaining_available_water_mm(taw_mm=taw, depletion_mm=0.0) == pytest.approx(180.0)
    assert calculate_remaining_available_water_mm(taw_mm=taw, depletion_mm=180.0) == pytest.approx(0.0)

    # Never silently clip invalid depletion
    with pytest.raises(ValueError, match="0 <= Dr <= TAW"):
        calculate_remaining_available_water_mm(taw_mm=taw, depletion_mm=-1.0)
    with pytest.raises(ValueError, match="0 <= Dr <= TAW"):
        calculate_remaining_available_water_mm(taw_mm=taw, depletion_mm=185.0)

    assert classify_stress_threshold(depletion_mm=99.0, raw_mm=99.0, taw_mm=180.0) == (
        SoilWaterStressStatus.NO_STRESS_THRESHOLD_CROSSED
    )
    assert classify_stress_threshold(depletion_mm=100.0, raw_mm=99.0, taw_mm=180.0) == (
        SoilWaterStressStatus.THRESHOLD_CROSSED
    )
    assert classify_stress_threshold(depletion_mm=None, raw_mm=99.0, taw_mm=180.0) == (
        SoilWaterStressStatus.UNAVAILABLE
    )


def test_effective_rooting_depth_progression_and_missing_calendar():
    maize_c = get_crop_profile("maize")
    maize_r = get_crop_rooting_profile("maize")
    assert maize_c is not None and maize_r is not None
    planting = date(2024, 6, 1)

    zr_missing, _ = calculate_effective_rooting_depth(
        rooting_profile=maize_r,
        crop_profile=maize_c,
        target_date=date(2024, 6, 10),
        planting_date=None,
    )
    assert zr_missing is None

    zr_day1, _ = calculate_effective_rooting_depth(
        rooting_profile=maize_r,
        crop_profile=maize_c,
        target_date=planting,
        planting_date=planting,
    )
    assert zr_day1 == pytest.approx(0.15)

    zr_full, _ = calculate_effective_rooting_depth(
        rooting_profile=maize_r,
        crop_profile=maize_c,
        target_date=date(2024, 8, 1),
        planting_date=planting,
    )
    assert zr_full == pytest.approx(1.0)

    zr_override, mode = calculate_effective_rooting_depth(
        rooting_profile=maize_r,
        crop_profile=maize_c,
        target_date=date(2024, 6, 1),
        planting_date=None,
        override_rooting_depth_m=0.80,
    )
    assert zr_override == pytest.approx(0.80)
    assert mode == "USER_ROOTING_DEPTH_OVERRIDE"


def test_integrate_root_zone_hydraulics_coverage_checks():
    full_profile = _make_soil_profile(
        [
            ("0-5cm", 0.0, 5.0, 20.0, 15.0, 65.0, 11.6, 1.35),
            ("5-15cm", 5.0, 15.0, 20.0, 15.0, 65.0, 11.6, 1.38),
            ("15-30cm", 15.0, 30.0, 25.0, 20.0, 55.0, 8.0, 1.42),
            ("30-60cm", 30.0, 60.0, 30.0, 25.0, 45.0, 5.0, 1.48),
        ]
    )
    integrated, horizons = integrate_root_zone_hydraulics(full_profile, 0.5)
    assert integrated.status == SoilWaterCalculationStatus.VALID
    assert len(horizons) == 4
    assert integrated.bottom_depth_cm == pytest.approx(50.0)
    assert integrated.available_water_capacity_m3_m3 is not None
    assert integrated.available_water_capacity_m3_m3 > 0.0

    # Asking for 1.0 m when profile only goes to 0.6 m must report UNAVAILABLE
    insufficient, _ = integrate_root_zone_hydraulics(full_profile, 1.0)
    assert insufficient.status == SoilWaterCalculationStatus.UNAVAILABLE
    assert "INADEQUATE_SOIL_DEPTH_COVERAGE" in insufficient.quality_flags

    # Masked SoilGrids pixel returns UNAVAILABLE
    masked = _make_soil_profile(
        [("0-5cm", 0.0, 5.0, 20.0, 15.0, 65.0, 11.6, 1.35)],
        masked_pixel=True,
    )
    masked_res, _ = integrate_root_zone_hydraulics(masked, 0.5)
    assert masked_res.status == SoilWaterCalculationStatus.UNAVAILABLE
    assert "MASKED_SOIL_PIXEL" in masked_res.quality_flags

    # build_root_zone_state handles unavailable hydraulics cleanly
    maize_r = get_crop_rooting_profile("maize")
    state = build_root_zone_state(
        target_date=date(2024, 6, 10),
        crop_id="maize",
        rooting_depth_m=0.5,
        hydraulics=insufficient,
        rooting_profile=maize_r,
        etc_mm=4.5,
        depletion_mm=20.0,
        initial_condition_source=InitialConditionSourceType.USER_INITIAL_DEPLETION,
    )
    assert state.status == SoilWaterCalculationStatus.UNAVAILABLE
    assert state.stress_threshold_status == SoilWaterStressStatus.UNAVAILABLE
