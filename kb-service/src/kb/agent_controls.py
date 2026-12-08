"""Limits on what a compromised agent can do: request rate per agent / per user, and an admin off-switch per agent.

Both are consulted by service.py after the caller is authenticated. Time goes through now() so tests move it.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque

log = logging.getLogger("kb.service")
WINDOW = 60  # seconds of the sliding rate window
DISABLED_TTL = 10  # seconds the disabled list is cached: a toggle reaches every replica within this


def now() -> float:
    return time.time()


class RateLimiter:
    """Sliding one-minute window per key. limit <= 0 = off.
    ponytail: per process (the app runs one worker); move the counters to a shared store when replicas are added."""

    def __init__(self):
        self._hits: dict[tuple, deque] = {}
        self._lock = threading.Lock()

    def check(self, key: tuple, limit: int) -> int:
        """0 = allowed (and counted); otherwise the seconds until a slot frees."""
        if limit <= 0:
            return 0
        t = now()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= t - WINDOW:
                q.popleft()
            if len(q) >= limit:
                return max(1, math.ceil(q[0] + WINDOW - t))
            q.append(t)
            if len(self._hits) > 5000:  # many distinct users: drop the idle keys so memory stays bounded
                for k in [k for k, d in self._hits.items() if not d or d[-1] <= t - WINDOW]:
                    del self._hits[k]
            return 0


class Disabled:
    """The agents an admin switched off, read from the settings store with a short cache.

    If the store cannot be read the last known list stays in force (a secret-scope outage must not take every
    agent down, and must not silently re-enable one either); on a fresh start with the store down it is empty."""

    def __init__(self, store):
        self.store, self._names, self._at = store, frozenset(), -math.inf

    def names(self) -> frozenset:
        t = now()
        if t - self._at >= DISABLED_TTL:
            self._at = t
            try:
                self._names = frozenset(self.store.disabled_agents())
            except Exception as exc:  # any backend failure: keep the last known list, retry after the TTL
                log.warning("disabled-agent list not readable (%s): keeping the last known list", type(exc).__name__)
        return self._names

    def set(self, name: str, off: bool) -> None:
        self.store.set_agent_disabled(name, off)
        self._at = -math.inf  # this process sees the change on its next request
