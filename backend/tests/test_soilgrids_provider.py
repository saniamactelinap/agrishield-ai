import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.ingestion.base import IngestionResult, ProviderStatus
from app.ingestion.exceptions import (
    DataExtractionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    SchemaNormalizationError,
)
from app.ingestion.providers.soil import (
    SOILGRIDS_DATASET_NAME,
    SOILGRIDS_MODEL_VERSION,
    SOILGRIDS_SPATIAL_RESOLUTION_M,
    SoilDepthCode,
    SoilGridsParameters,
    SoilGridsProvider,
    SoilPropertyCode,
    SoilStatValue,
)
from app.schemas.common import DataSourceType, GeoCoordinate
from app.schemas.location import LocationReference
from app.schemas.soil import ModelledSoilProfile


ALL_SIX_DEPTH_RANGES: Dict[str, tuple[int, int]] = {
    "0-5cm": (0, 5),
    "5-15cm": (5, 15),
    "15-30cm": (15, 30),
    "30-60cm": (30, 60),
    "60-100cm": (60, 100),
    "100-200cm": (100, 200),
}

UNIT_MEASURES: Dict[str, Dict[str, Any]] = {
    "phh2o": {"d_factor": 10, "mapped_units": "pH*10", "target_units": "-", "uncertainty_unit": ""},
    "soc": {"d_factor": 10, "mapped_units": "dg/kg", "target_units": "g/kg", "uncertainty_unit": ""},
    "clay": {"d_factor": 10, "mapped_units": "g/kg", "target_units": "%", "uncertainty_unit": ""},
    "sand": {"d_factor": 10, "mapped_units": "g/kg", "target_units": "%", "uncertainty_unit": ""},
    "silt": {"d_factor": 10, "mapped_units": "g/kg", "target_units": "%", "uncertainty_unit": ""},
    "bdod": {"d_factor": 100, "mapped_units": "cg/cm³", "target_units": "kg/dm³", "uncertainty_unit": ""},
    "cec": {"d_factor": 10, "mapped_units": "mmol(c)/kg", "target_units": "cmol(c)/kg", "uncertainty_unit": ""},
    "nitrogen": {"d_factor": 100, "mapped_units": "cg/kg", "target_units": "g/kg", "uncertainty_unit": ""},
}


@pytest.fixture
def sample_location() -> LocationReference:
    return LocationReference(
        state_id="ST-TN",
        state_name="Tamil Nadu",
        district_id="DT-TNJ",
        district_name="Thanjavur",
        coordinates=GeoCoordinate(latitude=10.70, longitude=79.20, elevation_m=58.0),
    )


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        SOILGRIDS_API_URL="https://rest.isric.org/soilgrids/v2.0",
        SOILGRIDS_CONNECT_TIMEOUT_SECONDS=2.0,
        SOILGRIDS_READ_TIMEOUT_SECONDS=10.0,
        SOILGRIDS_USER_AGENT="AgriShield-AI-Test/0.1.0",
    )


