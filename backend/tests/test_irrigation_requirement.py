from datetime import date

import pytest

from app.schemas.irrigation import (
    IrrigationCalculationStatus,
    IrrigationEfficiencySource,
    IrrigationMethod,
)
from app.services.irrigation.requirement import (
    calculate_gross_irrigation_depth,
    calculate_irrigation_requirement,
    calculate_net_irrigation_requirement,
    resolve_application_efficiency,
)


def test_net_and_gross_requirement_across_efficiencies():
    # Prompt example: Net = 50 - 20 = 30 mm; efficiency = 0.75 -> Gross = 40 mm, loss = 10 mm
    res = calculate_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=50.0,
        taw_mm=100.0,
        raw_mm=55.0,
        target_depletion_mm=20.0,
        irrigation_method=IrrigationMethod.SPRINKLER,
        application_efficiency=0.75,
    )
    assert res.status == IrrigationCalculationStatus.VALID
    assert res.gross_status == IrrigationCalculationStatus.VALID
    assert res.net_irrigation_mm == pytest.approx(30.0)
    assert res.gross_irrigation_mm == pytest.approx(40.0)
    assert res.application_loss_mm == pytest.approx(10.0)
    assert res.efficiency is not None
    assert res.efficiency.source_type == IrrigationEfficiencySource.USER_PROVIDED

    # Efficiency = 1.0 -> gross == net, loss == 0.0
    ideal_gross, ideal_loss = calculate_gross_irrigation_depth(
        net_irrigation_mm=30.0,
        application_efficiency=1.0,
    )
    assert ideal_gross == pytest.approx(30.0)
    assert ideal_loss == pytest.approx(0.0)

    # Drip e_a = 0.90 -> 30 / 0.90 = 33.3333 mm
    drip_gross, drip_loss = calculate_gross_irrigation_depth(
        net_irrigation_mm=30.0,
        application_efficiency=0.90,
    )
    assert drip_gross == pytest.approx(30.0 / 0.90)
    assert drip_loss == pytest.approx(30.0 / 0.90 - 30.0)


def test_net_requirement_zero_partial_and_target_equal_current():
    # Default target is RAW (not field capacity!)
    no_need = calculate_net_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=40.0,
        taw_mm=100.0,
        raw_mm=55.0,
    )
    assert no_need.status == IrrigationCalculationStatus.VALID
    assert no_need.net_irrigation_mm == pytest.approx(0.0)
    assert no_need.target_depletion_mm == pytest.approx(55.0)
    assert "Readily Available Water" in (no_need.target_source or "")

    # Target == current depletion -> 0.0 mm
    equal_target = calculate_net_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=60.0,
        taw_mm=100.0,
        raw_mm=55.0,
        target_depletion_mm=60.0,
    )
    assert equal_target.net_irrigation_mm == pytest.approx(0.0)


def test_missing_efficiency_leaves_gross_unavailable_without_inventing_default():
    # Even when irrigation_method=SURFACE is provided, if application_efficiency is None and
    # use_documented_method_efficiency=False, gross MUST remain UNAVAILABLE.
    res = calculate_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=65.0,
        taw_mm=100.0,
        raw_mm=55.0,
        irrigation_method=IrrigationMethod.SURFACE,
        application_efficiency=None,
    )
    assert res.status == IrrigationCalculationStatus.VALID
    assert res.net_irrigation_mm == pytest.approx(10.0)
    assert res.gross_status == IrrigationCalculationStatus.UNAVAILABLE
    assert res.gross_irrigation_mm is None
    assert "without inventing default" in (res.gross_unavailable_reason or "").lower()


def test_missing_state_and_invalid_boundaries():
    missing_taw = calculate_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=20.0,
        taw_mm=None,
        raw_mm=55.0,
        application_efficiency=0.75,
    )
    assert missing_taw.status == IrrigationCalculationStatus.UNAVAILABLE
    assert missing_taw.net_irrigation_mm is None
    assert missing_taw.gross_status == IrrigationCalculationStatus.UNAVAILABLE

    missing_dr = calculate_irrigation_requirement(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        current_depletion_mm=None,
        taw_mm=100.0,
        raw_mm=55.0,
        application_efficiency=0.75,
    )
    assert missing_dr.status == IrrigationCalculationStatus.UNAVAILABLE

    with pytest.raises(ValueError, match="target_depletion_mm"):
        calculate_net_irrigation_requirement(
            target_date=date(2026, 6, 1),
            crop_id="maize",
            current_depletion_mm=50.0,
            taw_mm=100.0,
            raw_mm=55.0,
            target_depletion_mm=120.0,
        )

    for bad_eff in (0.0, -0.2, 1.05, float("nan")):
        with pytest.raises(ValueError, match="application_efficiency"):
            resolve_application_efficiency(application_efficiency=bad_eff)
