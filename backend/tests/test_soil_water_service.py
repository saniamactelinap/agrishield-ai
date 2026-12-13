import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from app.data.crop_coefficients import UnsupportedCropError, get_crop_profile
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.crop_coefficient import (
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    DailyCropEvapotranspiration,
    Fao56GrowthStage,
    KcDeterminationMethod,
    PeriodCropWaterSummary,
)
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
    InitialScenarioPreset,
    SoilWaterCalculationStatus,
)
from app.schemas.water_balance import WaterBalanceDataSource
from app.services.soil_water_service import SoilWaterService


def _location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        district_id="DT-TNJ",
        coordinates=GeoCoordinate(latitude=10.7867, longitude=79.1378),
    )


def _soil_profile(
    depths: list[tuple[str, float, float]],
    *,
    masked: bool = False,
) -> ModelledSoilProfile:
    meta = DataSourceMetadata(
        source_name="ISRIC SoilGrids 2.0",
        source_type=DataSourceType.MODELLED,
        retrieved_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        source_record_id="SG-MOCK",
        spatial_resolution_m=250.0,
    )
    summaries = []
    obs = []
    for label, top_cm, bot_cm in depths:
        interval = SoilDepthInterval(label=label, top_depth_cm=top_cm, bottom_depth_cm=bot_cm)
        summaries.append(
            SoilDepthProfileSummary(
                depth=interval,
                sand_pct=20.0,
                clay_pct=15.0,
                silt_pct=65.0,
                organic_carbon_g_kg=11.6,
                bulk_density_kg_dm3=1.35,
            )
        )
        obs.append(
            SoilPropertyDepthObservation(
                depth=interval,
                values=SoilStatisticSet(mean=15.0),
                raw_values=SoilStatisticSet(mean=150.0),
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
            )
        )
    return ModelledSoilProfile(
        profile_id="sg-mock",
        location=_location(),
        masked_pixel=masked,
        layers=[
            SoilPropertyLayer(
                property_code="clay",
                property_name="Clay",
                mapped_unit="g/kg",
                unit="%",
                conversion_factor=10.0,
                depths=obs,
            )
        ],
        depth_summaries=summaries,
        source=meta,
    )


def _crop_water_summary(
    start: date,
    planting: date,
    et0_rain_pairs: list[tuple[float | None, float | None]],
    *,
    crop_id: str = "rice",
    mode: WaterBalanceDataSource = WaterBalanceDataSource.HISTORICAL,
) -> PeriodCropWaterSummary:
    profile = get_crop_profile(crop_id)
    assert profile is not None
    w_meta = DataSourceMetadata(
        source_name="Open-Meteo",
        source_type=(
            DataSourceType.REANALYSIS
            if mode == WaterBalanceDataSource.HISTORICAL
            else DataSourceType.FORECAST
        ),
        retrieved_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        source_record_id="TEST-W",
    )
    daily = []
    for i, (et0, rain) in enumerate(et0_rain_pairs):
        d = start + timedelta(days=i)
        if et0 is not None:
            kc = 1.05
            daily.append(
                DailyCropEvapotranspiration(
                    date=d,
                    crop_id=crop_id,
                    growth_stage=Fao56GrowthStage.INITIAL,
                    et0_mm=et0,
                    kc_value=kc,
                    etc_mm=et0 * kc,
                    rainfall_mm=rain,
                    status=CropWaterCalculationStatus.VALID,
                    kc_details=DailyCropCoefficient(
                        date=d,
                        crop_id=crop_id,
                        growth_stage=Fao56GrowthStage.INITIAL,
                        day_of_season=(d - planting).days + 1,
                        kc_value=kc,
                        determination_method=KcDeterminationMethod.FAO56_STAGE_CONSTANT,
                        status=CropWaterCalculationStatus.VALID,
                    ),
                    weather_source=w_meta,
                    kc_source=profile.source,
                )
            )
        else:
            daily.append(
                DailyCropEvapotranspiration(
                    date=d,
                    crop_id=crop_id,
                    et0_mm=None,
                    kc_value=None,
                    etc_mm=None,
                    rainfall_mm=rain,
                    status=CropWaterCalculationStatus.UNAVAILABLE,
                    status_reason="Missing ET0 input.",
                    weather_source=w_meta,
                    kc_source=profile.source,
                )
            )

    valid = [r for r in daily if r.status == CropWaterCalculationStatus.VALID]
    return PeriodCropWaterSummary(
        location=_location(),
        crop_id=crop_id,
        crop_name=profile.crop_name,
        planting_date=planting,
        start_date=start,
        end_date=start + timedelta(days=len(daily) - 1),
        data_source_mode=mode,
        crop_profile=profile,
        daily_records=daily,
        total_et0_mm=sum(r.et0_mm for r in valid if r.et0_mm is not None) if valid else None,
        total_etc_mm=sum(r.etc_mm for r in valid if r.etc_mm is not None) if valid else None,
        valid_days=len(valid),
        unavailable_days=len(daily) - len(valid),
        completeness_pct=len(valid) / len(daily) * 100.0,
        completeness_flag="COMPLETE" if len(valid) == len(daily) else "PARTIAL",
        weather_source=w_meta,
        kc_source=profile.source,
        calculated_at=datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
    )