def _make_layer(
    name: str,
    depth_values: Dict[str, Dict[str, Any]],
    unit_measure_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    depths: List[Dict[str, Any]] = []
    for label, vals in depth_values.items():
        top, bottom = ALL_SIX_DEPTH_RANGES[label]
        depths.append(
            {
                "range": {"top_depth": top, "bottom_depth": bottom, "unit_depth": "cm"},
                "label": label,
                "values": vals,
            }
        )
    return {
        "name": name,
        "unit_measure": unit_measure_override or dict(UNIT_MEASURES[name]),
        "depths": depths,
    }


def _make_full_soilgrids_payload(
    *,
    lat: float = 10.70,
    lon: float = 79.20,
    depths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    target_depths = depths or ["0-5cm", "5-15cm", "15-30cm"]
    base_raw: Dict[str, Dict[str, Any]] = {
        "phh2o": {"Q0.05": 58, "Q0.5": 65, "Q0.95": 72, "mean": 65, "uncertainty": 2},
        "soc": {"Q0.05": 45, "Q0.5": 110, "Q0.95": 210, "mean": 125, "uncertainty": 15},
        "clay": {"Q0.05": 210, "Q0.5": 290, "Q0.95": 360, "mean": 295, "uncertainty": 5},
        "sand": {"Q0.05": 180, "Q0.5": 250, "Q0.95": 330, "mean": 251, "uncertainty": 6},
        "silt": {"Q0.05": 380, "Q0.5": 450, "Q0.95": 520, "mean": 454, "uncertainty": 3},
        "bdod": {"Q0.05": 95, "Q0.5": 120, "Q0.95": 148, "mean": 121, "uncertainty": 4},
        "cec": {"Q0.05": 90, "Q0.5": 145, "Q0.95": 230, "mean": 152, "uncertainty": 10},
        "nitrogen": {"Q0.05": 60, "Q0.5": 140, "Q0.95": 250, "mean": 155, "uncertainty": 14},
    }

    layers: List[Dict[str, Any]] = []
    for prop_code, vals in base_raw.items():
        depth_map = {
            depth_label: {k: (v + idx if isinstance(v, int) else v) for k, v in vals.items()}
            for idx, depth_label in enumerate(target_depths)
        }
        layers.append(_make_layer(prop_code, depth_map))

    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {"layers": layers},
        "query_time_s": 1.84,
    }


def test_soilgrids_parameters_validation(sample_location: LocationReference) -> None:
    params = SoilGridsParameters(location=sample_location)
    assert len(params.properties) == 8
    assert params.depths == [SoilDepthCode.D0_5, SoilDepthCode.D5_15, SoilDepthCode.D15_30]
    assert len(params.values) == 5

    # Deduplication preserves order
    deduped = SoilGridsParameters(
        location=sample_location,
        properties=[SoilPropertyCode.PH_H2O, SoilPropertyCode.SOC, SoilPropertyCode.PH_H2O],
        depths=[SoilDepthCode.D0_5, SoilDepthCode.D0_5],
        values=[SoilStatValue.MEAN, SoilStatValue.MEAN],
    )
    assert deduped.properties == [SoilPropertyCode.PH_H2O, SoilPropertyCode.SOC]
    assert deduped.depths == [SoilDepthCode.D0_5]
    assert deduped.values == [SoilStatValue.MEAN]

    # Missing coordinates rejected
    no_coords = LocationReference(state_id="ST-TN", district_id="DT-TNJ")
    with pytest.raises(ValidationError):
        SoilGridsParameters(location=no_coords)

    # Extra parameters rejected
    with pytest.raises(ValidationError):
        SoilGridsParameters(location=sample_location, unknown_arg=1)  # type: ignore[call-arg]

    # Invalid GeoCoordinate bounds rejected
    with pytest.raises(ValidationError):
        GeoCoordinate(latitude=95.0, longitude=79.0)
    with pytest.raises(ValidationError):
        GeoCoordinate(latitude=10.0, longitude=185.0)


def test_query_construction_and_custom_configuration(sample_location: LocationReference) -> None:
    captured_requests: List[httpx.Request] = []
    payload = _make_full_soilgrids_payload(depths=["0-5cm", "100-200cm"])

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=payload)

    custom_settings = Settings(
        SOILGRIDS_API_URL="https://soil.example.org/soilgrids/v2.0/",
        SOILGRIDS_CONNECT_TIMEOUT_SECONDS=3.0,
        SOILGRIDS_READ_TIMEOUT_SECONDS=12.0,
        SOILGRIDS_USER_AGENT="AgriShield-CustomAgent/2.0",
    )
    provider = SoilGridsProvider(
        transport=httpx.MockTransport(handler),
        app_settings=custom_settings,
    )
    params = SoilGridsParameters(
        location=sample_location,
        properties=[SoilPropertyCode.PH_H2O, SoilPropertyCode.NITROGEN],
        depths=[SoilDepthCode.D0_5, SoilDepthCode.D100_200],
        values=[SoilStatValue.MEAN, SoilStatValue.UNCERTAINTY],
    )

    result = asyncio.run(provider.ingest(params))
    assert isinstance(result, IngestionResult)
    assert len(captured_requests) == 1

    req = captured_requests[0]
    assert req.url.path == "/soilgrids/v2.0/properties/query"
    assert req.headers["user-agent"] == "AgriShield-CustomAgent/2.0"

    q_pairs = req.url.params.multi_items()
    assert ("lat", "10.7") in q_pairs
    assert ("lon", "79.2") in q_pairs
    assert req.url.params.get_list("property") == ["phh2o", "nitrogen"]
    assert req.url.params.get_list("depth") == ["0-5cm", "100-200cm"]
    assert req.url.params.get_list("value") == ["mean", "uncertainty"]


