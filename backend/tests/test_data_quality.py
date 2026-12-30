"""Tests for reusable data-quality, provenance, availability, and freshness metadata."""

from datetime import datetime, timedelta, timezone
import math

import pytest
from pydantic import ValidationError

from app.core.data_quality import (
    assess_source_metadata_quality,
    build_data_quality_metadata,
    evaluate_data_freshness,
)
from app.schemas.common import DataSourceMetadata, DataSourceType
from app.schemas.data_quality import (
    DataAvailabilityStatus,
    DataFreshnessStatus,
    DataQualityMetadata,
)


NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "source_type",
    [
        DataSourceType.OBSERVED,
        DataSourceType.FORECAST,
        DataSourceType.REANALYSIS,
        DataSourceType.MODELLED,
        DataSourceType.DERIVED,
        DataSourceType.USER_PROVIDED,
        DataSourceType.UNAVAILABLE,
        DataSourceType.ESTIMATED,
    ],
)
def test_all_provenance_classifications_supported(source_type: DataSourceType) -> None:
    dq = build_data_quality_metadata(
        source_classification=source_type,
        source_name=f"Source-{source_type.value}",
        retrieved_at=None if source_type == DataSourceType.UNAVAILABLE else NOW,
        reference_time=NOW,
    )
    assert dq.source_classification == source_type
    assert dq.limitations  # Scientific boundary limitation is always populated
    if source_type == DataSourceType.UNAVAILABLE:
        assert dq.availability == DataAvailabilityStatus.UNAVAILABLE
        assert dq.is_verified is False


def test_freshness_lifecycle_states_and_age_seconds() -> None:
    # FRESH (1 hour old)
    fresh_status, age_fresh, warn_fresh = evaluate_data_freshness(
        retrieved_at=NOW - timedelta(hours=1),
        reference_time=NOW,
    )
    assert fresh_status == DataFreshnessStatus.FRESH
    assert age_fresh == 3600.0
    assert warn_fresh == []

    # AGING (2 days old)
    aging_status, age_aging, warn_aging = evaluate_data_freshness(
        retrieved_at=NOW - timedelta(days=2),
        reference_time=NOW,
    )
    assert aging_status == DataFreshnessStatus.AGING
    assert age_aging == 172_800.0
    assert warn_aging

    # STALE (10 days old)
    stale_status, age_stale, warn_stale = evaluate_data_freshness(
        retrieved_at=NOW - timedelta(days=10),
        reference_time=NOW,
    )
    assert stale_status == DataFreshnessStatus.STALE
    assert age_stale == 864_000.0
    assert warn_stale

    # EXPIRED (valid_until in the past)
    exp_status, _, warn_exp = evaluate_data_freshness(
        retrieved_at=NOW - timedelta(hours=4),
        valid_until=NOW - timedelta(hours=1),
        reference_time=NOW,
    )
    assert exp_status == DataFreshnessStatus.EXPIRED
    assert any("expired" in w.lower() for w in warn_exp)

    # STATIC_REFERENCE (FAO-56 tables)
    static_status, static_age, _ = evaluate_data_freshness(
        retrieved_at=datetime(1998, 1, 1, tzinfo=timezone.utc),
        reference_time=NOW,
        is_static_reference=True,
    )
    assert static_status == DataFreshnessStatus.STATIC_REFERENCE
    assert static_age is None

    # UNKNOWN (no timestamp)
    unknown_status, unknown_age, _ = evaluate_data_freshness(
        retrieved_at=None,
        reference_time=NOW,
    )
    assert unknown_status == DataFreshnessStatus.UNKNOWN
    assert unknown_age is None


def test_clock_skew_never_produces_negative_age_and_naive_timestamps_rejected() -> None:
    status, age, warnings = evaluate_data_freshness(
        retrieved_at=NOW + timedelta(seconds=30),
        reference_time=NOW,
    )
    assert status == DataFreshnessStatus.FRESH
    assert age == 0.0
    assert any("clock skew" in w.lower() for w in warnings)

    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_data_freshness(
            retrieved_at=datetime(2026, 12, 30, 12, 0),
            reference_time=NOW,
        )


def test_scientific_integrity_blocks_false_verification_claims() -> None:
    for non_obs in (
        DataSourceType.MODELLED,
        DataSourceType.FORECAST,
        DataSourceType.USER_PROVIDED,
        DataSourceType.ESTIMATED,
        DataSourceType.UNAVAILABLE,
    ):
        with pytest.raises(ValidationError):
            DataQualityMetadata(
                availability=DataAvailabilityStatus.AVAILABLE,
                freshness=DataFreshnessStatus.FRESH,
                source_classification=non_obs,
                source_name="Test",
                retrieved_at=NOW,
                is_verified=True,
            )

    # Evaluator automatically suppresses invalid verification claims with a warning
    assessed = build_data_quality_metadata(
        source_classification=DataSourceType.MODELLED,
        source_name="ISRIC SoilGrids 2.0",
        retrieved_at=NOW,
        reference_time=NOW,
        explicitly_verified=True,
    )
    assert assessed.is_verified is False
    assert any("verification flag suppressed" in w.lower() for w in assessed.quality_warnings)

    # Verified fresh OBSERVED data is permitted
    obs_verified = build_data_quality_metadata(
        source_classification=DataSourceType.OBSERVED,
        source_name="IMD AWS Station",
        retrieved_at=NOW - timedelta(minutes=15),
        reference_time=NOW,
        explicitly_verified=True,
    )
    assert obs_verified.is_verified is True
    assert obs_verified.availability == DataAvailabilityStatus.AVAILABLE


def test_partial_completeness_missing_indicators_and_non_finite_guards() -> None:
    partial = assess_source_metadata_quality(
        DataSourceMetadata(
            source_name="Open-Meteo",
            source_type=DataSourceType.REANALYSIS,
            retrieved_at=NOW - timedelta(hours=2),
            spatial_resolution_m=25000.0,
            confidence_score=None,
        ),
        reference_time=NOW,
        completeness_ratio=0.75,
        missing_indicators=["shortwave_radiation_sum", "elevation_m"],
    )
    assert partial.availability == DataAvailabilityStatus.PARTIAL
    assert partial.completeness_ratio == 0.75
    assert partial.missing_indicators == ["shortwave_radiation_sum", "elevation_m"]
    assert partial.is_verified is False

    for bad_ratio in (math.nan, math.inf, -0.1, 1.1):
        with pytest.raises((ValueError, ValidationError)):
            build_data_quality_metadata(
                source_classification=DataSourceType.OBSERVED,
                source_name="Sensor",
                retrieved_at=NOW,
                reference_time=NOW,
                completeness_ratio=bad_ratio,
            )


def test_expired_availability_requires_expired_freshness() -> None:
    with pytest.raises(ValidationError):
        DataQualityMetadata(
            availability=DataAvailabilityStatus.EXPIRED,
            freshness=DataFreshnessStatus.FRESH,
            source_classification=DataSourceType.OBSERVED,
            source_name="Canal Gauge",
            retrieved_at=NOW,
            is_verified=False,
        )
