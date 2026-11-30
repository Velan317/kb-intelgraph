"""Provider callbacks must prove where they came from."""
import hashlib
import hmac
import time

TOLERANCE_SECONDS = 180  # older callbacks are refused: limits replay of a captured request


def verify(key: bytes, body: bytes, signature: str, signed_at: int, now=time.time) -> bool:
    if abs(now() - signed_at) > TOLERANCE_SECONDS:
        return False
    expected = hmac.new(key, str(signed_at).encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)  # X-Orbit-Signature header