def test_full_normalization_unit_conversions_and_provenance(
    sample_location: LocationReference,
    test_settings: Settings,
) -> None:
    all_depths = [d.value for d in SoilDepthCode]
    payload = _make_full_soilgrids_payload(depths=all_depths)

    provider = SoilGridsProvider(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)),
        app_settings=test_settings,
    )
    params = SoilGridsParameters(location=sample_location, depths=list(SoilDepthCode))

    result = asyncio.run(provider.ingest(params))
    profile = result.data

    assert isinstance(profile, ModelledSoilProfile)
    assert profile.dataset == SOILGRIDS_DATASET_NAME
    assert profile.model_version == SOILGRIDS_MODEL_VERSION
    assert profile.masked_pixel is False
    assert profile.query_time_s == pytest.approx(1.84)
    assert profile.provider_coordinates == GeoCoordinate(latitude=10.70, longitude=79.20)

    # Provenance verification
    assert profile.source.source_name == "ISRIC SoilGrids"
    assert profile.source.source_type == DataSourceType.MODELLED
    assert profile.source.retrieved_at.tzinfo == timezone.utc
    assert profile.source.spatial_resolution_m == SOILGRIDS_SPATIAL_RESOLUTION_M
    assert profile.source.confidence_score is None
    assert result.metadata.source_type == DataSourceType.MODELLED

    # All 8 layers and 6 depths preserved
    assert len(profile.layers) == 8
    assert len(profile.depth_summaries) == 6
    assert [d.depth.label for d in profile.depth_summaries] == all_depths

    # Check exact unit conversions at 0-5cm
    top = profile.depth_summaries[0]
    assert top.depth.top_depth_cm == 0.0
    assert top.depth.bottom_depth_cm == 5.0
    assert top.ph_h2o == pytest.approx(6.5)  # 65 / 10
    assert top.organic_carbon_g_kg == pytest.approx(12.5)  # 125 / 10
    assert top.clay_pct == pytest.approx(29.5)  # 295 / 10
    assert top.sand_pct == pytest.approx(25.1)  # 251 / 10
    assert top.silt_pct == pytest.approx(45.4)  # 454 / 10
    assert top.bulk_density_kg_dm3 == pytest.approx(1.21)  # 121 / 100
    assert top.cec_cmol_kg == pytest.approx(15.2)  # 152 / 10
    assert top.total_nitrogen_g_kg == pytest.approx(1.55)  # 155 / 100

    # Check raw units, conversion factors, quantiles, and uncertainty factor 10 preserved
    bdod_layer = next(layer for layer in profile.layers if layer.property_code == "bdod")
    assert bdod_layer.mapped_unit == "cg/cm³"
    assert bdod_layer.unit == "kg/dm³"
    assert bdod_layer.conversion_factor == 100.0
    obs_0_5 = bdod_layer.depths[0]
    assert obs_0_5.raw_values.mean == 121.0
    assert obs_0_5.raw_values.q0_05 == 95.0
    assert obs_0_5.raw_values.q0_5 == 120.0
    assert obs_0_5.raw_values.q0_95 == 148.0
    assert obs_0_5.raw_values.uncertainty == 4.0
    assert obs_0_5.values.mean == pytest.approx(1.21)
    assert obs_0_5.values.q0_05 == pytest.approx(0.95)
    assert obs_0_5.values.q0_5 == pytest.approx(1.20)
    assert obs_0_5.values.q0_95 == pytest.approx(1.48)
    assert obs_0_5.values.uncertainty == pytest.approx(0.4)  # 4 / 10.0


