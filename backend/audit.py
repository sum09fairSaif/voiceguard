"""A record of security events: sign-ups, sign-ins, lockouts, enrollment,
voice-check decisions, password resets, sign-outs, rate-limit hits and pause
switch changes.

Kept in our own `audit_events` collection for AUDIT_RETENTION_DAYS, and, if
POSTHOG_API_KEY is set, also sent to PostHog for dashboards and spike alerts.

Only a fixed set of fields can be recorded: the event's name, a keyed hash of
the user id and a short reason word. No email, IP address, token, password,
audio, passage or score can be passed in. Recording never fails a request: a
problem is logged as `audit_not_recorded` and the request carries on.

Operational events (#278), recorded with measure(), say how the outside
services, emails and voice checks behave: outcomes, timings, outages and
health warnings. They go to PostHog only: they aren't security events, so
they're never saved in `audit_events` or shown to users. A voice check's
security event also carries extra detail to PostHog only (track()'s
`details`). Both take only the fields listed in FIELD_KINDS, each a yes/no,
a number or a short code word, so an email, address, token, transcript or
score can't be passed in.
"""

import hashlib
import hmac
import logging
import math
import queue
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pymongo
from pymongo.collection import Collection

import config
from db import get_audit_events_collection

logger = logging.getLogger("voiceguard.audit")

EVENTS = frozenset(
    {
        "signup",
        "login_succeeded",
        "login_failed",
        "login_locked",
        "logout",
        "email_verified",
        "enroll_sample_accepted",
        "enroll_sample_refused",
        "enrolled",
        "voice_check_approved",
        "voice_check_rejected",
        "voice_check_incomplete",
        "voice_checks_paused",
        # A reset link asked for (with the account's stand-in only when the
        # address has one), and a new password set with one (#109).
        "password_reset_requested",
        "password_reset",
        # Recording a new Voice ID after the voice check kept failing (#20).
        "recovery_code_sent",
        "recovery_confirmed",
        "voiceprint_replaced",
        # An account deleted by its owner, from Settings (#253). Kept, like
        # every event, until it expires; never shown (the account is gone).
        "account_deleted",
        # A 429 from any limit, with the limit's action word as the reason and
        # the account's stand-in only when the limit counts by account (#251).
        "rate_limited",
        # A pause switch flipped (scripts/switch.py), with the switch's name as
        # the reason. Who and why stay in the `switches` collection.
        "switch_paused",
        "switch_resumed",
    }
)

