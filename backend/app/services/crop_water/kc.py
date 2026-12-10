"""FAO-56 Chapter 6 daily single crop coefficient (Kc) calculation engine."""

from dataclasses import dataclass
from datetime import date as dt_date
from datetime import timedelta
from typing import Dict, List, Optional

from app.schemas.crop_coefficient import (
    CalendarDateSource,
    CropCoefficientProfile,
    CropGrowthCalendar,
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    Fao56GrowthStage,
    KcDeterminationMethod,
)


@dataclass(frozen=True)
class StageWindow:
    """Inclusive date interval for one FAO-56 crop growth stage."""

    stage: Fao56GrowthStage
    start_date: dt_date
    end_date: dt_date
    duration_days: int
    start_day_of_season: int
    end_day_of_season: int


def compute_stage_windows(
    profile: CropCoefficientProfile,
    planting_date: dt_date,
) -> Dict[Fao56GrowthStage, StageWindow]:
    """Compute contiguous, non-overlapping FAO-56 stage windows from planting_date.

    Day 1 of the growing season is ``planting_date``; leap years are handled naturally
    via calendar ``datetime.date`` timedelta arithmetic.
    """
    durations = [
        (Fao56GrowthStage.INITIAL, profile.initial_stage_days),
        (Fao56GrowthStage.DEVELOPMENT, profile.development_stage_days),
        (Fao56GrowthStage.MID_SEASON, profile.mid_season_stage_days),
        (Fao56GrowthStage.LATE_SEASON, profile.late_season_stage_days),
    ]

    windows: Dict[Fao56GrowthStage, StageWindow] = {}
    current_day = 1
    for stage, length in durations:
        if length <= 0:
            raise ValueError(f"Stage {stage.value} duration must be positive, got {length}")
        start_day = current_day
        end_day = current_day + length - 1
        start_dt = planting_date + timedelta(days=start_day - 1)
        end_dt = planting_date + timedelta(days=end_day - 1)
        windows[stage] = StageWindow(
            stage=stage,
            start_date=start_dt,
            end_date=end_dt,
            duration_days=length,
            start_day_of_season=start_day,
            end_day_of_season=end_day,
        )
        current_day = end_day + 1

    validate_stage_windows(list(windows.values()))
    return windows


def validate_stage_windows(windows: List[StageWindow]) -> None:
    """Validate that growth stage windows are ordered, contiguous, and non-overlapping."""
    if not windows:
        raise ValueError("Crop stage windows must not be empty")

    ordered = sorted(windows, key=lambda w: w.start_date)
    for idx, window in enumerate(ordered):
        if window.end_date < window.start_date:
            raise ValueError(f"Stage {window.stage.value} has end_date before start_date")
        if idx > 0:
            prev = ordered[idx - 1]
            if window.start_date <= prev.end_date:
                raise ValueError(
                    f"Overlapping growth stages detected: {prev.stage.value} ends {prev.end_date}, "
                    f"{window.stage.value} starts {window.start_date}"
                )
            if window.start_date != prev.end_date + timedelta(days=1):
                raise ValueError(
                    f"Gap detected between {prev.stage.value} ({prev.end_date}) and "
                    f"{window.stage.value} ({window.start_date})"
                )


def build_crop_calendar(
    profile: CropCoefficientProfile,
    planting_date: Optional[dt_date],
    *,
    reference_date: Optional[dt_date] = None,
    expected_harvest_date: Optional[dt_date] = None,
    calendar_source: Optional[str] = None,
    date_source_type: CalendarDateSource = CalendarDateSource.USER_PROVIDED,
) -> CropGrowthCalendar:
    """Build a validated CropGrowthCalendar from a profile and optional planting_date."""
    if planting_date is None:
        return CropGrowthCalendar(
            crop_id=profile.crop_id,
            planting_date=None,
            expected_harvest_date=expected_harvest_date,
            current_stage=None,
            stage_start_date=None,
            stage_end_date=None,
            calendar_source=calendar_source or "Missing planting date; crop calendar unavailable",
            date_source_type=date_source_type,
        )

    profile_harvest_date = planting_date + timedelta(days=profile.total_cycle_days - 1)
    effective_harvest = expected_harvest_date or profile_harvest_date
    if effective_harvest < planting_date:
        raise ValueError(
            f"expected_harvest_date ({effective_harvest}) cannot be earlier than planting_date ({planting_date})"
        )

    windows = compute_stage_windows(profile, planting_date)
    eval_date = reference_date or planting_date
    active_window: Optional[StageWindow] = None
    if eval_date <= effective_harvest:
        for window in windows.values():
            if window.start_date <= eval_date <= window.end_date:
                active_window = window
                break

    return CropGrowthCalendar(
        crop_id=profile.crop_id,
        planting_date=planting_date,
        expected_harvest_date=effective_harvest,
        current_stage=active_window.stage if active_window is not None else None,
        stage_start_date=active_window.start_date if active_window is not None else None,
        stage_end_date=active_window.end_date if active_window is not None else None,
        calendar_source=calendar_source
        or f"FAO-56 stage durations ({profile.dataset_version}) anchored at planting date",
        date_source_type=date_source_type,
    )


