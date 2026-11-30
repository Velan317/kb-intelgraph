"""Per-tenant token bucket (see ADR-003 for why not a fixed window)."""
import time

TENANT_RATE_PER_MINUTE = 120
TENANT_BURST = 20
SMS_RATE_PER_MINUTE = 30


class TokenBucket:
    def __init__(self, rate_per_minute: int = TENANT_RATE_PER_MINUTE, burst: int = TENANT_BURST, now=time.monotonic):
        self.rate, self.capacity, self.now = rate_per_minute / 60, burst, now
        self.tokens, self.stamp = float(burst), now()

    def allow(self) -> bool:
        t = self.now()
        self.tokens = min(self.capacity, self.tokens + (t - self.stamp) * self.rate)
        self.stamp = t
        if self.tokens < 1:
            return False  # caller answers 429 with Retry-After; nothing is queued
        self.tokens -= 1
        return True
