"""Nightly purge (01:15 UTC): delete records past their retention period."""
from datetime import datetime, timedelta

KEEP = {"delivery_log": timedelta(days=35), "message_body": timedelta(hours=72), "dead_letter": timedelta(days=14)}


def expired(kind: str, created: datetime, now: datetime, legal_hold: bool = False) -> bool:
    return not legal_hold and now - created > KEEP[kind]
