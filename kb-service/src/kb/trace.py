"""Per-request trace: an id, stage timings and counts.

Holds stage names and numbers only. Never put page, ticket, code or question text in it: it is logged and returned.
"""
import contextvars
import time
import uuid
from contextlib import contextmanager

_T: contextvars.ContextVar = contextvars.ContextVar("kb_trace", default=None)


def start(request_id: str | None = None) -> dict:
    t = {"id": request_id or uuid.uuid4().hex, "t0": time.monotonic(), "stages": [], "counts": {}}
    _T.set(t)
    return t


def current() -> dict | None:
    return _T.get()


@contextmanager
def stage(name: str):
    """Time one stage of the request. A no-op when no trace was started (tests, scripts)."""
    t, s, err = _T.get(), time.monotonic(), None
    try:
        yield
    except BaseException as e:
        err = type(e).__name__
        raise
    finally:
        if t is not None:
            t["stages"].append({"stage": name, "ms": round((time.monotonic() - s) * 1000)} | ({"error": err} if err else {}))


def count(name: str, n: int = 1) -> None:
    t = _T.get()
    if t is not None:
        t["counts"][name] = t["counts"].get(name, 0) + n