# Operational events (#278), PostHog only (see measure()), and the fields
# each may carry. Each field's kind is checked when it's recorded (see
# FIELD_KINDS).
MEASURES = {
    # Once when the API starts, with the deployed commit ("local" off Render).
    "api_started": {"version"},
    # One per paid speech-to-text call and per model-service call, for a
    # voice check ("verify") or an enrollment sample ("enroll"): ok,
    # unreadable (the recording, not the service) or unavailable.
    "speech_to_text_call": {"purpose", "outcome", "duration_ms", "model", "format"},
    "model_service_call": {"purpose", "outcome", "duration_ms", "liveness_model"},
    # A 503 the user saw, and which part was down: speech_to_text,
    # voice_model, email, transcription_budget, not_configured or database.
    "service_unavailable": {"part", "path"},
    # Every email: what it was for, and, when it didn't go, why.
    "email_sent": {"purpose"},
    "email_not_sent": {"purpose", "reason"},
    # Health warnings, each at most once per HEALTH_EVERY_SECONDS.
    "switch_unreadable": {"switch", "error"},
    "client_address_missing": {"header_source"},
    "audit_not_recorded": {"where", "error", "event"},
    # A voice check refused before it ran, and why: expired, used, replaced
    # (a newer passage was asked for), not_found or unknown (challenges.py).
    "passage_refused": {"reason"},
    # A signed-in request refused, and why: expired, invalid, ended (signed
    # out, or a reset or new Voice ID ended it), account_gone, outdated (a
    # voice check against a Voice ID replaced while it ran) or other_site (a
    # change asked for from a page that isn't ours).
    "session_refused": {"reason", "path"},
}
# The extra detail a voice check's security event sends to PostHog (track()'s
# `details`). Never a score: only whether each check passed.
VOICE_CHECK_DETAILS = frozenset(
    {
        "duration_ms",
        "words_passed",
        "voice_passed",
        "liveness_passed",
        "attempts_left",
        "paused",
        "recording_kb",
        "format",
        "speech_seconds",
        "clipped_share",
        "liveness_model",
    }
)
# What kind of value each field holds: a yes/no ("flag"), a whole number of
# 0 or more ("count"), a number ("measure"), or a short code word ("word":
# letters, digits and _ . / : -, so an email address with its @, a sentence
# or a transcript can't pass as one).
FIELD_KINDS = {
    "version": "word",
    "purpose": "word",
    "outcome": "word",
    "duration_ms": "count",
    "model": "word",
    "format": "word",
    "liveness_model": "word",
    "part": "word",
    "path": "word",
    "reason": "word",
    "switch": "word",
    "error": "word",
    "header_source": "word",
    "where": "word",
    "event": "word",
    "words_passed": "flag",
    "voice_passed": "flag",
    "liveness_passed": "flag",
    "attempts_left": "count",
    "paused": "flag",
    "recording_kb": "count",
    "speech_seconds": "measure",
    "clipped_share": "measure",
}
_WORD = re.compile(r"[A-Za-z0-9_./:-]{1,64}")
# A health warning can come with every request (the database is down, say),
# so each one, per problem (which switch, address source or unsaved event),
# goes at most this often.
HEALTH_EVERY_SECONDS = 600
HEALTH_WARNINGS = frozenset({"switch_unreadable", "client_address_missing", "audit_not_recorded"})
_last_warned: dict[tuple, float] = {}
_last_warned_lock = threading.Lock()
# Events anyone can cause in a flood, some before any rate limit applies (a
# request from another site, a made-up token): each kind goes at most
# BURST_LIMIT times a minute, so a flood can't fill the PostHog queue and
# push out the security events.
BURST_LIMIT = 60
BURSTY = frozenset({"session_refused", "passage_refused", "service_unavailable"})
_burst: dict[str, tuple[int, int]] = {}  # event -> (minute, count)

# What a user sees of their own record (GET /api/activity): each event's name
# and time, never its reason (for a voice check, that says which check
# failed, which #112 keeps hidden), and not each enrollment sample.
SHOWN_TO_USER = frozenset(
    {
        "signup",
        "email_verified",
        "login_succeeded",
        "login_failed",
        "login_locked",
        "logout",
        "enrolled",
        "voice_check_approved",
        "voice_check_rejected",
        "voice_check_incomplete",
        "voice_checks_paused",
        # A reset the user didn't ask for is what this screen is for.
        "password_reset_requested",
        "password_reset",
        # Likewise a Voice ID replaced, or the code that allows it sent (#20).
        "recovery_code_sent",
        "voiceprint_replaced",
    }
)
# The most a user is shown at once, newest first.
ACTIVITY_LIMIT = 50

# The database write happens inside the request, so it gets a short deadline:
# a slow database delays a request by at most this, then the event is dropped.
WRITE_SECONDS = 1.0

# PostHog calls run on one background thread, off the request's thread, so a
# slow or unreachable PostHog never slows or fails a request. Events wait in a
# queue of at most QUEUE_LIMIT; past that (a flood faster than PostHog takes
# them) new events are dropped with a log line instead of filling memory. They
# are still in our own collection.
QUEUE_LIMIT = 1000
_queue: queue.Queue = queue.Queue(maxsize=QUEUE_LIMIT)
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
_dropped = 0
# Every event that didn't reach PostHog: a failed send, or no room in the
# queue. Only ever goes up; a script compares it before and after (#251).
_not_delivered = 0
_not_delivered_lock = threading.Lock()
# One connection pool for every send, instead of a new connection each time.
_http = httpx.Client(timeout=2.0)


def _collection() -> Collection:
    # Replaced in tests.
    return get_audit_events_collection()


def _hash_key() -> bytes:
    # Derived from the server's JWT_SECRET, so no new setting is needed. A plain
    # hash of an id could be reversed: ids are predictable (a timestamp, a
    # per-process value and a counter), so anyone who saw one real id could
    # hash the ids around it. Without the server's secret, they can't.
    # Rotating JWT_SECRET starts a new set of stand-ins.
    return hmac.new(config.JWT_SECRET.encode("utf-8"), b"voiceguard-audit-user-id", hashlib.sha256).digest()


