"""A record of security events: sign-ups, sign-ins, lockouts, enrollment,
voice-check decisions, password resets, sign-outs, rate-limit hits and pause
switch changes.

Kept in our own `audit_events` collection for AUDIT_RETENTION_DAYS, and, if
POSTHOG_API_KEY is set, also sent to PostHog for dashboards and spike alerts.

Only a fixed set of fields can be recorded: the event's name, a keyed hash of
the user id and a short reason word. No email, IP address, token, password,
audio, passage or score can be passed in. Recording never fails a request: a
problem is logged as `audit_not_recorded` and the request carries on.

Some events also carry details for the dashboards (#278), such as how long a
voice check took and which of its checks passed. Those go to PostHog only,
never into `audit_events`, and only the fields listed in DETAILS, with plain
values (see clean_fields), are sent.
"""

import hashlib
import hmac
import logging
import queue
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

# Extra fields an event may carry to PostHog (never to `audit_events`), #278.
# Anything not listed here is dropped before sending. Never a score: a voice
# check says which checks passed, not by how much.
_VOICE_CHECK_DETAILS = frozenset(
    {
        "seconds",  # server time from upload to decision
        "words_passed",
        "voice_passed",  # None when the account has no Voice ID yet
        "liveness_passed",  # likewise
        "attempts_left",
        "paused",  # this rejection paused voice checks
        "format",  # file type, e.g. webm
        "bytes",
        "speech_seconds",  # seconds loud enough to be voice (model service)
        "clipped_share",  # share of samples cut off at full volume, 0 to 1
    }
)
DETAILS: dict[str, frozenset[str]] = {
    "voice_check_approved": _VOICE_CHECK_DETAILS,
    "voice_check_rejected": _VOICE_CHECK_DETAILS,
    "voice_check_incomplete": _VOICE_CHECK_DETAILS,
}

# The longest text value sent: a word like "webm" or "unavailable", never
# free text.
MAX_TEXT = 40


def clean_fields(fields: dict | None, allowed: frozenset[str]) -> dict:
    """Only the allowed names, and only plain values: True/False, a number, a
    short word or None. Anything else is dropped, so nothing unexpected (a
    dict, a long string, an object) can reach PostHog by mistake."""
    kept = {}
    for name, value in (fields or {}).items():
        if name not in allowed:
            continue
        plain = value is None or isinstance(value, bool | int | float)
        short_word = isinstance(value, str) and len(value) <= MAX_TEXT
        if plain or short_word:
            kept[name] = value
    return kept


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


def _send_to_posthog(event: str, user: str | None, reason: str | None, extra: dict | None = None) -> None:
    # `extra` has already been through clean_fields; it can't replace the
    # source.
    properties = {"reason": reason, **(extra or {}), "source": "backend"}
    try:
        _http.post(
            f"{config.POSTHOG_HOST.rstrip('/')}/capture/",
            json={
                "api_key": config.POSTHOG_API_KEY,
                "event": event,
                "distinct_id": user or "anonymous",
                "properties": properties,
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


def _enqueue(event: str, user: str | None, reason: str | None, extra: dict | None = None) -> None:
    global _worker, _dropped
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_send_queued, name="posthog", daemon=True)
            _worker.start()
    try:
        _queue.put_nowait((event, user, reason, extra))
    except queue.Full:
        _dropped += 1
        _count_not_delivered()
        # The first drop, then every 100th, so a flood doesn't flood the log too.
        if _dropped % 100 == 1:
            logger.warning("audit_not_recorded where=posthog_queue_full event=%s dropped=%d", event, _dropped)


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
    `details` go to PostHog only, filtered by DETAILS."""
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
        # Imported here: analytics builds on this module.
        import analytics

        analytics.record("health_warning", kind="audit_not_saved", name=event)
    if config.POSTHOG_API_KEY:
        try:
            _enqueue(event, user, reason, clean_fields(details, DETAILS.get(event, frozenset())))
        except Exception as exc:  # noqa: BLE001
            _count_not_delivered()
            logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)
    return saved
