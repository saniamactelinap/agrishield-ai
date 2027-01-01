"""Bounded HTTP retry policy, exponential backoff with jitter, and Retry-After parsing."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
from typing import Awaitable, Callable, FrozenSet, Optional

from app.core.config import Settings, settings
from app.core.request_context import get_logger


logger = get_logger("agrishield.http_retry")

SleepFn = Callable[[float], Awaitable[None]]
JitterRngFn = Callable[[float, float], float]
NowFn = Callable[[], datetime]

DEFAULT_RETRYABLE_STATUS_CODES: FrozenSet[int] = frozenset({429, 500, 502, 503, 504})
DEFAULT_IDEMPOTENT_METHODS: FrozenSet[str] = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class RetryPolicy:
    """Immutable bounded retry configuration derived from application settings."""

    max_attempts: int = 3
    backoff_base_seconds: float = 0.25
    backoff_max_seconds: float = 4.0
    max_total_seconds: float = 10.0
    jitter_factor: float = 0.2
    retryable_status_codes: FrozenSet[int] = field(default=DEFAULT_RETRYABLE_STATUS_CODES)
    idempotent_methods: FrozenSet[str] = field(default=DEFAULT_IDEMPOTENT_METHODS)

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or self.max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer (>= 1).")
        for field_name, val in (
            ("backoff_base_seconds", self.backoff_base_seconds),
            ("backoff_max_seconds", self.backoff_max_seconds),
            ("max_total_seconds", self.max_total_seconds),
            ("jitter_factor", self.jitter_factor),
        ):
            if isinstance(val, bool) or not math.isfinite(val):
                raise ValueError(f"{field_name} must be finite.")
        if self.backoff_base_seconds < 0.0:
            raise ValueError("backoff_base_seconds cannot be negative.")
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError("backoff_max_seconds cannot be less than backoff_base_seconds.")
        if self.max_total_seconds <= 0.0:
            raise ValueError("max_total_seconds must be strictly positive.")
        if self.jitter_factor < 0.0 or self.jitter_factor > 0.5:
            raise ValueError("jitter_factor must lie within [0.0, 0.5].")

    @classmethod
    def from_settings(cls, app_settings: Optional[Settings] = None) -> "RetryPolicy":
        """Build a RetryPolicy directly from central application Settings."""
        cfg = app_settings or settings
        return cls(
            max_attempts=cfg.HTTP_RETRY_MAX_ATTEMPTS,
            backoff_base_seconds=cfg.HTTP_RETRY_BACKOFF_BASE_SECONDS,
            backoff_max_seconds=cfg.HTTP_RETRY_BACKOFF_MAX_SECONDS,
            max_total_seconds=cfg.HTTP_RETRY_MAX_TOTAL_SECONDS,
            jitter_factor=cfg.HTTP_RETRY_JITTER_FACTOR,
        )

    def is_method_retryable(self, method: str) -> bool:
        """Return True only when the HTTP method is safe/idempotent for automated retry."""
        return method.strip().upper() in self.idempotent_methods

    def is_status_retryable(self, status_code: int) -> bool:
        """Return True for transient server/rate-limit status codes eligible for retry."""
        return status_code in self.retryable_status_codes


def parse_retry_after(
    header_value: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Parse numeric seconds or RFC 7231 HTTP-date ``Retry-After`` into non-negative seconds.

    - Past dates clamp safely to ``0.0`` seconds.
    - Negative numbers, ``NaN``, ``Inf``, and malformed strings return ``None``.
    """
    if header_value is None:
        return None
    cleaned = header_value.strip()
    if not cleaned:
        return None

    # 1. Numeric delay-seconds format (e.g., "45" or "1.5")
    try:
        numeric = float(cleaned)
        if not math.isfinite(numeric) or numeric < 0.0:
            return None
        return numeric
    except ValueError:
        pass

    # 2. HTTP-date format (IMF-fixdate / RFC 850 / asctime)
    try:
        target_dt = parsedate_to_datetime(cleaned)
    except (TypeError, ValueError, IndexError):
        return None

    if target_dt is None:
        return None
    if target_dt.tzinfo is None or target_dt.utcoffset() is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)
    else:
        target_dt = target_dt.astimezone(timezone.utc)

    eval_now = now or datetime.now(timezone.utc)
    if eval_now.tzinfo is None or eval_now.utcoffset() is None:
        eval_now = eval_now.replace(tzinfo=timezone.utc)
    else:
        eval_now = eval_now.astimezone(timezone.utc)

    delta_seconds = (target_dt - eval_now).total_seconds()
    return delta_seconds if delta_seconds > 0.0 else 0.0


def compute_backoff_delay(
    retry_index: int,
    policy: RetryPolicy,
    *,
    remaining_budget_seconds: Optional[float] = None,
    retry_after_seconds: Optional[float] = None,
    jitter_rng: Optional[JitterRngFn] = None,
) -> Optional[float]:
    """Compute bounded wait delay for ``retry_index`` (0-based) or return None if budget exceeded.

    Uses ``min(base * 2^retry_index, backoff_max)`` with bounded symmetric jitter,
    honors valid ``Retry-After`` delays when they fit within ``backoff_max`` and
    ``remaining_budget_seconds``, and fails fast when upstream Retry-After exceeds bounds.
    """
    if retry_index < 0:
        raise ValueError("retry_index must be non-negative.")

    budget = (
        policy.max_total_seconds
        if remaining_budget_seconds is None
        else remaining_budget_seconds
    )

    exponent = min(retry_index, 30)
    base_delay = policy.backoff_base_seconds * (2**exponent)
    capped_delay = min(base_delay, policy.backoff_max_seconds)

    if policy.jitter_factor > 0.0 and capped_delay > 0.0:
        rng = jitter_rng or random.uniform
        delta = capped_delay * policy.jitter_factor
        jitter_offset = rng(-delta, delta)
        jittered = capped_delay + jitter_offset
        delay = min(policy.backoff_max_seconds, max(0.0, jittered))
    else:
        delay = capped_delay

    if retry_after_seconds is not None:
        if not math.isfinite(retry_after_seconds) or retry_after_seconds < 0.0:
            return None
        # Do not violate upstream instruction by retrying sooner, and do not stall past bounds
        if retry_after_seconds > policy.backoff_max_seconds or retry_after_seconds > budget:
            return None
        delay = max(delay, retry_after_seconds)

    if delay > budget:
        return None

    return delay


async def sleep_with_policy(
    delay_seconds: float,
    *,
    sleep_fn: Optional[SleepFn] = None,
) -> None:
    """Await backoff sleep cleanly via injected or default ``asyncio.sleep``."""
    if delay_seconds <= 0.0:
        return
    sleeper = sleep_fn or asyncio.sleep
    await sleeper(delay_seconds)