def hashed(user_id: str | None) -> str | None:
    """A stable stand-in for a user id: enough to link one person's events,
    nothing that leads back to the account without the server's secret."""
    if not user_id:
        return None
    return hmac.new(_hash_key(), str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _send_to_posthog(event: str, user: str | None, properties: dict) -> None:
    try:
        _http.post(
            f"{config.POSTHOG_HOST.rstrip('/')}/capture/",
            json={
                "api_key": config.POSTHOG_API_KEY,
                "event": event,
                "distinct_id": user or "anonymous",
                "properties": {**properties, "source": "backend"},
            },
        ).raise_for_status()
    except Exception as exc:  # noqa: BLE001  any PostHog trouble is only logged
        _count_not_delivered()
        logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)


def _count_not_delivered() -> None:
    global _not_delivered
    with _not_delivered_lock:
        _not_delivered += 1


def not_delivered() -> int:
    """How many events have failed to reach PostHog since the process
    started. For a short-lived script: compare before and after, once
    flush() has returned."""
    with _not_delivered_lock:
        return _not_delivered


def _send_queued() -> None:
    while True:
        item = _queue.get()
        try:
            _send_to_posthog(*item)
        finally:
            _queue.task_done()


def _enqueue(event: str, user: str | None, properties: dict) -> bool:
    """Queue one event for PostHog. False if the queue was full and it was
    dropped."""
    global _worker, _dropped
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_send_queued, name="posthog", daemon=True)
            _worker.start()
    try:
        _queue.put_nowait((event, user, properties))
        return True
    except queue.Full:
        _dropped += 1
        _count_not_delivered()
        # The first drop, then every 100th, so a flood doesn't flood the log too.
        if _dropped % 100 == 1:
            logger.warning("audit_not_recorded where=posthog_queue_full event=%s dropped=%d", event, _dropped)
        return False


def flush(seconds: float = 3.0) -> bool:
    """Wait up to `seconds` for queued PostHog events to be tried, for a
    short-lived script that would otherwise exit before the background thread
    sends them. True if the queue emptied in time. An emptied queue doesn't
    mean every send worked: check not_delivered() for that."""
    deadline = time.monotonic() + seconds
    while _queue.unfinished_tasks:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def recent_events(user_id: str, limit: int = ACTIVITY_LIMIT) -> list[dict]:
    """A user's own security events, newest first, as {"event", "at"} only.
    Includes wrong passwords typed for their account by anyone, so they can
    spot someone trying it. Raises on a database error (answered 503)."""
    since = datetime.now(UTC) - timedelta(days=config.AUDIT_RETENTION_DAYS)
    cursor = (
        _collection()
        .find(
            # MongoDB deletes expired events within a minute or so; the time
            # filter keeps one that's waiting from showing.
            {"user": hashed(user_id), "event": {"$in": sorted(SHOWN_TO_USER)}, "at": {"$gte": since}},
            {"_id": 0, "event": 1, "at": 1},
        )
        .sort("at", pymongo.DESCENDING)
        .limit(limit)
    )
    return list(cursor)


def track(event: str, user_id: str | None = None, reason: str | None = None, details: dict | None = None) -> bool:
    """Record one security event. Never raises. True if it was saved in our
    own collection (routes ignore this; a script can say so when it wasn't).
    PostHog is tried separately, in the background: see not_delivered().
    `details`, for a voice check's events only, goes to PostHog only (see
    VOICE_CHECK_DETAILS); our own record keeps its fixed fields."""
    if event not in EVENTS:
        logger.error("audit_not_recorded where=unknown_event event=%s", event)
        return False
    now = datetime.now(UTC)
    user = hashed(user_id)
    try:
        # The collection is fetched inside the deadline too: the first time,
        # that connects and makes its indexes, which would otherwise wait the
        # client's full server-selection time with the database down.
        with pymongo.timeout(WRITE_SECONDS):
            _collection().insert_one(
                {
                    "at": now,
                    "event": event,
                    "user": user,
                    "reason": reason,
                    "expires_at": now + timedelta(days=config.AUDIT_RETENTION_DAYS),
                }
            )
        saved = True
    except Exception as exc:  # noqa: BLE001  recording must never fail the request
        logger.warning("audit_not_recorded where=database event=%s reason=%s", event, type(exc).__name__)
        saved = False
        # PostHog may still work when our database doesn't: that's when the
        # dashboard most needs to know.
        measure("audit_not_recorded", where="database", error=type(exc).__name__, event=event)
    if config.POSTHOG_API_KEY:
        try:
            properties = {"reason": reason}
            if details and event.startswith("voice_check_"):
                properties.update(_checked(event, details, VOICE_CHECK_DETAILS))
            _enqueue(event, user, properties)
        except Exception as exc:  # noqa: BLE001
            _count_not_delivered()
            logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)
    return saved