def calculate_daily_kc(
    profile: CropCoefficientProfile,
    target_date: dt_date,
    planting_date: Optional[dt_date],
    *,
    expected_harvest_date: Optional[dt_date] = None,
) -> DailyCropCoefficient:
    """Evaluate single daily crop coefficient (Kc) using FAO-56 Chapter 6 Equation 66.

    - Initial stage (1 <= i <= L_ini): constant ``kc_ini``
    - Development stage (L_ini < i <= L_ini + L_dev): linear interpolation via Equation 66
      ``Kc_i = kc_ini + ((i - L_ini) / L_dev) * (kc_mid - kc_ini)``
    - Mid-season stage (sum_prev < i <= sum_prev + L_mid): constant ``kc_mid``
    - Late-season stage (sum_prev < i <= total_cycle_days): linear interpolation via Equation 66
      ``Kc_i = kc_mid + ((i - sum_prev) / L_late) * (kc_end - kc_mid)``

    If ``planting_date`` is missing, or if ``target_date`` falls before planting or
    after harvest/cycle completion, returns an explicit UNAVAILABLE record rather than
    fabricating a planting date or extrapolating past harvest.
    """
    citation = f"{profile.reference_source} [{profile.source_publication_id}]"

    if planting_date is None:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=None,
            day_of_season=None,
            kc_value=None,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.UNAVAILABLE,
            is_interpolated=False,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason="Planting date is required to determine growth stage and crop coefficient (Kc).",
        )

    if expected_harvest_date is not None and expected_harvest_date < planting_date:
        raise ValueError(
            f"expected_harvest_date ({expected_harvest_date}) cannot be earlier than planting_date ({planting_date})"
        )

    day_of_season = (target_date - planting_date).days + 1
    if day_of_season < 1:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=None,
            day_of_season=None,
            kc_value=None,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.UNAVAILABLE,
            is_interpolated=False,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason=(
                f"Target date ({target_date.isoformat()}) precedes planting_date "
                f"({planting_date.isoformat()})."
            ),
        )

    if expected_harvest_date is not None and target_date > expected_harvest_date:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=None,
            day_of_season=None,
            kc_value=None,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.UNAVAILABLE,
            is_interpolated=False,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason=(
                f"Target date ({target_date.isoformat()}) exceeds expected_harvest_date "
                f"({expected_harvest_date.isoformat()}); no post-harvest extrapolation performed."
            ),
        )

    l_ini = profile.initial_stage_days
    l_dev = profile.development_stage_days
    l_mid = profile.mid_season_stage_days
    l_late = profile.late_season_stage_days
    total_days = profile.total_cycle_days

    if day_of_season > total_days:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=None,
            day_of_season=None,
            kc_value=None,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.UNAVAILABLE,
            is_interpolated=False,
            status=CropWaterCalculationStatus.UNAVAILABLE,
            status_reason=(
                f"Day {day_of_season} after planting exceeds the {total_days}-day "
                f"FAO-56 crop cycle for '{profile.crop_id}'; post-harvest Kc is unavailable."
            ),
        )

    if day_of_season <= l_ini:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=Fao56GrowthStage.INITIAL,
            day_of_season=day_of_season,
            kc_value=profile.kc_ini,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
            is_interpolated=False,
            status=CropWaterCalculationStatus.VALID,
            status_reason=None,
        )

    dev_end = l_ini + l_dev
    if day_of_season <= dev_end:
        fraction = (day_of_season - l_ini) / l_dev
        kc_val = profile.kc_ini + fraction * (profile.kc_mid - profile.kc_ini)
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=Fao56GrowthStage.DEVELOPMENT,
            day_of_season=day_of_season,
            kc_value=kc_val,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.FAO56_LINEAR_INTERPOLATION,
            is_interpolated=True,
            status=CropWaterCalculationStatus.VALID,
            status_reason=None,
        )

    mid_end = dev_end + l_mid
    if day_of_season <= mid_end:
        return DailyCropCoefficient(
            date=target_date,
            crop_id=profile.crop_id,
            growth_stage=Fao56GrowthStage.MID_SEASON,
            day_of_season=day_of_season,
            kc_value=profile.kc_mid,
            coefficient_source=citation,
            determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
            is_interpolated=False,
            status=CropWaterCalculationStatus.VALID,
            status_reason=None,
        )

    fraction = (day_of_season - mid_end) / l_late
    kc_val = profile.kc_mid + fraction * (profile.kc_end - profile.kc_mid)
    return DailyCropCoefficient(
        date=target_date,
        crop_id=profile.crop_id,
        growth_stage=Fao56GrowthStage.LATE_SEASON,
        day_of_season=day_of_season,
        kc_value=kc_val,
        coefficient_source=citation,
        determination_method=KcDeterminationMethod.FAO56_LINEAR_INTERPOLATION,
        is_interpolated=True,
        status=CropWaterCalculationStatus.VALID,
        status_reason=None,
    )
