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

import logging
from datetime import UTC, datetime, timedelta

import pymongo
from pymongo.collection import Collection

import analytics
import config
import posthog_queue
from db import get_audit_events_collection

# hashed and clean_fields live with the PostHog queue; they're used here too.
from posthog_queue import clean_fields, hashed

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
        "liveness_model",  # which liveness model scored it
        "attempts_left",
        "paused",  # this rejection paused voice checks
        "format",  # file type, e.g. webm
        "bytes",
        "speech_seconds",  # seconds loud enough to be voice (model service)
        "clipped_share",  # share of samples cut off at full volume, 0 to 1
    }
)
# An enrollment sample: how it sounded, and how far along setup is.
_ENROLL_SAMPLE_DETAILS = frozenset(
    {
        "seconds",
        "format",
        "bytes",
        "speech_seconds",
        "clipped_share",
        "liveness_model",
        "samples_accepted",  # after this sample
        "samples_required",
    }
)
DETAILS: dict[str, frozenset[str]] = {
    "voice_check_approved": _VOICE_CHECK_DETAILS,
    "voice_check_rejected": _VOICE_CHECK_DETAILS,
    "voice_check_incomplete": _VOICE_CHECK_DETAILS,
    "enroll_sample_accepted": _ENROLL_SAMPLE_DETAILS,
    "enroll_sample_refused": _ENROLL_SAMPLE_DETAILS,
}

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


def _collection() -> Collection:
    # Replaced in tests.
    return get_audit_events_collection()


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
    PostHog is tried separately, in the background: see posthog_queue.not_delivered().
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
        analytics.record("health_warning", kind="audit_not_saved", name=event)
    if config.POSTHOG_API_KEY:
        try:
            posthog_queue.enqueue(event, user, reason, clean_fields(event, details, DETAILS.get(event, frozenset())))
        except Exception as exc:  # noqa: BLE001
            posthog_queue.count_not_delivered()
            logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)
    return saved
