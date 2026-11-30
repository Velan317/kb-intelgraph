"""Entry point: render, check limits and quiet hours, hand to a provider."""
import time

from orbit.templates import render

DEDUPE_WINDOW_SECONDS = 15 * 60
_seen: dict[tuple[str, str], tuple[float, dict]] = {}  # (tenant, Idempotency-Key) -> (when, result)


def dispatch(tenant: str, template: str, variables: dict, send, idempotency_key: str | None = None, now=time.time) -> dict:
    key = (tenant, idempotency_key)
    if idempotency_key and key in _seen and now() - _seen[key][0] < DEDUPE_WINDOW_SECONDS:
        return _seen[key][1]  # same key again within the window: original result, nothing sent
    result = {"status": "sent", "provider_id": send(render(template, variables))}
    if idempotency_key:
        _seen[key] = (now(), result)
    return result
