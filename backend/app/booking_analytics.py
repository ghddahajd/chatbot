"""Analytics for the no-phone booking conversation."""

import logging
from statistics import median

from .models import MessageRole, SessionStatus

CHAT_BOOKING_STEPS = {
    step: f"chat_booking_{step}" for step in (
        "shown", "clicked", "accepted", "delivered", "claimed", "answered",
        "opened", "returned", "continued",
    )
}
RESPONSE_TIME_EVENTS = (CHAT_BOOKING_STEPS["accepted"], CHAT_BOOKING_STEPS["answered"])
logger = logging.getLogger(__name__)


async def track_step(analytics, session, step, *, metadata=None):
    if analytics is None:
        return
    try:
        await analytics.track_event(
            company_id=session.company_id, session_id=session.session_id,
            event_type=CHAT_BOOKING_STEPS[step], metadata=metadata,
        )
    except OSError as error:
        logger.warning("chat_booking analytics write failed step=%s error=%s", step, type(error).__name__)


async def track_continuation(analytics, session, text):
    if not session.chat_booking or session.status != SessionStatus.HUMAN_ACTIVE or not text.strip():
        return
    operator_replied = False
    for message in session.messages[:-1]:
        if message.role == MessageRole.OPERATOR:
            operator_replied = True
        elif operator_replied and message.role == MessageRole.USER and message.text.strip():
            return
    if operator_replied:
        await track_step(analytics, session, "continued")


def hours_bucket(after_hours):
    if after_hours is True:
        return "after_hours"
    if after_hours is False:
        return "working_hours"
    return None


def response_minutes(rows):
    """Match the first acceptance and first answer for each clinic and session."""
    accepted = {}
    answered = {}
    for company_id, session_id, event_type, occurred_at, bucket in rows:
        key = (company_id, session_id)
        if event_type == RESPONSE_TIME_EVENTS[0]:
            if key not in accepted or occurred_at < accepted[key][0]:
                accepted[key] = (occurred_at, bucket)
        elif key not in answered or occurred_at < answered[key]:
            answered[key] = occurred_at

    samples = {"working_hours": [], "after_hours": []}
    for key, (start, bucket) in accepted.items():
        reply = answered.get(key)
        if bucket in samples and reply is not None and reply >= start:
            samples[bucket].append((reply - start).total_seconds() / 60)
    return {bucket: round(median(values), 1) if values else None for bucket, values in samples.items()}
