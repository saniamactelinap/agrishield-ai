"""Deterministic data-quality, provenance, and freshness evaluators for AgriShield AI."""

from datetime import datetime, timezone
import math
from typing import Iterable, List, Optional

from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.data_quality import (
    DataAvailabilityStatus,
    DataFreshnessStatus,
    DataQualityMetadata,
)


DEFAULT_FRESH_WINDOW_SECONDS: float = 86_400.0  # 24 hours
DEFAULT_AGING_WINDOW_SECONDS: float = 604_800.0  # 7 days

_CLASSIFICATION_DEFAULT_LIMITATIONS: dict[DataSourceType, str] = {
    DataSourceType.OBSERVED: "Point or station observation; spatial representativeness diminishes away from the measurement site.",
    DataSourceType.FORECAST: "Numerical weather prediction; forecast skill degrades with increasing lead time and does not represent measured ground conditions.",
    DataSourceType.REANALYSIS: "Gridded atmospheric reanalysis (model-assimilated historical archive); not a direct in-situ weather station measurement.",
    DataSourceType.MODELLED: "Modelled spatial prediction (e.g., digital soil mapping); not a site-specific laboratory soil sample or real-time sensor reading.",
    DataSourceType.ESTIMATED: "Empirical proxy or assumption-based estimate rather than a direct physical measurement.",
    DataSourceType.DERIVED: "Computed analytically from upstream environmental/agronomic inputs; accuracy depends on underlying input quality.",
    DataSourceType.USER_PROVIDED: "User-declared value; unverified against independent telemetry unless explicitly corroborated.",
    DataSourceType.UNAVAILABLE: "Required input data was unavailable and was neither interpolated nor fabricated.",
}


def _dedupe_text(items: Optional[Iterable[str]]) -> List[str]:
    seen: set[str] = set()
    result: List[str] = []
    for item in items or ():
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def evaluate_data_freshness(
    *,
    retrieved_at: Optional[datetime],
    valid_until: Optional[datetime] = None,
    reference_time: Optional[datetime] = None,
    fresh_within_seconds: float = DEFAULT_FRESH_WINDOW_SECONDS,
    stale_after_seconds: float = DEFAULT_AGING_WINDOW_SECONDS,
    is_static_reference: bool = False,
) -> tuple[DataFreshnessStatus, Optional[float], List[str]]:
    """Evaluate temporal freshness, non-negative age in seconds, and currency warnings."""
    if not math.isfinite(fresh_within_seconds) or fresh_within_seconds < 0.0:
        raise ValueError("fresh_within_seconds must be finite and non-negative")
    if not math.isfinite(stale_after_seconds) or stale_after_seconds < fresh_within_seconds:
        raise ValueError("stale_after_seconds must be finite and >= fresh_within_seconds")

    if is_static_reference:
        return DataFreshnessStatus.STATIC_REFERENCE, None, []

    eval_time = reference_time or datetime.now(timezone.utc)
    if eval_time.tzinfo is None or eval_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")

    warnings: List[str] = []

    if retrieved_at is not None and (retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None):
        raise ValueError("retrieved_at must be timezone-aware")
    if valid_until is not None and (valid_until.tzinfo is None or valid_until.utcoffset() is None):
        raise ValueError("valid_until must be timezone-aware")

    age_seconds: Optional[float] = None
    if retrieved_at is not None:
        delta_s = (eval_time - retrieved_at).total_seconds()
        if delta_s < 0.0:
            age_seconds = 0.0
            warnings.append("Retrieval timestamp is ahead of evaluation timestamp (possible clock skew).")
        else:
            age_seconds = round(delta_s, 3)

    if valid_until is not None and eval_time > valid_until:
        warnings.append(
            f"Data validity window expired at {valid_until.astimezone(timezone.utc).isoformat()}."
        )
        return DataFreshnessStatus.EXPIRED, age_seconds, warnings

    if retrieved_at is None or age_seconds is None:
        return DataFreshnessStatus.UNKNOWN, None, warnings

    if age_seconds <= fresh_within_seconds:
        return DataFreshnessStatus.FRESH, age_seconds, warnings
    if age_seconds <= stale_after_seconds:
        warnings.append("Dataset is aging and may warrant refresh for operational decisions.")
        return DataFreshnessStatus.AGING, age_seconds, warnings

    warnings.append("Dataset age exceeds staleness threshold; refresh recommended.")
    return DataFreshnessStatus.STALE, age_seconds, warnings