class _StubSoilService:
    def __init__(self, profile: ModelledSoilProfile | None) -> None:
        self._profile = profile
        self.calls = 0

    async def get_soil_profile(self, **kwargs) -> ModelledSoilProfile:
        self.calls += 1
        assert self._profile is not None
        return self._profile


class _StubCropWaterService:
    def __init__(self, summary: PeriodCropWaterSummary | None) -> None:
        self._summary = summary
        self.calls = 0

    async def get_crop_water(self, **kwargs) -> PeriodCropWaterSummary:
        self.calls += 1
        assert self._summary is not None
        return self._summary


def test_soil_water_service_valid_historical_and_forecast_provenance():
    full_soil = _soil_profile(
        [
            ("0-5cm", 0.0, 5.0),
            ("5-15cm", 5.0, 15.0),
            ("15-30cm", 15.0, 30.0),
            ("30-60cm", 30.0, 60.0),
        ]
    )
    start = date(2024, 6, 1)
    cw_hist = _crop_water_summary(
        start,
        date(2024, 5, 1),
        [(4.0, 0.0), (4.0, 0.0), (4.0, 10.0)],
        crop_id="rice",
        mode=WaterBalanceDataSource.HISTORICAL,
    )
    service = SoilWaterService(
        soil_service=_StubSoilService(full_soil),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(cw_hist),  # type: ignore[arg-type]
    )

    res = asyncio.run(
        service.get_soil_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="rice",
            start_date=start,
            end_date=start + timedelta(days=2),
            planting_date=date(2024, 5, 1),
            data_source_mode=WaterBalanceDataSource.HISTORICAL,
            initial_depletion_mm=10.0,
        )
    )
    assert res.completeness_flag == "COMPLETE"
    assert res.valid_days == 3
    assert res.soil_source is not None and res.soil_source.source_type == DataSourceType.MODELLED
    assert res.weather_source.source_type == DataSourceType.REANALYSIS
    assert res.initial_condition is not None
    assert res.initial_condition.source_type == InitialConditionSourceType.USER_INITIAL_DEPLETION
    assert res.hydraulic_properties is not None
    assert res.hydraulic_properties.uncertainty_fc_se_m3_m3 == pytest.approx(0.05)

    # Forecast mode separation
    cw_fcst = _crop_water_summary(
        start,
        date(2024, 5, 1),
        [(4.0, 0.0), (4.0, 0.0)],
        crop_id="rice",
        mode=WaterBalanceDataSource.FORECAST,
    )
    fcst_service = SoilWaterService(
        soil_service=_StubSoilService(full_soil),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(cw_fcst),  # type: ignore[arg-type]
    )
    fcst_res = asyncio.run(
        fcst_service.get_soil_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="rice",
            start_date=start,
            end_date=start + timedelta(days=1),
            planting_date=date(2024, 5, 1),
            data_source_mode=WaterBalanceDataSource.FORECAST,
            initial_scenario=InitialScenarioPreset.FIELD_CAPACITY,
        )
    )
    assert fcst_res.weather_source.source_type == DataSourceType.FORECAST
    assert fcst_res.initial_condition is not None
    assert fcst_res.initial_condition.source_type == InitialConditionSourceType.SCENARIO_ASSUMPTION


