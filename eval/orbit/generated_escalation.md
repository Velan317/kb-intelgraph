# Escalation of Unacknowledged Urgent Messages (generated from code)

_Generated from code on request. Source: `orbit/escalation.py` [S1]. Every line below was checked against it._

## Escalation of Unacknowledged Urgent Messages
- Urgent messages that remain unacknowledged escalate through a fixed sequence of channels: `push`, `sms`, `voice` [S1].
- Escalation to the next channel occurs only after 240 seconds of no acknowledgment [S1].
- A recipient may receive at most 3 escalations per hour; further urgent messages are blocked from escalating beyond `push` [S1].
- A voice call is only initiated if the message priority is exactly "urgent"; normal messages never trigger a voice call [S1].
- After all channels (`push` → `sms` → `voice`) have been tried, the tenant’s duty contact is notified, and no further escalation occurs [S1].
- If the next channel in sequence is `voice` but the message priority is not `"urgent"`, escalation stops and the duty contact is not notified [S1].
- If the message has not been unacknowledged for 240 seconds, or if the hourly escalation limit is reached, no action is taken and the message remains on the current channel [S1].

