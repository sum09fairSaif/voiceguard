"""Operational events for the dashboards (#278): how outside services, emails
and the API itself behave. Sent to PostHog only, never kept in our database,
and only when POSTHOG_API_KEY is set.

These aren't security records (those are in audit.py), but they follow the
same rules: each event may carry only the fields listed in FIELDS, with plain
values (audit.clean_fields), and never an email, address, password, token,
audio, transcript, passage or score. A user, when there is one, is the same
keyed stand-in as in the security events. Recording never slows or fails a
request: it uses audit.py's background queue, and any problem is only logged.
"""

import logging

import audit
import config

logger = logging.getLogger("voiceguard.analytics")

# Each event and the only fields it may carry.
FIELDS: dict[str, frozenset[str]] = {
    # One call to the speech-to-text service (OpenAI Whisper).
    # outcome: ok, unreadable or unavailable; purpose: verify or enroll.
    "speech_to_text_call": frozenset({"outcome", "seconds", "format", "purpose"}),
    # One call to the voice model service (Hugging Face Space).
    # outcome: ok, unreadable (the recording), unavailable or error;
    # purpose: verify or enroll.
    "model_service_call": frozenset({"outcome", "seconds", "purpose"}),
    # A request answered 503 because a part of the system wasn't available.
    # part: speech_to_text, model_service, email, budget or config; route: the
    # path template, never the address with ids in it.
    "service_unavailable": frozenset({"part", "route"}),
    # An email handed to the provider, or not. purpose: confirmation_code,
    # account_exists, reset_link, recovery_code, voiceprint_replaced or
    # account_deleted; reason (not sent): the error's class or not_configured.
    "email_sent": frozenset({"purpose"}),
    "email_not_sent": frozenset({"purpose", "reason"}),
    # Something the team should look at, though requests still work.
    # kind: switch_unreadable, client_address_missing or audit_not_saved;
    # name: the switch, for switch_unreadable.
    "health_warning": frozenset({"kind", "name"}),
    # The server started (a deploy, a restart or a free-tier wake-up), with
    # the deployed commit.
    "api_started": frozenset({"version"}),
    # A passage that couldn't be used: reason expired_or_used.
    "passage_refused": frozenset({"reason", "purpose"}),
    # A request whose session was refused. reason: expired, signed_out,
    # invalid or other_site.
    "session_refused": frozenset({"reason"}),
}


def record(event: str, user_id: str | None = None, **fields) -> None:
    """Send one operational event to PostHog in the background. Never raises."""
    if event not in FIELDS:
        logger.error("analytics_not_recorded where=unknown_event event=%s", event)
        return
    if not config.POSTHOG_API_KEY:
        return
    try:
        audit._enqueue(event, audit.hashed(user_id), None, audit.clean_fields(fields, FIELDS[event]))
    except Exception as exc:  # noqa: BLE001  recording must never fail the request
        logger.warning("analytics_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)