def test_soil_water_service_rejects_missing_initial_and_unsupported_crop_before_fetches():
    soil_stub = _StubSoilService(None)
    cw_stub = _StubCropWaterService(None)
    service = SoilWaterService(
        soil_service=soil_stub,  # type: ignore[arg-type]
        crop_water_service=cw_stub,  # type: ignore[arg-type]
    )

    with pytest.raises(ValueError, match="explicit initial soil-water condition"):
        asyncio.run(
            service.get_soil_water_balance(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="rice",
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 3),
                planting_date=date(2024, 5, 1),
            )
        )
    assert soil_stub.calls == 0 and cw_stub.calls == 0

    with pytest.raises(UnsupportedCropError):
        asyncio.run(
            service.get_soil_water_balance(
                latitude=10.7867,
                longitude=79.1378,
                crop_id="sugarcane",
                start_date=date(2024, 6, 1),
                end_date=date(2024, 6, 3),
                planting_date=date(2024, 5, 1),
                initial_depletion_mm=10.0,
            )
        )
    assert soil_stub.calls == 0 and cw_stub.calls == 0


def test_soil_water_service_inadequate_depth_masked_soil_and_missing_daily_flux():
    shallow_soil = _soil_profile([("0-5cm", 0.0, 5.0), ("5-15cm", 5.0, 15.0)])
    start = date(2024, 6, 1)
    cw_rice = _crop_water_summary(start, date(2024, 5, 1), [(4.0, 0.0), (4.0, 0.0)], crop_id="rice")
    service_shallow = SoilWaterService(
        soil_service=_StubSoilService(shallow_soil),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(cw_rice),  # type: ignore[arg-type]
    )
    res_shallow = asyncio.run(
        service_shallow.get_soil_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="rice",
            start_date=start,
            end_date=start + timedelta(days=1),
            planting_date=date(2024, 5, 1),
            initial_depletion_mm=10.0,
        )
    )
    assert res_shallow.completeness_flag == "HYDRAULICS_UNAVAILABLE"
    assert res_shallow.valid_days == 0

    # Day 2 missing ET0 breaks sequence cleanly: Day 1 VALID, Day 2 & Day 3 UNAVAILABLE
    full_soil = _soil_profile(
        [
            ("0-5cm", 0.0, 5.0),
            ("5-15cm", 5.0, 15.0),
            ("15-30cm", 15.0, 30.0),
            ("30-60cm", 30.0, 60.0),
        ]
    )
    cw_gap = _crop_water_summary(start, date(2024, 5, 1), [(4.0, 1.0), (None, 2.0), (4.0, 1.0)], crop_id="rice")
    service_gap = SoilWaterService(
        soil_service=_StubSoilService(full_soil),  # type: ignore[arg-type]
        crop_water_service=_StubCropWaterService(cw_gap),  # type: ignore[arg-type]
    )
    res_gap = asyncio.run(
        service_gap.get_soil_water_balance(
            latitude=10.7867,
            longitude=79.1378,
            crop_id="rice",
            start_date=start,
            end_date=start + timedelta(days=2),
            planting_date=date(2024, 5, 1),
            initial_depletion_mm=10.0,
        )
    )
    assert res_gap.completeness_flag == "PARTIAL"
    assert res_gap.valid_days == 1
    assert res_gap.missing_days == 2
    assert res_gap.daily_records[0].status == SoilWaterCalculationStatus.VALID
    assert res_gap.daily_records[1].status == SoilWaterCalculationStatus.UNAVAILABLE
    assert res_gap.daily_records[2].status == SoilWaterCalculationStatus.UNAVAILABLE