def measure(event: str, user_id: str | None = None, /, **fields) -> None:
    """Record one operational event (#278): PostHog only, in the background,
    never in our own collection. Never raises and never waits. Only the
    fields MEASURES lists for the event are sent, each of its kind (see
    FIELD_KINDS); anything else is dropped with a log line. Nothing is sent
    without a PostHog key. A health warning goes at most once per
    HEALTH_EVERY_SECONDS for each kind of problem."""
    try:
        if event not in MEASURES:
            logger.error("audit_not_recorded where=unknown_event event=%s", event)
            return
        if not config.POSTHOG_API_KEY:
            return
        properties = _checked(event, fields, MEASURES[event])
        # Which problem a health warning is about (the switch, the address
        # source, the unsaved event), not its error's name, so the number of
        # kinds stays small and known.
        warning = (event, properties.get("switch") or properties.get("header_source") or properties.get("event"))
        if event in HEALTH_WARNINGS and _warned_lately(warning):
            return
        # Per event, not per reason or path: a flood could vary either.
        if event in BURSTY and not _within_burst(event):
            return
        queued = _enqueue(event, hashed(user_id), properties)
        # Only once it's really queued: a warning dropped from a full queue
        # mustn't keep the next one quiet for 10 minutes, and a dropped event
        # mustn't use up one of the minute's allowance.
        if queued and event in HEALTH_WARNINGS:
            _mark_warned(warning)
        if not queued and event in BURSTY:
            _give_back_burst(event)
    except Exception as exc:  # noqa: BLE001  recording must never fail the request
        _count_not_delivered()
        logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)


def _checked(event: str, fields: dict, allowed: frozenset | set) -> dict:
    """The fields that are allowed for `event` and hold the right kind of
    value. One that isn't is dropped and logged by name only: its value could
    be the very thing that mustn't leave the server."""
    kept = {}
    for name, value in fields.items():
        if name in allowed and _right_kind(FIELD_KINDS.get(name), value):
            kept[name] = round(value, 3) if isinstance(value, float) else value
        else:
            logger.error("analytics_field_dropped event=%s field=%s", event, name)
    return kept


def _right_kind(kind: str | None, value: object) -> bool:
    if value is None:
        return True  # not known, e.g. no liveness check without a Voice ID
    if kind == "flag":
        return isinstance(value, bool)
    # bool counts as an int in Python, but true/false isn't a number.
    if kind == "count":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if kind == "measure":
        # NaN and infinity aren't valid JSON: PostHog would refuse the event.
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if kind == "word":
        return isinstance(value, str) and _WORD.fullmatch(value) is not None
    return False


def route_of(scope: dict) -> str:
    """The route a request matched, as written in the code ("/api/verify"),
    never the path the client sent, which could hold anything, a token
    included. "unmatched" before routing or for an unknown path."""
    return getattr(scope.get("route"), "path", None) or "unmatched"


def _within_burst(event: str) -> bool:
    minute = int(time.monotonic() // 60)
    with _last_warned_lock:
        seen_minute, count = _burst.get(event, (minute, 0))
        if seen_minute != minute:
            count = 0
        if count >= BURST_LIMIT:
            return False
        _burst[event] = (minute, count + 1)
        return True


def _give_back_burst(event: str) -> None:
    """Return the slot _within_burst() took for an event that wasn't queued
    after all. Only within the same minute: a new minute starts afresh."""
    minute = int(time.monotonic() // 60)
    with _last_warned_lock:
        seen_minute, count = _burst.get(event, (minute, 0))
        if seen_minute == minute and count > 0:
            _burst[event] = (minute, count - 1)


def _warned_lately(key: tuple) -> bool:
    with _last_warned_lock:
        last = _last_warned.get(key)
    return last is not None and time.monotonic() - last < HEALTH_EVERY_SECONDS


def _mark_warned(key: tuple) -> None:
    with _last_warned_lock:
        _last_warned[key] = time.monotonic()
