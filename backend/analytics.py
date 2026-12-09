"""Operational events for the dashboards (#278): how outside services, emails
and the API itself behave. Sent to PostHog only, never kept in our database,
and only when POSTHOG_API_KEY is set.

These aren't security records (those are in audit.py), but they follow the
same rules: each event may carry only the fields listed in FIELDS, with plain
values (posthog_queue.clean_fields), and never an email, address, password, token,
audio, transcript, passage or score. A user, when there is one, is the same
keyed stand-in as in the security events. Recording never slows or fails a
request: it uses the background queue in posthog_queue.py, and any problem is
only logged.
"""

import logging
import threading
import time

import config
import posthog_queue

logger = logging.getLogger("voiceguard.analytics")

# Each event and the only fields it may carry (each field's kind is in
# posthog_queue.FIELD_KINDS).
FIELDS: dict[str, frozenset[str]] = {
    # One call to the speech-to-text service (OpenAI Whisper), with the model
    # used. outcome: ok, unreadable, unavailable or error; purpose: verify or
    # enroll.
    "speech_to_text_call": frozenset({"outcome", "seconds", "format", "purpose", "model"}),
    # One call to the voice model service (Hugging Face Space), with the
    # liveness model that answered. outcome: ok, unreadable (the recording),
    # unavailable, unusable (it answered, from a build we can't use) or
    # error; purpose: verify or enroll.
    "model_service_call": frozenset({"outcome", "seconds", "purpose", "liveness_model"}),
    # A request answered 503, and which part: database, speech_to_text,
    # model_service, model_mismatch (the model service is on a build we
    # can't use), email, budget, config, or paused_<switch> for a pause
    # switch (how many people a pause turned away). path: the route as
    # written in the code, never the address the client sent.
    "service_unavailable": frozenset({"part", "path"}),
    # An email handed to the provider, or not, and how long the provider
    # took. purpose: email_verification, account_exists, password_reset,
    # voice_recovery, voice_replaced or account_deleted; reason (not sent):
    # unreachable, or refused_<status>. Never the address, subject or text.
    "email_sent": frozenset({"purpose", "seconds"}),
    "email_not_sent": frozenset({"purpose", "reason", "seconds"}),
    # Something the team should look at, though requests still work.
    # kind: switch_unreadable (name: the switch), client_address_missing or
    # audit_not_saved (a security event missed our database; name: the
    # event). Each problem at most once per HEALTH_EVERY_SECONDS.
    "health_warning": frozenset({"kind", "name"}),
    # The server started (a deploy, a restart or a free-tier wake-up), with
    # the deployed commit.
    "api_started": frozenset({"version"}),
    # A passage or enrollment sentence that couldn't be used. reason (a
    # voice check): used (a replay looks like this), replaced (a newer one
    # was asked for), used_or_replaced (one of the two, from before they
    # were told apart), expired, not_found or unknown; reason (enrollment):
    # expired_or_used. purpose: verify or enroll.
    "passage_refused": frozenset({"reason", "purpose"}),
    # A sign-in session refused: reason expired, invalid, signed_out (ended by
    # sign-out, a reset or a new Voice ID), account_gone, or outdated (a voice
    # check whose Voice ID was replaced while it ran); path: the route. A
    # request with no session at all isn't one: that's every signed-out
    # visitor. Also a change refused for not coming from our own pages:
    # other_site, or no_origin (the cookie without an Origin); no path, since
    # that check runs before routing.
    "session_refused": frozenset({"reason", "path"}),
}

# Flood caps (from Sumehra's #279). A health warning can come with every
# request (the database is down, say), so each problem goes at most this
# often.
HEALTH_EVERY_SECONDS = 600
# Events anyone can cause in a flood, some before any rate limit (a request
# from another site, a made-up token): each kind (event and reason, or event
# and part) goes at most BURST_LIMIT times a minute, so a flood can't fill
# PostHog's queue and push out the security events, and a flood of one kind
# can't hide the others.
BURST_LIMIT = 60
BURSTY = frozenset({"session_refused", "passage_refused", "service_unavailable"})
_lock = threading.Lock()
_last_warned: dict[tuple, float] = {}
_burst: dict[tuple, tuple[int, int]] = {}  # (event, reason or part) -> (minute, count)


def route_of(request) -> str:
    """The matched route as written in the code, e.g. /api/verify, never the
    address the client sent (which could hold ids, a token or anything).
    "unknown" before routing or for an unknown path."""
    return getattr(request.scope.get("route"), "path", None) or "unknown"


def since(started: float) -> float:
    """Seconds since `started` (a time.monotonic() reading), for an event."""
    return round(time.monotonic() - started, 2)


def _warned_lately(problem: tuple) -> bool:
    # Called with _lock held.
    last = _last_warned.get(problem)
    return last is not None and time.monotonic() - last < HEALTH_EVERY_SECONDS


def _within_burst(kind: tuple) -> bool:
    minute = int(time.monotonic() // 60)
    with _lock:
        seen_minute, count = _burst.get(kind, (minute, 0))
        if seen_minute != minute:
            count = 0
        if count >= BURST_LIMIT:
            return False
        _burst[kind] = (minute, count + 1)
        return True


def recording_details(started: float, extension: str, size: int, embedding) -> dict:
    """What a voice check and an enrollment sample both report about the
    recording (#278): time from upload, format, size and how it sounded.
    `embedding` is the model service's answer, or None if there isn't one."""
    return {
        "seconds": since(started),
        "format": extension,
        "bytes": size,
        "speech_seconds": None if embedding is None else embedding.speech_seconds,
        "clipped_share": None if embedding is None else embedding.clipped_share,
        "liveness_model": None if embedding is None else embedding.liveness_model,
    }


def enabled() -> bool:
    """Whether events are sent at all, for a caller that would otherwise do
    extra work (a database read, say) only to describe one."""
    return bool(config.POSTHOG_API_KEY)


def record(event: str, user_id: str | None = None, **fields) -> None:
    """Send one operational event to PostHog in the background. Never raises
    and never waits."""
    if event not in FIELDS:
        logger.error("analytics_not_recorded where=unknown_event event=%s", event)
        return
    if not enabled():
        return
    try:
        properties = posthog_queue.clean_fields(event, fields, FIELDS[event])
        # Which problem a warning is about (its kind and switch or event),
        # never its error, so the set of problems stays small and known.
        problem = (properties.get("kind"), properties.get("name"))
        if event == "health_warning":
            # Check and mark in one step, so requests reporting the same
            # problem at once send it once. Queued outside the lock (queueing
            # may start the sending thread), and unmarked if the queue was
            # full: a dropped warning mustn't keep the next one quiet.
            with _lock:
                if _warned_lately(problem):
                    return
                before = _last_warned.get(problem)
                marked = _last_warned[problem] = time.monotonic()
            if not posthog_queue.enqueue(event, posthog_queue.hashed(user_id), None, properties):
                with _lock:
                    if _last_warned.get(problem) == marked:
                        if before is None:
                            del _last_warned[problem]
                        else:
                            _last_warned[problem] = before
            return
        # The reason or part has been cleaned to a short word from our own
        # code, so there are only ever a few kinds.
        kind = (event, properties.get("reason") or properties.get("part"))
        if event in BURSTY and not _within_burst(kind):
            return
        posthog_queue.enqueue(event, posthog_queue.hashed(user_id), None, properties)
    except Exception as exc:  # noqa: BLE001  recording must never fail the request
        logger.warning("analytics_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)
