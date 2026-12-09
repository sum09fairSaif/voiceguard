"""The background queue that carries events to PostHog, shared by the
security events (audit.py) and the API's health events (analytics.py).

Sending runs on one background thread, so PostHog being slow or down never
slows or fails a request. Also here: the keyed stand-in for a user id
(hashed) and the check that only plain values of the listed kinds are sent
(clean_fields), since both kinds of event use them. Its own module so neither
of the two has to import the other to reach it (#278).
"""

import hashlib
import hmac
import logging
import math
import queue
import re
import threading
import time

import httpx

import config

# The same logger as before the move, so log lines and alerts on them stay
# as they were.
logger = logging.getLogger("voiceguard.audit")

# What kind of value each field may hold (from Sumehra's #279): a yes/no
# ("flag"), a whole number of 0 or more ("count"), a finite number
# ("measure"), or a short code word ("word": letters, digits and _ . / : -,
# up to 64, so an email address with its @, a sentence or a transcript can't
# pass as one). None is always allowed: "not known". Every field of every
# event must be listed here (a test checks), or it's dropped.
FIELD_KINDS: dict[str, str] = {
    "seconds": "measure",
    "speech_seconds": "measure",
    "clipped_share": "measure",
    "bytes": "count",
    "attempts_left": "count",
    "samples_accepted": "count",
    "samples_required": "count",
    "words_passed": "flag",
    "voice_passed": "flag",
    "liveness_passed": "flag",
    "paused": "flag",
    "format": "word",
    "liveness_model": "word",
    "model": "word",
    "outcome": "word",
    "purpose": "word",
    "part": "word",
    "path": "word",
    "reason": "word",
    "kind": "word",
    "name": "word",
    "version": "word",
}
_WORD = re.compile(r"[A-Za-z0-9_./:-]{1,64}")


def _right_kind(kind: str | None, value: object) -> bool:
    if value is None:
        return True
    if kind == "flag":
        return isinstance(value, bool)
    # True/False count as whole numbers in Python, but aren't numbers here.
    if kind == "count":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if kind == "measure":
        # NaN and infinity aren't valid JSON: PostHog would refuse the event.
        return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    if kind == "word":
        return isinstance(value, str) and _WORD.fullmatch(value) is not None
    return False


def clean_fields(event: str, fields: dict | None, allowed: frozenset[str]) -> dict:
    """Only the allowed names, each holding its kind of value (FIELD_KINDS).
    Anything else is dropped and logged by name only: its value could be the
    very thing that mustn't leave the server."""
    kept = {}
    for name, value in (fields or {}).items():
        if name in allowed and _right_kind(FIELD_KINDS.get(name), value):
            kept[name] = round(value, 3) if isinstance(value, float) else value
        else:
            logger.error("analytics_field_dropped event=%s field=%s", event, name)
    return kept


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
        count_not_delivered()
        logger.warning("audit_not_recorded where=posthog event=%s reason=%s", event, type(exc).__name__)


def count_not_delivered() -> None:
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


def enqueue(event: str, user: str | None, reason: str | None, extra: dict | None = None) -> bool:
    """Queue one event for PostHog. False if the queue was full and it was
    dropped."""
    global _worker, _dropped
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_send_queued, name="posthog", daemon=True)
            _worker.start()
    try:
        _queue.put_nowait((event, user, reason, extra))
        return True
    except queue.Full:
        _dropped += 1
        count_not_delivered()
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
