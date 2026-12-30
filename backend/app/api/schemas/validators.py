"""Shared reusable Pydantic validator helpers for AgriShield AI API query schemas."""

import math
from typing import Any, Optional


def reject_bool_input(value: Any, field_name: Optional[str] = None) -> Any:
    """Reject Python booleans passed into integer or floating-point API parameters."""
    if isinstance(value, bool):
        label = field_name or "Numeric parameter"
        raise ValueError(f"{label} must be numeric, not boolean.")
    return value


def require_finite_float(value: Optional[float], field_name: str) -> Optional[float]:
    """Reject NaN, +Inf, and -Inf values on floating-point API parameters."""
    if value is not None and not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite numeric value.")
    return value


def strip_non_blank_str(value: Optional[str], field_name: str) -> Optional[str]:
    """Strip surrounding whitespace and reject blank strings when optional text is supplied."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned
