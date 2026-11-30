"""Hold SMS and push during the recipient's night; email and urgent messages pass."""
from datetime import time

QUIET_HOURS_START = time(21, 30)
QUIET_HOURS_END = time(7, 0)


def held(channel: str, local: time, priority: str = "normal") -> bool:
    if channel == "email" or priority == "urgent":
        return False
    return local >= QUIET_HOURS_START or local < QUIET_HOURS_END
