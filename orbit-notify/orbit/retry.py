"""Retry schedule for temporary provider failures."""
RETRY_MAX_ATTEMPTS = 5
RETRY_BASE_DELAY_SECONDS = 30
RETRY_MAX_DELAY_SECONDS = 480


def delay_before_attempt(attempt: int) -> int | None:
    """Seconds to wait before attempt N (2 = first retry). None = give up, dead-letter."""
    if attempt > RETRY_MAX_ATTEMPTS:
        return None
    return min(RETRY_MAX_DELAY_SECONDS, RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 2))
