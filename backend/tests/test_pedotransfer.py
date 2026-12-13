import pytest

from app.services.soil_water.pedotransfer import (
    PedotransferStatus,
    SAXTON_RAWLS_2006_VERSION,
    convert_soc_g_kg_to_om_pct,
    estimate_saxton_rawls_2006,
)


def test_saxton_rawls_published_silt_loam_example():
    # Saxton & Rawls (2006) silt loam reference: S=20%, C=15%, OM=2.0%
    res = estimate_saxton_rawls_2006(
        sand_pct=20.0,
        clay_pct=15.0,
        silt_pct=65.0,
        organic_matter_pct=2.0,
    )
    assert res.status == PedotransferStatus.VALID
    assert res.method_version == SAXTON_RAWLS_2006_VERSION
    assert res.wilting_point_m3_m3 == pytest.approx(0.1070, abs=5e-4)
    assert res.field_capacity_m3_m3 == pytest.approx(0.2994, abs=5e-4)
    assert res.available_water_capacity_m3_m3 == pytest.approx(0.1924, abs=5e-4)
    assert res.saturation_m3_m3 is not None
    assert res.saturation_m3_m3 > res.field_capacity_m3_m3 > res.wilting_point_m3_m3
    assert res.uncertainty_fc_se_m3_m3 == pytest.approx(0.05)
    assert res.uncertainty_wp_se_m3_m3 == pytest.approx(0.02)
    assert "NORMAL_PACKING_DENSITY_ESTIMATED_NO_BDOD_INPUT" in res.quality_flags


def test_soc_g_kg_conversion_and_bulk_density_adjustment():
    # SOC = 11.601 g/kg -> 1.1601% * 1.724 ≈ 2.00% OM
    om = convert_soc_g_kg_to_om_pct(11.600928)
    assert om == pytest.approx(2.0, abs=1e-4)

    res_normal = estimate_saxton_rawls_2006(
        sand_pct=40.0,
        clay_pct=25.0,
        silt_pct=35.0,
        organic_carbon_g_kg=10.0,
    )
    res_dense = estimate_saxton_rawls_2006(
        sand_pct=40.0,
        clay_pct=25.0,
        silt_pct=35.0,
        organic_carbon_g_kg=10.0,
        bulk_density_kg_dm3=1.65,
    )
    assert res_normal.status == PedotransferStatus.VALID
    assert res_dense.status == PedotransferStatus.VALID
    assert res_dense.density_adjusted is True
    assert "SOC_CONVERTED_TO_OM_VAN_BEMMELEN_1_724" in res_dense.quality_flags
    assert "BULK_DENSITY_ADJUSTED_THETA_33_DF" in res_dense.quality_flags
    assert res_dense.used_bulk_density_kg_dm3 == pytest.approx(1.65)
    assert res_dense.field_capacity_m3_m3 != res_normal.field_capacity_m3_m3


@pytest.mark.parametrize(
    ("kwargs", "expected_flag"),
    [
        ({"sand_pct": None, "clay_pct": 20.0, "organic_carbon_g_kg": 10.0}, "MISSING_REQUIRED_TEXTURE"),
        ({"sand_pct": 40.0, "clay_pct": None, "organic_carbon_g_kg": 10.0}, "MISSING_REQUIRED_TEXTURE"),
        ({"sand_pct": 40.0, "clay_pct": 20.0}, "MISSING_ORGANIC_CARBON"),
        ({"sand_pct": float("nan"), "clay_pct": 20.0, "organic_carbon_g_kg": 10.0}, "NON_FINITE_INPUT"),
        ({"sand_pct": -5.0, "clay_pct": 20.0, "organic_carbon_g_kg": 10.0}, "INVALID_TEXTURE_FRACTIONS"),
        ({"sand_pct": 50.0, "clay_pct": 30.0, "silt_pct": 5.0, "organic_carbon_g_kg": 10.0}, "TEXTURE_SUM_MISMATCH"),
        ({"sand_pct": 97.0, "clay_pct": 2.0, "organic_carbon_g_kg": 5.0}, "OUTSIDE_SAND_DOMAIN"),
        ({"sand_pct": 20.0, "clay_pct": 65.0, "organic_carbon_g_kg": 10.0}, "OUTSIDE_CLAY_DOMAIN"),
        ({"sand_pct": 40.0, "clay_pct": 20.0, "organic_matter_pct": 9.5}, "OUTSIDE_OM_DOMAIN"),
        ({"sand_pct": 40.0, "clay_pct": 20.0, "organic_carbon_g_kg": 60.0}, "OUTSIDE_OM_DOMAIN"),
        ({"sand_pct": 40.0, "clay_pct": 20.0, "organic_matter_pct": -1.0}, "INVALID_ORGANIC_MATTER"),
        (
            {"sand_pct": 40.0, "clay_pct": 20.0, "organic_carbon_g_kg": 10.0, "bulk_density_kg_dm3": 0.4},
            "OUTSIDE_BULK_DENSITY_DOMAIN",
        ),
    ],
)
def test_pedotransfer_rejects_missing_and_out_of_domain_inputs(kwargs, expected_flag):
    res = estimate_saxton_rawls_2006(**kwargs)
    assert res.status == PedotransferStatus.UNAVAILABLE
    assert res.field_capacity_m3_m3 is None
    assert res.wilting_point_m3_m3 is None
    assert res.available_water_capacity_m3_m3 is None
    assert expected_flag in res.quality_flags
