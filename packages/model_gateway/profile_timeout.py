"""One physical model attempt, independent of retries and fallback count."""

from decimal import Decimal

# The persisted NUMERIC(8, 3) stores milliseconds. Existing long-running
# summary profiles include 300.001 s, so keep headroom above five minutes.
MIN_PROFILE_TIMEOUT = Decimal("0.001")
MAX_PROFILE_TIMEOUT = Decimal("600")


def model_timeout_seconds(value: object) -> Decimal:
    """Reject invalid bounds without rounding or rewriting a published value."""
    if isinstance(value, (Decimal, int, float, str)) and not isinstance(value, bool):
        try:
            seconds = value if isinstance(value, Decimal) else Decimal(str(value))
            if seconds.is_finite() and MIN_PROFILE_TIMEOUT <= seconds <= MAX_PROFILE_TIMEOUT:
                return seconds
        except (ArithmeticError, ValueError):
            pass
    raise ValueError("Model timeout is outside the supported range.")
