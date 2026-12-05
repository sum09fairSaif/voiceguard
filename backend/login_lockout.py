"""Counting failures and locking out after too many: wrong passwords, by
client + email and by email alone (routers/auth.py), and rejected voice
checks, by user id (voice_attempts.py). Each kind uses its own collection."""

import math
from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from keyed_hash import LOCKOUT, keyed_hash


def _key(subject: str) -> str:
    # Stored as a keyed hash, so the collection never keeps the addresses
    # people mistype or try out, only a count against each, and a copy of it
    # can't be matched against a list of addresses without the server's
    # secret (#270).
    return keyed_hash(LOCKOUT, subject.lower())


def _utc(moment: datetime) -> datetime:
    # MongoDB hands dates back without a time zone; they are UTC.
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def seconds_locked(login_failures: Collection, subject: str, now: datetime | None = None) -> int:
    """How many seconds until this email (or user) may try again; 0 if it isn't locked."""
    now = now or datetime.now(UTC)
    record = login_failures.find_one({"_id": _key(subject), "locked_until": {"$gt": now}})
    if record is None:
        return 0
    return max(1, math.ceil((_utc(record["locked_until"]) - now).total_seconds()))


def failure_count(login_failures: Collection, subject: str, now: datetime | None = None) -> int:
    """Failures counted in the current window; 0 if there's no open window."""
    now = now or datetime.now(UTC)
    record = login_failures.find_one({"_id": _key(subject), "window_ends": {"$gt": now}})
    return record["failures"] if record else 0


def record_failure(
    login_failures: Collection,
    subject: str,
    max_failures: int,
    window_seconds: int,
    lockout_seconds: int,
    now: datetime | None = None,
) -> int:
    """Count one failure for this email (or user). Returns how many seconds it
    is now locked for: 0 unless this failure reached `max_failures` within
    `window_seconds` of the first one."""
    now = now or datetime.now(UTC)
    key = _key(subject)
    window_end = now + timedelta(seconds=window_seconds)
    record = None
    # Two tries: if another wrong password for the same email starts a
    # window at the same moment, the second try counts into that one.
    for _ in range(2):
        # Add one to the open window, reading the new count in the same
        # step, so failures arriving together can't all slip under the limit.
        record = login_failures.find_one_and_update(
            {"_id": key, "window_ends": {"$gt": now}},
            {"$inc": {"failures": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if record is not None:
            break
        try:
            # No open window: start one (replacing a finished one MongoDB
            # hasn't deleted yet).
            record = login_failures.find_one_and_update(
                {"_id": key, "window_ends": {"$lte": now}},
                {
                    # "keyed" marks a row made under a keyed hash, so the
                    # one-off clean-up after #270 leaves it alone.
                    "$set": {"failures": 1, "window_ends": window_end, "expires_at": window_end, "keyed": True},
                    "$unset": {"locked_until": ""},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            break
        except DuplicateKeyError:
            continue

    if record is None or record["failures"] < max_failures:
        return 0
    locked_until = now + timedelta(seconds=lockout_seconds)
    login_failures.update_one(
        {"_id": key},
        # Kept until the later of the lockout ending and the window ending.
        {"$set": {"locked_until": locked_until, "expires_at": max(locked_until, _utc(record["window_ends"]))}},
    )
    return lockout_seconds


def forget_failure(login_failures: Collection, subject: str, max_failures: int) -> None:
    """Take back one failure counted by record_failure, and the lockout too
    if it no longer reaches `max_failures`. For a failure found afterwards
    not to count (#236)."""
    key = _key(subject)
    record = login_failures.find_one_and_update(
        {"_id": key, "failures": {"$gt": 0}},
        {"$inc": {"failures": -1}},
        return_document=ReturnDocument.AFTER,
    )
    if record is not None and record["failures"] < max_failures:
        # Conditional, so a failure counted meanwhile that reaches the limit
        # again keeps its lockout.
        login_failures.update_one(
            {"_id": key, "failures": {"$lt": max_failures}},
            {"$unset": {"locked_until": ""}},
        )


def login_subjects(client: str | None, email: str) -> tuple[str, str]:
    """The two wrong-password counts for an email: this client's, and
    everyone's together. An unknown client (no trusted address) shares one
    count for the email."""
    email = email.lower()
    return f"client:{client or 'unknown'}:{email}", f"account:{email}"


def clear_failures(login_failures: Collection, subject: str) -> None:
    """Forget earlier failures once one succeeds."""
    login_failures.delete_one({"_id": _key(subject)})
