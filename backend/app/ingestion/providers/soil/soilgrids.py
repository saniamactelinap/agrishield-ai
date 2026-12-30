"""ISRIC SoilGrids REST API v2.0 ingestion provider for AgriShield AI."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import httpx
from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator

from app.core.config import Settings, settings
from app.ingestion.base import (
    BaseIngestionProvider,
    IngestionParameters,
    ProviderStatus,
)
from app.ingestion.exceptions import (
    DataExtractionError,
    IngestionError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    SchemaNormalizationError,
)
from app.schemas.common import DataSourceMetadata, DataSourceType, GeoCoordinate
from app.schemas.soil import (
    ModelledSoilProfile,
    SoilDepthInterval,
    SoilDepthProfileSummary,
    SoilPropertyDepthObservation,
    SoilPropertyLayer,
    SoilStatisticSet,
)


SOILGRIDS_DATASET_NAME = "SoilGrids 2.0"
SOILGRIDS_MODEL_VERSION = "2.0"
SOILGRIDS_SPATIAL_RESOLUTION_M = 250.0
# Per ISRIC SoilGrids v2.0 docs, the uncertainty layer equals ((Q0.95 - Q0.05) / Q0.50) * 10.
SOILGRIDS_UNCERTAINTY_SCALE = 10.0


class SoilPropertyCode(str, Enum):
    """Agricultural soil properties supported on ISRIC SoilGrids REST API v2.0."""

    PH_H2O = "phh2o"
    SOC = "soc"
    CLAY = "clay"
    SAND = "sand"
    SILT = "silt"
    BDOD = "bdod"
    CEC = "cec"
    NITROGEN = "nitrogen"


class SoilDepthCode(str, Enum):
    """Standard GlobalSoilMap depth intervals supported by SoilGrids v2.0."""

    D0_5 = "0-5cm"
    D5_15 = "5-15cm"
    D15_30 = "15-30cm"
    D30_60 = "30-60cm"
    D60_100 = "60-100cm"
    D100_200 = "100-200cm"


class SoilStatValue(str, Enum):
    """Statistical summary layers available on SoilGrids v2.0 properties/query."""

    MEAN = "mean"
    Q0_05 = "Q0.05"
    Q0_5 = "Q0.5"
    Q0_95 = "Q0.95"
    UNCERTAINTY = "uncertainty"


@dataclass(frozen=True)
class _PropertySpec:
    display_name: str
    expected_d_factor: float
    expected_target_units: Tuple[str, ...]
    summary_field: str


_PROPERTY_SPECS: Dict[str, _PropertySpec] = {
    SoilPropertyCode.PH_H2O.value: _PropertySpec(
        display_name="Soil pH (H2O)",
        expected_d_factor=10.0,
        expected_target_units=("-", "pH"),
        summary_field="ph_h2o",
    ),
    SoilPropertyCode.SOC.value: _PropertySpec(
        display_name="Soil Organic Carbon",
        expected_d_factor=10.0,
        expected_target_units=("g/kg",),
        summary_field="organic_carbon_g_kg",
    ),
    SoilPropertyCode.CLAY.value: _PropertySpec(
        display_name="Clay Content (<0.002 mm)",
        expected_d_factor=10.0,
        expected_target_units=("%", "g/100g (%)"),
        summary_field="clay_pct",
    ),
    SoilPropertyCode.SAND.value: _PropertySpec(
        display_name="Sand Content (>0.05 mm)",
        expected_d_factor=10.0,
        expected_target_units=("%", "g/100g (%)"),
        summary_field="sand_pct",
    ),
    SoilPropertyCode.SILT.value: _PropertySpec(
        display_name="Silt Content (0.002-0.05 mm)",
        expected_d_factor=10.0,
        expected_target_units=("%", "g/100g (%)"),
        summary_field="silt_pct",
    ),
    SoilPropertyCode.BDOD.value: _PropertySpec(
        display_name="Bulk Density (Fine Earth)",
        expected_d_factor=100.0,
        expected_target_units=("kg/dm³", "kg/dm3", "g/cm³", "g/cm3"),
        summary_field="bulk_density_kg_dm3",
    ),
    SoilPropertyCode.CEC.value: _PropertySpec(
        display_name="Cation Exchange Capacity (pH 7)",
        expected_d_factor=10.0,
        expected_target_units=("cmol(c)/kg",),
        summary_field="cec_cmol_kg",
    ),
    SoilPropertyCode.NITROGEN.value: _PropertySpec(
        display_name="Total Nitrogen",
        expected_d_factor=100.0,
        expected_target_units=("g/kg",),
        summary_field="total_nitrogen_g_kg",
    ),
}


DEFAULT_SOIL_PROPERTIES: Tuple[SoilPropertyCode, ...] = (
    SoilPropertyCode.PH_H2O,
    SoilPropertyCode.SOC,
    SoilPropertyCode.CLAY,
    SoilPropertyCode.SAND,
    SoilPropertyCode.SILT,
    SoilPropertyCode.BDOD,
    SoilPropertyCode.CEC,
    SoilPropertyCode.NITROGEN,
)

DEFAULT_SOIL_DEPTHS: Tuple[SoilDepthCode, ...] = (
    SoilDepthCode.D0_5,
    SoilDepthCode.D5_15,
    SoilDepthCode.D15_30,
)

DEFAULT_SOIL_VALUES: Tuple[SoilStatValue, ...] = (
    SoilStatValue.MEAN,
    SoilStatValue.Q0_05,
    SoilStatValue.Q0_5,
    SoilStatValue.Q0_95,
    SoilStatValue.UNCERTAINTY,
)


def _dedupe_preserving_order(items: Sequence[Any]) -> List[Any]:
    seen = set()
    result: List[Any] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


class SoilGridsParameters(IngestionParameters):
    """Validated query parameters for ISRIC SoilGrids REST API v2.0 property queries."""

    properties: List[SoilPropertyCode] = Field(
        default_factory=lambda: list(DEFAULT_SOIL_PROPERTIES),
        min_length=1,
        description="SoilGrids property layers to retrieve",
    )
    depths: List[SoilDepthCode] = Field(
        default_factory=lambda: list(DEFAULT_SOIL_DEPTHS),
        min_length=1,
        description="Standard SoilGrids depth intervals to query",
    )
    values: List[SoilStatValue] = Field(
        default_factory=lambda: list(DEFAULT_SOIL_VALUES),
        min_length=1,
        description="Statistical summary values to retrieve per property and depth",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("properties", "depths", "values")
    @classmethod
    def deduplicate_selections(cls, items: List[Any]) -> List[Any]:
        return _dedupe_preserving_order(items)

    @model_validator(mode="after")
    def validate_coordinates_present(self) -> "SoilGridsParameters":
        coords = self.location.coordinates
        if coords is None:
            raise ValueError(
                "LocationReference must include GeoCoordinate (latitude and longitude) for SoilGrids queries."
            )
        if not (math.isfinite(coords.latitude) and math.isfinite(coords.longitude)):
            raise ValueError(
                "Location coordinates must contain finite numeric latitude and longitude values."
            )
        return self


class SoilGridsProvider(
    BaseIngestionProvider[ModelledSoilProfile, SoilGridsParameters]
):
    """Asynchronous client and deterministic normalizer for ISRIC SoilGrids REST API v2.0.

    Documentation: https://rest.isric.org/soilgrids/v2.0/docs
    OpenAPI schema: https://rest.isric.org/soilgrids/v2.0/openapi.json
    Returns `ModelledSoilProfile` stamped with `DataSourceType.MODELLED` provenance.
    """

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        app_settings: Optional[Settings] = None,
    ) -> None:
        self._client = client
        self._transport = transport
        self._settings = app_settings or settings

    @property
    def provider_name(self) -> str:
        return "ISRIC SoilGrids"

    @property
    def source_type(self) -> DataSourceType:
        return DataSourceType.MODELLED

    @property
    def default_spatial_resolution_m(self) -> Optional[float]:
        return SOILGRIDS_SPATIAL_RESOLUTION_M

    def _build_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self._settings.SOILGRIDS_CONNECT_TIMEOUT_SECONDS,
            read=self._settings.SOILGRIDS_READ_TIMEOUT_SECONDS,
            write=self._settings.SOILGRIDS_READ_TIMEOUT_SECONDS,
            pool=self._settings.SOILGRIDS_CONNECT_TIMEOUT_SECONDS,
        )

    def _build_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self._settings.SOILGRIDS_USER_AGENT,
            "Accept": "application/json",
        }

    def _create_managed_client(self) -> httpx.AsyncClient:
        client_kwargs: Dict[str, Any] = {
            "timeout": self._build_timeout(),
            "headers": self._build_headers(),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        return httpx.AsyncClient(**client_kwargs)

    async def _get_json(
        self,
        endpoint_path: str,
        query_params: Optional[Sequence[Tuple[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Execute an HTTP GET request against the configured ISRIC SoilGrids API."""
        url = f"{self._settings.SOILGRIDS_API_URL.rstrip('/')}/{endpoint_path.lstrip('/')}"
        try:
            if self._client is not None:
                response = await self._client.get(
                    url,
                    params=query_params,
                    timeout=self._build_timeout(),
                    headers=self._build_headers(),
                )
            else:
                async with self._create_managed_client() as client:
                    response = await client.get(url, params=query_params)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                message=f"Request to ISRIC SoilGrids API timed out: {exc}",
                provider_name=self.provider_name,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(
                message=f"Network failure while contacting ISRIC SoilGrids API: {exc}",
                provider_name=self.provider_name,
            ) from exc

        return self._handle_response(response)

    def _handle_response(self, response: httpx.Response) -> Dict[str, Any]:
        status_code = response.status_code

        if status_code in (401, 403):
            raise ProviderAuthenticationError(
                message=f"Authentication or authorization failed (HTTP {status_code}).",
                provider_name=self.provider_name,
                details={"status_code": status_code},
            )

        if status_code == 429:
            retry_after = self._parse_retry_after(response.headers.get("Retry-After"))
            raise ProviderRateLimitError(
                message="ISRIC SoilGrids API rate limit exceeded (HTTP 429; Fair Use limit is 5 calls/minute).",
                provider_name=self.provider_name,
                retry_after_seconds=retry_after,
                details={"status_code": status_code},
            )

        if status_code >= 400:
            reason = self._extract_error_reason(response)
            raise DataExtractionError(
                message=f"ISRIC SoilGrids API request failed (HTTP {status_code}): {reason}",
                provider_name=self.provider_name,
                details={"status_code": status_code, "reason": reason},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise DataExtractionError(
                message="ISRIC SoilGrids API returned invalid JSON.",
                provider_name=self.provider_name,
            ) from exc

        if not isinstance(payload, dict):
            raise DataExtractionError(
                message="ISRIC SoilGrids response JSON must be an object.",
                provider_name=self.provider_name,
            )

        if "detail" in payload and "properties" not in payload and "layers" not in payload:
            reason = str(payload.get("detail") or "Unspecified API error")
            raise DataExtractionError(
                message=f"ISRIC SoilGrids API returned an error payload: {reason}",
                provider_name=self.provider_name,
                details={"reason": reason},
            )

        return payload

    @staticmethod
    def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
        if not header_value:
            return None
        try:
            seconds = float(header_value.strip())
            return seconds if seconds >= 0.0 else None
        except ValueError:
            return None

    @staticmethod
    def _extract_error_reason(response: httpx.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                if payload.get("detail") is not None:
                    return str(payload["detail"])
                if payload.get("message") is not None:
                    return str(payload["message"])
        except ValueError:
            pass
        text = response.text.strip()
        return text if text else f"HTTP {response.status_code}"

    async def verify_access(self) -> ProviderStatus:
        """Verify ISRIC SoilGrids API reachability using the lightweight /properties/layers endpoint."""
        checked_at = datetime.now(timezone.utc)
        start = time.perf_counter()

        try:
            payload = await self._get_json("properties/layers")
            if not isinstance(payload.get("layers"), list):
                raise DataExtractionError(
                    message="ISRIC SoilGrids /properties/layers response did not include a layers list.",
                    provider_name=self.provider_name,
                )
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=True,
                checked_at=checked_at,
                response_time_ms=round(elapsed_ms, 2),
                status_message="ISRIC SoilGrids REST API v2.0 is accessible.",
            )
        except IngestionError as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ProviderStatus(
                provider_name=self.provider_name,
                is_accessible=False,
                checked_at=checked_at,
                response_time_ms=round(elapsed_ms, 2),
                status_message=str(exc),
            )

    def _validate_coordinates(self, params: SoilGridsParameters) -> Tuple[float, float]:
        coords = params.location.coordinates
        if coords is None:
            raise DataExtractionError(
                message="LocationReference must include GeoCoordinate (latitude and longitude) for SoilGrids queries.",
                provider_name=self.provider_name,
            )
        if not (math.isfinite(coords.latitude) and math.isfinite(coords.longitude)):
            raise DataExtractionError(
                message="Location coordinates must be finite numeric latitude and longitude values.",
                provider_name=self.provider_name,
            )
        return coords.latitude, coords.longitude

    def _build_query_params(self, params: SoilGridsParameters) -> List[Tuple[str, Any]]:
        lat, lon = self._validate_coordinates(params)
        query_items: List[Tuple[str, Any]] = [
            ("lat", lat),
            ("lon", lon),
        ]
        for prop in params.properties:
            query_items.append(("property", prop.value))
        for depth in params.depths:
            query_items.append(("depth", depth.value))
        for stat in params.values:
            query_items.append(("value", stat.value))
        return query_items

    async def fetch_raw(self, params: SoilGridsParameters) -> Dict[str, Any]:
        """Fetch raw SoilGrids GeoJSON Feature payload from /properties/query."""
        query_params = self._build_query_params(params)
        return await self._get_json("properties/query", query_params=query_params)

    def normalize(
        self,
        raw_data: Any,
        params: SoilGridsParameters,
    ) -> ModelledSoilProfile:
        """Synchronously validate and normalize raw SoilGrids GeoJSON into ModelledSoilProfile."""
        if not isinstance(raw_data, dict):
            raise SchemaNormalizationError(
                message="Raw SoilGrids payload must be a JSON object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        if "detail" in raw_data and "properties" not in raw_data:
            raise SchemaNormalizationError(
                message=f"Cannot normalize SoilGrids error payload: {raw_data.get('detail')}",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        provider_coordinates = self._extract_provider_coordinates(raw_data)
        query_time_s = self._extract_optional_non_negative_float(
            raw_data.get("query_time_s"),
            field_name="query_time_s",
            raw_data=raw_data,
        )

        properties_block = raw_data.get("properties")
        if not isinstance(properties_block, dict):
            raise SchemaNormalizationError(
                message="SoilGrids payload must include a 'properties' object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        raw_layers = properties_block.get("layers")
        if not isinstance(raw_layers, list) or not raw_layers:
            raise SchemaNormalizationError(
                message="SoilGrids 'properties.layers' must be a non-empty list.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        normalized_layers: List[SoilPropertyLayer] = []
        any_non_null_value = False

        for layer_idx, raw_layer in enumerate(raw_layers):
            layer, layer_has_value = self._normalize_layer(raw_layer, layer_idx, raw_data)
            normalized_layers.append(layer)
            if layer_has_value:
                any_non_null_value = True

        depth_summaries = self._build_depth_summaries(normalized_layers, raw_data)

        req_coords = params.location.coordinates
        coord_tag = (
            f"{req_coords.latitude:.4f},{req_coords.longitude:.4f}"
            if req_coords is not None
            else "unknown"
        )
        retrieved_at = datetime.now(timezone.utc)

        metadata = DataSourceMetadata(
            source_name=self.provider_name,
            source_type=self.source_type,
            retrieved_at=retrieved_at,
            source_record_id=f"soilgrids:v2.0:{coord_tag}",
            spatial_resolution_m=self.default_spatial_resolution_m,
            confidence_score=None,
        )

        profile_id = f"soilgrids-v2-{coord_tag}-{retrieved_at.strftime('%Y%m%dT%H%M%SZ')}"

        try:
            return ModelledSoilProfile(
                profile_id=profile_id,
                dataset=SOILGRIDS_DATASET_NAME,
                model_version=SOILGRIDS_MODEL_VERSION,
                location=params.location,
                provider_coordinates=provider_coordinates,
                query_time_s=query_time_s,
                masked_pixel=not any_non_null_value,
                layers=normalized_layers,
                depth_summaries=depth_summaries,
                source=metadata,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message="Normalized SoilGrids soil profile failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

    def _extract_provider_coordinates(self, raw_data: Dict[str, Any]) -> Optional[GeoCoordinate]:
        geometry = raw_data.get("geometry")
        if geometry is None:
            return None
        if not isinstance(geometry, dict):
            raise SchemaNormalizationError(
                message="SoilGrids 'geometry' must be an object when present.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        coords = geometry.get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            raise SchemaNormalizationError(
                message="SoilGrids 'geometry.coordinates' must contain [longitude, latitude].",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        lon_raw, lat_raw = coords[0], coords[1]
        lon = self._parse_required_finite_float(lon_raw, "geometry.coordinates[0]", raw_data)
        lat = self._parse_required_finite_float(lat_raw, "geometry.coordinates[1]", raw_data)
        try:
            return GeoCoordinate(latitude=lat, longitude=lon)
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message="SoilGrids 'geometry.coordinates' contain out-of-range coordinates.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

    def _normalize_layer(
        self,
        raw_layer: Any,
        layer_idx: int,
        raw_data: Dict[str, Any],
    ) -> Tuple[SoilPropertyLayer, bool]:
        if not isinstance(raw_layer, dict):
            raise SchemaNormalizationError(
                message=f"Layer at index {layer_idx} must be an object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        prop_code = raw_layer.get("name")
        if not isinstance(prop_code, str) or not prop_code.strip():
            raise SchemaNormalizationError(
                message=f"Layer at index {layer_idx} is missing a valid 'name' property code.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        prop_code = prop_code.strip()

        spec = _PROPERTY_SPECS.get(prop_code)
        if spec is None:
            raise SchemaNormalizationError(
                message=f"Unsupported or unrecognized SoilGrids property layer '{prop_code}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        unit_measure = raw_layer.get("unit_measure")
        if not isinstance(unit_measure, dict):
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' is missing required 'unit_measure' metadata.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        mapped_unit = unit_measure.get("mapped_units")
        target_unit = unit_measure.get("target_units")
        d_factor_raw = unit_measure.get("d_factor")
        uncertainty_unit_raw = unit_measure.get("uncertainty_unit")

        if not isinstance(mapped_unit, str) or not mapped_unit.strip():
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' is missing 'unit_measure.mapped_units'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        if not isinstance(target_unit, str) or not target_unit.strip():
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' is missing 'unit_measure.target_units'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        mapped_unit = mapped_unit.strip()
        target_unit = target_unit.strip()

        if uncertainty_unit_raw is not None and not isinstance(uncertainty_unit_raw, str):
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' has invalid 'unit_measure.uncertainty_unit'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        uncertainty_unit = uncertainty_unit_raw.strip() if uncertainty_unit_raw else None

        d_factor = self._parse_required_finite_float(
            d_factor_raw,
            f"layers.{prop_code}.unit_measure.d_factor",
            raw_data,
        )
        if d_factor <= 0.0:
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' reported invalid non-positive d_factor ({d_factor}).",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        if not math.isclose(d_factor, spec.expected_d_factor, rel_tol=0.0, abs_tol=1e-9):
            raise SchemaNormalizationError(
                message=(
                    f"Unexpected d_factor for '{prop_code}': expected {spec.expected_d_factor}, got {d_factor}."
                ),
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        if target_unit not in spec.expected_target_units:
            raise SchemaNormalizationError(
                message=(
                    f"Unexpected target_units for '{prop_code}': expected one of "
                    f"{spec.expected_target_units}, got '{target_unit}'."
                ),
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        raw_depths = raw_layer.get("depths")
        if not isinstance(raw_depths, list) or not raw_depths:
            raise SchemaNormalizationError(
                message=f"Layer '{prop_code}' must contain a non-empty 'depths' list.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        depth_observations: List[SoilPropertyDepthObservation] = []
        layer_has_value = False

        for depth_idx, raw_depth in enumerate(raw_depths):
            obs, depth_has_value = self._normalize_depth_observation(
                raw_depth=raw_depth,
                prop_code=prop_code,
                depth_idx=depth_idx,
                mapped_unit=mapped_unit,
                target_unit=target_unit,
                d_factor=d_factor,
                uncertainty_unit=uncertainty_unit,
                raw_data=raw_data,
            )
            depth_observations.append(obs)
            if depth_has_value:
                layer_has_value = True

        try:
            layer = SoilPropertyLayer(
                property_code=prop_code,
                property_name=spec.display_name,
                mapped_unit=mapped_unit,
                unit=target_unit,
                conversion_factor=d_factor,
                depths=depth_observations,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message=f"SoilGrids layer '{prop_code}' failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

        return layer, layer_has_value

    def _normalize_depth_observation(
        self,
        *,
        raw_depth: Any,
        prop_code: str,
        depth_idx: int,
        mapped_unit: str,
        target_unit: str,
        d_factor: float,
        uncertainty_unit: Optional[str],
        raw_data: Dict[str, Any],
    ) -> Tuple[SoilPropertyDepthObservation, bool]:
        if not isinstance(raw_depth, dict):
            raise SchemaNormalizationError(
                message=f"Depth entry at index {depth_idx} for '{prop_code}' must be an object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        label = raw_depth.get("label")
        if not isinstance(label, str) or not label.strip():
            raise SchemaNormalizationError(
                message=f"Depth entry at index {depth_idx} for '{prop_code}' is missing 'label'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        label = label.strip()

        raw_range = raw_depth.get("range")
        if not isinstance(raw_range, dict):
            raise SchemaNormalizationError(
                message=f"Depth '{label}' for '{prop_code}' is missing 'range' metadata.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        top_depth = self._parse_required_finite_float(
            raw_range.get("top_depth"),
            f"{prop_code}.{label}.range.top_depth",
            raw_data,
        )
        bottom_depth = self._parse_required_finite_float(
            raw_range.get("bottom_depth"),
            f"{prop_code}.{label}.range.bottom_depth",
            raw_data,
        )
        unit_depth = raw_range.get("unit_depth", "cm")
        if not isinstance(unit_depth, str) or not unit_depth.strip():
            raise SchemaNormalizationError(
                message=f"Invalid 'unit_depth' for '{prop_code}.{label}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        try:
            depth_interval = SoilDepthInterval(
                label=label,
                top_depth_cm=top_depth,
                bottom_depth_cm=bottom_depth,
                unit_depth=unit_depth.strip(),
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message=f"Invalid depth range for '{prop_code}.{label}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

        raw_vals = raw_depth.get("values")
        if not isinstance(raw_vals, dict):
            raise SchemaNormalizationError(
                message=f"Depth '{label}' for '{prop_code}' is missing 'values' object.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )

        mean_raw = self._parse_optional_finite_float(raw_vals.get("mean"), f"{prop_code}.{label}.values.mean", raw_data)
        q0_05_raw = self._parse_optional_finite_float(raw_vals.get("Q0.05"), f"{prop_code}.{label}.values.Q0.05", raw_data)
        q0_5_raw = self._parse_optional_finite_float(raw_vals.get("Q0.5"), f"{prop_code}.{label}.values.Q0.5", raw_data)
        q0_95_raw = self._parse_optional_finite_float(raw_vals.get("Q0.95"), f"{prop_code}.{label}.values.Q0.95", raw_data)
        uncertainty_raw = self._parse_optional_finite_float(
            raw_vals.get("uncertainty"),
            f"{prop_code}.{label}.values.uncertainty",
            raw_data,
        )

        has_non_null = any(
            val is not None
            for val in (mean_raw, q0_05_raw, q0_5_raw, q0_95_raw, uncertainty_raw)
        )

        try:
            raw_stat_set = SoilStatisticSet(
                mean=mean_raw,
                q0_05=q0_05_raw,
                q0_5=q0_5_raw,
                q0_95=q0_95_raw,
                uncertainty=uncertainty_raw,
            )
            converted_stat_set = SoilStatisticSet(
                mean=self._convert_scaled_value(mean_raw, d_factor),
                q0_05=self._convert_scaled_value(q0_05_raw, d_factor),
                q0_5=self._convert_scaled_value(q0_5_raw, d_factor),
                q0_95=self._convert_scaled_value(q0_95_raw, d_factor),
                uncertainty=self._convert_scaled_value(
                    uncertainty_raw, SOILGRIDS_UNCERTAINTY_SCALE
                ),
            )
            obs = SoilPropertyDepthObservation(
                depth=depth_interval,
                values=converted_stat_set,
                raw_values=raw_stat_set,
                mapped_unit=mapped_unit,
                unit=target_unit,
                conversion_factor=d_factor,
                uncertainty_unit=uncertainty_unit,
            )
        except ValidationError as exc:
            raise SchemaNormalizationError(
                message=f"Soil values for '{prop_code}.{label}' failed schema validation.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
                validation_errors=exc.errors(),
            ) from exc

        return obs, has_non_null

    def _build_depth_summaries(
        self,
        layers: Sequence[SoilPropertyLayer],
        raw_data: Dict[str, Any],
    ) -> List[SoilDepthProfileSummary]:
        depth_order: Dict[str, SoilDepthInterval] = {}
        per_depth_fields: Dict[str, Dict[str, float]] = {}

        for layer in layers:
            spec = _PROPERTY_SPECS.get(layer.property_code)
            if spec is None:
                continue
            for obs in layer.depths:
                label = obs.depth.label
                depth_order.setdefault(label, obs.depth)
                field_map = per_depth_fields.setdefault(label, {})
                if obs.values.mean is not None:
                    field_map[spec.summary_field] = obs.values.mean

        ordered_depths = sorted(
            depth_order.values(),
            key=lambda d: (d.top_depth_cm, d.bottom_depth_cm),
        )

        summaries: List[SoilDepthProfileSummary] = []
        for interval in ordered_depths:
            fields = per_depth_fields.get(interval.label, {})
            try:
                summaries.append(SoilDepthProfileSummary(depth=interval, **fields))
            except ValidationError as exc:
                raise SchemaNormalizationError(
                    message=f"Depth summary for '{interval.label}' failed physical bounds validation.",
                    provider_name=self.provider_name,
                    raw_payload=raw_data,
                    validation_errors=exc.errors(),
                ) from exc

        return summaries

    @staticmethod
    def _convert_scaled_value(raw_value: Optional[float], factor: float) -> Optional[float]:
        if raw_value is None:
            return None
        return round(raw_value / factor, 6)

    def _parse_required_finite_float(
        self,
        value: Any,
        field_name: str,
        raw_data: Dict[str, Any],
    ) -> float:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SchemaNormalizationError(
                message=f"Missing or non-numeric required value for '{field_name}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise SchemaNormalizationError(
                message=f"Non-finite numeric value for '{field_name}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        return numeric

    def _parse_optional_finite_float(
        self,
        value: Any,
        field_name: str,
        raw_data: Dict[str, Any],
    ) -> Optional[float]:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SchemaNormalizationError(
                message=f"Malformed non-numeric value for '{field_name}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise SchemaNormalizationError(
                message=f"Non-finite numeric value for '{field_name}'.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        return numeric

    def _extract_optional_non_negative_float(
        self,
        value: Any,
        field_name: str,
        raw_data: Dict[str, Any],
    ) -> Optional[float]:
        parsed = self._parse_optional_finite_float(value, field_name, raw_data)
        if parsed is not None and parsed < 0.0:
            raise SchemaNormalizationError(
                message=f"Field '{field_name}' must be non-negative, got {parsed}.",
                provider_name=self.provider_name,
                raw_payload=raw_data,
            )
        return parsed
