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
    # part: database, speech_to_text, model_service, email, budget or config;
    # route: the path template, never the address with ids in it. (A pause
    # switch's 503 isn't one: switch_paused is already a security event.)
    "service_unavailable": frozenset({"part", "route"}),
    # An email handed to the provider, or not. purpose: email_verification,
    # account_exists, password_reset, voice_recovery, voice_replaced or
    # account_deleted; reason (not sent): unreachable, or refused_<status>.
    # Never the address, subject or text.
    "email_sent": frozenset({"purpose"}),
    "email_not_sent": frozenset({"purpose", "reason"}),
    # Something the team should look at, though requests still work.
    # kind: switch_unreadable (name: the switch), client_address_missing (once
    # per server start) or audit_not_saved (a security event missed our
    # database; name: the event).
    "health_warning": frozenset({"kind", "name"}),
    # The server started (a deploy, a restart or a free-tier wake-up), with
    # the deployed commit.
    "api_started": frozenset({"version"}),
    # A passage or enrollment sentence that couldn't be used: reason
    # expired_or_used; purpose: verify or enroll.
    "passage_refused": frozenset({"reason", "purpose"}),
    # A sign-in session refused: reason expired, invalid, signed_out (ended by
    # sign-out, a reset or a new Voice ID) or account_gone. A request with no
    # session at all isn't one: that's every signed-out visitor. Also a
    # request that changes something refused for not coming from our own
    # pages: reason other_site, or no_origin (the cookie without an Origin).
    "session_refused": frozenset({"reason"}),
}


def route_of(request) -> str:
    """The matched route's path template, e.g. /api/verify, never the
    address itself (which could hold ids or a query string)."""
    return getattr(request.scope.get("route"), "path", None) or "unknown"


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
