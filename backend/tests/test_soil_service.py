import asyncio
from datetime import datetime, timezone
from typing import Any, List, Optional
import pytest

from app.ingestion.base import BaseIngestionProvider, ProviderStatus
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAccessVerificationError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.soil import (
    SOILGRIDS_SPATIAL_RESOLUTION_M,
    SoilDepthCode,
    SoilGridsParameters,
    SoilGridsProvider,
    SoilPropertyCode,
    SoilStatValue,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.soil import (
    ModelledSoilProfile,
    SoilDepthInterval,
    SoilDepthProfileSummary,
    SoilPropertyDepthObservation,
    SoilPropertyLayer,
    SoilStatisticSet,
)
from app.services.soil_service import SoilService


class StubSoilProvider(
    BaseIngestionProvider[ModelledSoilProfile, SoilGridsParameters]
):
    """Deterministic stub provider implementing BaseIngestionProvider for SoilService."""

    def __init__(
        self,
        *,
        error_to_raise: Optional[Exception] = None,
        status_accessible: bool = True,
        null_ph: bool = False,
    ) -> None:
        self.error_to_raise = error_to_raise
        self.status_accessible = status_accessible
        self.null_ph = null_ph
        self.captured_params: List[SoilGridsParameters] = []

    @property
    def provider_name(self) -> str:
        return "ISRIC SoilGrids"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.MODELLED

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        return SOILGRIDS_SPATIAL_RESOLUTION_M

    async def verify_access(self) -> ProviderStatus:
        return ProviderStatus(
            provider_name=self.provider_name,
            is_accessible=self.status_accessible,
            checked_at=datetime.now(timezone.utc),
            response_time_ms=8.4,
            status_message="OK" if self.status_accessible else "Unavailable",
        )

    async def fetch_raw(self, params: SoilGridsParameters) -> Any:
        self.captured_params.append(params)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        return {"ok": True}

    def normalize(
        self,
        raw_data: Any,
        params: SoilGridsParameters,
    ) -> ModelledSoilProfile:
        now = datetime.now(timezone.utc)
        coords = params.location.coordinates
        assert coords is not None
        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=DataSourceType.MODELLED,
            retrieved_at=now,
            source_record_id=f"soilgrids:v2.0:{coords.latitude:.4f},{coords.longitude:.4f}",
            spatial_resolution_m=SOILGRIDS_SPATIAL_RESOLUTION_M,
            confidence_score=None,
        )
        depth = SoilDepthInterval(label="0-5cm", top_depth_cm=0.0, bottom_depth_cm=5.0)
        mean_ph = None if self.null_ph else 6.4
        raw_ph = None if self.null_ph else 64.0
        obs = SoilPropertyDepthObservation(
            depth=depth,
            values=SoilStatisticSet(mean=mean_ph),
            raw_values=SoilStatisticSet(mean=raw_ph),
            mapped_unit="pH*10",
            unit="-",
            conversion_factor=10.0,
        )
        layer = SoilPropertyLayer(
            property_code="phh2o",
            property_name="Soil pH (H2O)",
            mapped_unit="pH*10",
            unit="-",
            conversion_factor=10.0,
            depths=[obs],
        )
        summary = SoilDepthProfileSummary(depth=depth, ph_h2o=mean_ph)
        return ModelledSoilProfile(
            profile_id=f"soilgrids-v2-{coords.latitude:.4f},{coords.longitude:.4f}",
            location=params.location,
            provider_coordinates=coords,
            masked_pixel=self.null_ph,
            layers=[layer],
            depth_summaries=[summary],
            source=metadata,
        )


def test_soil_service_defaults_to_soilgrids_provider() -> None:
    service = SoilService()
    assert isinstance(service.provider, SoilGridsProvider)


def test_soil_service_parameter_construction_and_defaults() -> None:
    stub = StubSoilProvider()
    service = SoilService(provider=stub)

    profile = asyncio.run(
        service.get_soil_profile(
            latitude=10.70,
            longitude=79.20,
            properties=[SoilPropertyCode.PH_H2O],
            depths=[SoilDepthCode.D0_5],
            values=[SoilStatValue.MEAN],
        )
    )

    assert len(stub.captured_params) == 1
    captured = stub.captured_params[0]
    assert captured.location.state_id == SoilService.DEFAULT_UNSPECIFIED_REGION_ID
    assert captured.location.district_id == SoilService.DEFAULT_UNSPECIFIED_REGION_ID
    assert captured.location.coordinates is not None
    assert captured.location.coordinates.latitude == 10.70
    assert captured.location.coordinates.longitude == 79.20
    assert captured.properties == [SoilPropertyCode.PH_H2O]
    assert captured.depths == [SoilDepthCode.D0_5]
    assert captured.values == [SoilStatValue.MEAN]
    assert profile.depth_summaries[0].ph_h2o == 6.4


def test_soil_service_preserves_provenance_and_metadata() -> None:
    stub = StubSoilProvider()
    service = SoilService(provider=stub)

    profile = asyncio.run(
        service.get_soil_profile(
            latitude=10.7867,
            longitude=79.1378,
            state_id="ST-TN",
            state_name="Tamil Nadu",
            district_id="DT-TNJ",
            district_name="Thanjavur",
            lgd_code=582,
        )
    )

    assert profile.location.state_id == "ST-TN"
    assert profile.location.district_name == "Thanjavur"
    assert profile.location.lgd_code == 582
    assert profile.source.source_name == "ISRIC SoilGrids"
    assert profile.source.source_type == DataSourceType.MODELLED
    assert profile.source.spatial_resolution_m == 250.0
    assert profile.source.retrieved_at.tzinfo == timezone.utc


def test_soil_service_does_not_fabricate_missing_values() -> None:
    stub = StubSoilProvider(null_ph=True)
    service = SoilService(provider=stub)

    profile = asyncio.run(service.get_soil_profile(latitude=10.7867, longitude=79.1378))
    assert profile.masked_pixel is True
    assert profile.depth_summaries[0].ph_h2o is None
    assert profile.depth_summaries[0].clay_pct is None


@pytest.mark.parametrize(
    "error",
    [
        ProviderConnectionError("Timeout", provider_name="ISRIC SoilGrids"),
        ProviderRateLimitError("Rate limit", provider_name="ISRIC SoilGrids", retry_after_seconds=60.0),
        ProviderAuthenticationError("Forbidden", provider_name="ISRIC SoilGrids"),
        DataExtractionError("Bad JSON", provider_name="ISRIC SoilGrids"),
        SchemaNormalizationError("Invalid unit", provider_name="ISRIC SoilGrids"),
    ],
)
def test_soil_service_propagates_errors_without_fallback(error: Exception) -> None:
    stub = StubSoilProvider(error_to_raise=error)
    service = SoilService(provider=stub)

    with pytest.raises(type(error)):
        asyncio.run(service.get_soil_profile(latitude=10.70, longitude=79.20))


def test_soil_service_status_and_verify_first() -> None:
    stub_ok = StubSoilProvider(status_accessible=True)
    status_ok = asyncio.run(SoilService(provider=stub_ok).check_provider_status())
    assert status_ok.is_accessible is True

    stub_down = StubSoilProvider(status_accessible=False)
    service_down = SoilService(provider=stub_down)
    with pytest.raises(ProviderAccessVerificationError):
        asyncio.run(service_down.get_soil_profile(latitude=10.70, longitude=79.20, verify_first=True))