def build_data_quality_metadata(
    *,
    source_classification: DataSourceType,
    source_name: str,
    retrieved_at: Optional[datetime] = None,
    valid_until: Optional[datetime] = None,
    reference_time: Optional[datetime] = None,
    fresh_within_seconds: float = DEFAULT_FRESH_WINDOW_SECONDS,
    stale_after_seconds: float = DEFAULT_AGING_WINDOW_SECONDS,
    is_static_reference: bool = False,
    available: bool = True,
    completeness_ratio: Optional[float] = None,
    missing_indicators: Optional[Iterable[str]] = None,
    quality_warnings: Optional[Iterable[str]] = None,
    limitations: Optional[Iterable[str]] = None,
    explicitly_verified: bool = False,
) -> DataQualityMetadata:
    """Construct validated DataQualityMetadata without fabricating missing or verified claims."""
    if completeness_ratio is not None:
        if not math.isfinite(completeness_ratio) or completeness_ratio < 0.0 or completeness_ratio > 1.0:
            raise ValueError("completeness_ratio must be finite and within [0.0, 1.0]")

    missing_list = _dedupe_text(missing_indicators)
    freshness, age_seconds, freshness_warnings = evaluate_data_freshness(
        retrieved_at=retrieved_at,
        valid_until=valid_until,
        reference_time=reference_time,
        fresh_within_seconds=fresh_within_seconds,
        stale_after_seconds=stale_after_seconds,
        is_static_reference=is_static_reference,
    )

    if source_classification == DataSourceType.UNAVAILABLE or not available or completeness_ratio == 0.0:
        availability = DataAvailabilityStatus.UNAVAILABLE
    elif freshness == DataFreshnessStatus.EXPIRED:
        availability = DataAvailabilityStatus.EXPIRED
    elif missing_list or (completeness_ratio is not None and completeness_ratio < 1.0):
        availability = DataAvailabilityStatus.PARTIAL
    else:
        availability = DataAvailabilityStatus.AVAILABLE

    can_be_verified = (
        explicitly_verified
        and availability in (DataAvailabilityStatus.AVAILABLE, DataAvailabilityStatus.PARTIAL)
        and freshness != DataFreshnessStatus.EXPIRED
        and source_classification in (DataSourceType.OBSERVED, DataSourceType.DERIVED)
    )

    combined_warnings = _dedupe_text([*freshness_warnings, *(quality_warnings or ())])
    if explicitly_verified and not can_be_verified:
        combined_warnings.append(
            f"Verification flag suppressed because {source_classification.value} / "
            f"{availability.value} data cannot be certified as verified observation."
        )

    default_limitation = _CLASSIFICATION_DEFAULT_LIMITATIONS.get(source_classification)
    combined_limitations = _dedupe_text(
        ([default_limitation] if default_limitation else []) + list(limitations or ())
    )

    return DataQualityMetadata(
        availability=availability,
        freshness=freshness,
        source_classification=source_classification,
        source_name=source_name,
        retrieved_at=retrieved_at,
        valid_until=valid_until,
        age_seconds=age_seconds,
        is_verified=can_be_verified,
        completeness_ratio=completeness_ratio,
        missing_indicators=missing_list,
        quality_warnings=combined_warnings,
        limitations=combined_limitations,
    )


def assess_source_metadata_quality(
    source: DataSourceMetadata,
    *,
    valid_until: Optional[datetime] = None,
    reference_time: Optional[datetime] = None,
    completeness_ratio: Optional[float] = None,
    missing_indicators: Optional[Iterable[str]] = None,
    quality_warnings: Optional[Iterable[str]] = None,
    limitations: Optional[Iterable[str]] = None,
    is_static_reference: bool = False,
) -> DataQualityMetadata:
    """Assess quality and freshness directly from an existing ``DataSourceMetadata`` record."""
    return build_data_quality_metadata(
        source_classification=source.source_type,
        source_name=source.source_name,
        retrieved_at=source.retrieved_at,
        valid_until=valid_until,
        reference_time=reference_time,
        is_static_reference=is_static_reference,
        completeness_ratio=completeness_ratio,
        missing_indicators=missing_indicators,
        quality_warnings=quality_warnings,
        limitations=limitations,
        explicitly_verified=False,
    )
