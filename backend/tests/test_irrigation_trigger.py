from datetime import date

import pytest

from app.schemas.irrigation import IrrigationTriggerStatus
from app.services.irrigation.trigger import evaluate_irrigation_trigger


def test_trigger_below_equal_and_above_raw_across_crops():
    # Rice: low p=0.20 -> lower RAW threshold (e.g., TAW=80, RAW=16)
    below = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 1),
        crop_id="rice",
        depletion_mm=12.0,
        raw_mm=16.0,
        taw_mm=80.0,
    )
    assert below.status == IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER
    assert below.threshold_margin_mm == pytest.approx(-4.0)

    # Maize: p=0.55 -> TAW=100, RAW=55
    equal = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 2),
        crop_id="maize",
        depletion_mm=55.0,
        raw_mm=55.0,
        taw_mm=100.0,
    )
    assert equal.status == IrrigationTriggerStatus.NO_IRRIGATION_TRIGGER
    assert equal.threshold_margin_mm == pytest.approx(0.0)

    above = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 3),
        crop_id="cotton",
        depletion_mm=68.0,
        raw_mm=65.0,
        taw_mm=100.0,
    )
    assert above.status == IrrigationTriggerStatus.IRRIGATION_TRIGGERED
    assert above.threshold_margin_mm == pytest.approx(3.0)
    assert "verify field moisture" in above.reason.lower()


def test_trigger_safety_margin_behavior():
    res = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        depletion_mm=51.0,
        raw_mm=55.0,
        taw_mm=100.0,
        safety_margin_mm=5.0,
    )
    assert res.effective_threshold_mm == pytest.approx(50.0)
    assert res.status == IrrigationTriggerStatus.IRRIGATION_TRIGGERED
    assert "CONSERVATIVE_SAFETY_MARGIN_APPLIED" in res.quality_flags


def test_trigger_missing_and_invalid_inputs():
    missing_raw = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        depletion_mm=30.0,
        raw_mm=None,
        taw_mm=100.0,
    )
    assert missing_raw.status == IrrigationTriggerStatus.UNAVAILABLE

    missing_dr = evaluate_irrigation_trigger(
        target_date=date(2026, 6, 1),
        crop_id="maize",
        depletion_mm=None,
        raw_mm=55.0,
        taw_mm=100.0,
    )
    assert missing_dr.status == IrrigationTriggerStatus.UNAVAILABLE

    with pytest.raises(ValueError, match="0 <= Dr <= TAW"):
        evaluate_irrigation_trigger(
            target_date=date(2026, 6, 1),
            crop_id="maize",
            depletion_mm=110.0,
            raw_mm=55.0,
            taw_mm=100.0,
        )

    with pytest.raises(ValueError, match="safety_margin_mm"):
        evaluate_irrigation_trigger(
            target_date=date(2026, 6, 1),
            crop_id="maize",
            depletion_mm=30.0,
            raw_mm=55.0,
            taw_mm=100.0,
            safety_margin_mm=-1.0,
        )

    with pytest.raises(ValueError, match="finite"):
        evaluate_irrigation_trigger(
            target_date=date(2026, 6, 1),
            crop_id="maize",
            depletion_mm=float("nan"),
            raw_mm=55.0,
            taw_mm=100.0,
        )