def test_masked_pixel_and_partial_nulls_do_not_default_to_zero(
    sample_location: LocationReference,
    test_settings: Settings,
) -> None:
    # Urban/water pixel: all null values
    masked_payload = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [79.1378, 10.7867]},
        "properties": {
            "layers": [
                _make_layer(
                    "phh2o",
                    {"0-5cm": {"mean": None, "Q0.05": None, "Q0.5": None, "Q0.95": None, "uncertainty": None}},
                ),
                _make_layer(
                    "soc",
                    {"0-5cm": {"mean": None, "Q0.05": None, "Q0.5": None, "Q0.95": None, "uncertainty": None}},
                ),
            ]
        },
        "query_time_s": 0.31,
    }
    provider = SoilGridsProvider(app_settings=test_settings)
    params = SoilGridsParameters(
        location=sample_location,
        properties=[SoilPropertyCode.PH_H2O, SoilPropertyCode.SOC],
        depths=[SoilDepthCode.D0_5],
    )

    masked_profile = provider.normalize(masked_payload, params)
    assert masked_profile.masked_pixel is True
    assert masked_profile.layers[0].depths[0].values.mean is None
    assert masked_profile.depth_summaries[0].ph_h2o is None
    assert masked_profile.depth_summaries[0].organic_carbon_g_kg is None
    assert masked_profile.depth_summaries[0].clay_pct is None

    # Partial property availability: clay present at 0-5cm only, phh2o missing at 0-5cm
    partial_payload = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [79.20, 10.70]},
        "properties": {
            "layers": [
                _make_layer("clay", {"0-5cm": {"mean": 280}, "5-15cm": {"mean": 310}}),
                _make_layer("phh2o", {"5-15cm": {"mean": 68}}),
            ]
        },
    }
    partial_profile = provider.normalize(partial_payload, params)
    assert partial_profile.masked_pixel is False
    assert partial_profile.depth_summaries[0].depth.label == "0-5cm"
    assert partial_profile.depth_summaries[0].clay_pct == pytest.approx(28.0)
    assert partial_profile.depth_summaries[0].ph_h2o is None
    assert partial_profile.depth_summaries[1].depth.label == "5-15cm"
    assert partial_profile.depth_summaries[1].clay_pct == pytest.approx(31.0)
    assert partial_profile.depth_summaries[1].ph_h2o == pytest.approx(6.8)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: "not-a-dict",
        lambda p: {**p, "properties": None},
        lambda p: {**p, "properties": {"layers": []}},
        lambda p: {**p, "properties": {"layers": [{"name": "unknown_prop", "unit_measure": UNIT_MEASURES["phh2o"], "depths": []}]}},
        lambda p: {**p, "geometry": {"type": "Point", "coordinates": [250.0, 10.0]}},
        lambda p: {**p, "query_time_s": -1.0},
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    _make_layer(
                        "phh2o",
                        {"0-5cm": {"mean": True}},  # bool numeric injection
                    )
                ]
            },
        },
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    _make_layer(
                        "phh2o",
                        {"0-5cm": {"mean": "6.5"}},  # string numeric
                    )
                ]
            },
        },
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    _make_layer(
                        "phh2o",
                        {"0-5cm": {"mean": float("nan")}},
                    )
                ]
            },
        },
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    _make_layer(
                        "phh2o",
                        {"0-5cm": {"mean": 65}},
                        unit_measure_override={
                            "d_factor": 100,  # mismatch vs expected 10 for phh2o
                            "mapped_units": "pH*10",
                            "target_units": "-",
                        },
                    )
                ]
            },
        },
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    _make_layer(
                        "clay",
                        {"0-5cm": {"mean": 250}},
                        unit_measure_override={
                            "d_factor": 10,
                            "mapped_units": "g/kg",
                            "target_units": "invalid_unit",
                        },
                    )
                ]
            },
        },
        lambda p: {
            "type": "Feature",
            "properties": {
                "layers": [
                    {
                        "name": "phh2o",
                        "unit_measure": UNIT_MEASURES["phh2o"],
                        "depths": [
                            {
                                "range": {"top_depth": 15, "bottom_depth": 5, "unit_depth": "cm"},
                                "label": "15-5cm",
                                "values": {"mean": 65},
                            }
                        ],
                    }
                ]
            },
        },
    ],
)
def test_malformed_values_and_unexpected_structures_raise_schema_normalization_error(
    sample_location: LocationReference,
    test_settings: Settings,
    mutator: Any,
) -> None:
    provider = SoilGridsProvider(app_settings=test_settings)
    params = SoilGridsParameters(location=sample_location)
    base = _make_full_soilgrids_payload(depths=["0-5cm"])
    bad_payload = mutator(base)

    with pytest.raises(SchemaNormalizationError):
        provider.normalize(bad_payload, params)


