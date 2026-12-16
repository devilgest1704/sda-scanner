"""Strict UTC timestamp parsing shared by market, BUY and dashboard diagnostics."""
from datetime import datetime, timezone
import math

_MIN_EPOCH_SECONDS = 946684800.0       # 2000-01-01
_MAX_EPOCH_SECONDS = 4102444800.0      # 2100-01-01
_MIN_EPOCH_MILLISECONDS = _MIN_EPOCH_SECONDS * 1000.0
_MAX_EPOCH_MILLISECONDS = _MAX_EPOCH_SECONDS * 1000.0


def parse_utc_timestamp(value, now=None, *, reject_future=True):
    """Parse an aware ISO timestamp or an unambiguous Unix epoch.

    Naive datetimes, booleans, malformed values, non-finite numbers and
    out-of-range/ambiguous epoch values are rejected rather than guessed.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, bool) or value is None:
        return None
    elif isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            return None
        if _MIN_EPOCH_SECONDS <= numeric <= _MAX_EPOCH_SECONDS:
            seconds = numeric
        elif _MIN_EPOCH_MILLISECONDS <= numeric <= _MAX_EPOCH_MILLISECONDS:
            seconds = numeric / 1000.0
        else:
            return None
        try:
            parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            numeric = float(raw)
        except ValueError:
            numeric = None
        if numeric is not None:
            return parse_utc_timestamp(numeric, now=now, reject_future=reject_future)
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        parsed = parsed.astimezone(timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            return None
        if reject_future and (current.astimezone(timezone.utc) - parsed).total_seconds() < 0:
            return None
        return parsed
    except (OverflowError, ValueError):
        return None


def age_seconds(value, now=None):
    """Return a non-negative age, or None for invalid/future timestamps."""
    current = now or datetime.now(timezone.utc)
    parsed = parse_utc_timestamp(value, now=current)
    if parsed is None or not isinstance(current, datetime):
        return None
    if current.tzinfo is None or current.utcoffset() is None:
        return None
    try:
        age = (current.astimezone(timezone.utc) - parsed).total_seconds()
    except (OverflowError, ValueError):
        return None
    return age if math.isfinite(age) and age >= 0 else None
