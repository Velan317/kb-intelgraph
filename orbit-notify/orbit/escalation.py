"""Escalation of urgent messages that nobody acknowledged.

An urgent message starts on push. If the recipient has not acknowledged it in time, the next
channel in ESCALATION_CHANNELS is tried. After the last channel the tenant's duty contact is told.
"""
from dataclasses import dataclass

ESCALATION_CHANNELS = ("push", "sms", "voice")  # tried in this order
ESCALATE_AFTER_SECONDS = 240                    # wait for an acknowledgement before the next channel
MAX_ESCALATIONS_PER_HOUR = 3                    # per recipient; further urgent messages stay on push
VOICE_ALLOWED_PRIORITIES = ("urgent",)          # a voice call is never placed for normal messages


@dataclass
class Step:
    channel: str | None      # None = no further channel
    notify_duty_contact: bool


def next_step(current_channel: str, seconds_unacknowledged: int, escalations_this_hour: int,
              priority: str = "urgent") -> Step | None:
    """What to do with an unacknowledged message. None = keep waiting on the current channel."""
    if seconds_unacknowledged < ESCALATE_AFTER_SECONDS:
        return None
    if escalations_this_hour >= MAX_ESCALATIONS_PER_HOUR:
        return None  # recipient already escalated to the limit this hour: do not add more
    position = ESCALATION_CHANNELS.index(current_channel)
    if position == len(ESCALATION_CHANNELS) - 1:
        return Step(channel=None, notify_duty_contact=True)  # every channel tried
    following = ESCALATION_CHANNELS[position + 1]
    if following == "voice" and priority not in VOICE_ALLOWED_PRIORITIES:
        return Step(channel=None, notify_duty_contact=False)
    return Step(channel=following, notify_duty_contact=False)