def test_network_connection_and_timeout_errors(
    sample_location: LocationReference,
    test_settings: Settings,
) -> None:
    def conn_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS resolution failed", request=request)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Read timed out", request=request)

    params = SoilGridsParameters(location=sample_location)

    p_conn = SoilGridsProvider(
        transport=httpx.MockTransport(conn_err_handler),
        app_settings=test_settings,
    )
    with pytest.raises(ProviderConnectionError):
        asyncio.run(p_conn.fetch_raw(params))

    p_timeout = SoilGridsProvider(
        transport=httpx.MockTransport(timeout_handler),
        app_settings=test_settings,
    )
    with pytest.raises(ProviderConnectionError):
        asyncio.run(p_timeout.fetch_raw(params))


@pytest.mark.parametrize(
    "status_code,expected_exc",
    [
        (400, DataExtractionError),
        (422, DataExtractionError),
        (401, ProviderAuthenticationError),
        (403, ProviderAuthenticationError),
        (500, DataExtractionError),
        (503, DataExtractionError),
    ],
)
def test_http_error_status_mapping(
    sample_location: LocationReference,
    test_settings: Settings,
    status_code: int,
    expected_exc: type[Exception],
) -> None:
    provider = SoilGridsProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(status_code, json={"detail": f"Error {status_code}"})
        ),
        app_settings=test_settings,
    )
    params = SoilGridsParameters(location=sample_location)

    with pytest.raises(expected_exc):
        asyncio.run(provider.fetch_raw(params))


def test_http_429_preserves_retry_after(
    sample_location: LocationReference,
    test_settings: Settings,
) -> None:
    provider = SoilGridsProvider(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                429,
                headers={"Retry-After": "45"},
                json={"detail": "Rate limit exceeded"},
            )
        ),
        app_settings=test_settings,
    )
    params = SoilGridsParameters(location=sample_location)

    with pytest.raises(ProviderRateLimitError) as exc_info:
        asyncio.run(provider.fetch_raw(params))
    assert exc_info.value.retry_after_seconds == 45.0


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda req: httpx.Response(200, content=b"{bad-json", headers={"content-type": "application/json"}),
        lambda req: httpx.Response(200, json=["unexpected", "list"]),
        lambda req: httpx.Response(200, json={"detail": "Upstream service paused"}),
    ],
)
def test_malformed_json_and_error_payloads_raise_data_extraction_error(
    sample_location: LocationReference,
    test_settings: Settings,
    response_factory: Any,
) -> None:
    provider = SoilGridsProvider(
        transport=httpx.MockTransport(response_factory),
        app_settings=test_settings,
    )
    params = SoilGridsParameters(location=sample_location)

    with pytest.raises(DataExtractionError):
        asyncio.run(provider.fetch_raw(params))


def test_verify_access_and_client_lifecycle(
    sample_location: LocationReference,
    test_settings: Settings,
) -> None:
    # verify_access success via /properties/layers
    seen_paths: List[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"layers": [{"property": "phh2o"}]})

    provider_ok = SoilGridsProvider(
        transport=httpx.MockTransport(ok_handler),
        app_settings=test_settings,
    )
    status_ok = asyncio.run(provider_ok.verify_access())
    assert isinstance(status_ok, ProviderStatus)
    assert status_ok.is_accessible is True
    assert status_ok.provider_name == "ISRIC SoilGrids"
    assert seen_paths == ["/soilgrids/v2.0/properties/layers"]

    # verify_access failure on upstream 503
    provider_down = SoilGridsProvider(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="Service unavailable")),
        app_settings=test_settings,
    )
    status_down = asyncio.run(provider_down.verify_access())
    assert status_down.is_accessible is False

    # Injected AsyncClient is reused and NOT closed by provider
    async def run_injected_client_test() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=_make_full_soilgrids_payload(depths=["0-5cm"]))
            )
        ) as shared_client:
            p = SoilGridsProvider(client=shared_client, app_settings=test_settings)
            params = SoilGridsParameters(
                location=sample_location,
                depths=[SoilDepthCode.D0_5],
            )
            profile = (await p.ingest(params)).data
            assert profile.source.source_type == DataSourceType.MODELLED
            assert not shared_client.is_closed

    asyncio.run(run_injected_client_test())
