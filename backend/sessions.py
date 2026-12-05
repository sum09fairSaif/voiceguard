"""Ending sign-in sessions on the server.

Each sign-in (signup or password) starts a session with its own id (`sid`),
carried by its limited token and by the voice-verified token an approved check
gives it. Signing out puts the sid on a revocation list that every protected
request checks, so both tokens stop working at once. Entries delete themselves
once every token of the session would have expired anyway.

A password reset ends every session of the account at once (#109): one entry,
"user:<id>", records when, and every token of a session that started up to
then stops working, even one issued later, such as a voice-verified token from
a check that finished afterwards (#236). A session's start (`sst`) is set when
it signs in, before the password is read; tokens from before sessions carried
it fall back to when they were issued. Sessions that start afterwards (the
user signing in with the new password) aren't affected.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError, PyMongoError

import config
from db import get_revoked_sessions_collection


def revoked_sessions() -> Callable[[], Collection]:
    """The revocation list, fetched only when needed: a request without a
    valid token gets its 401 without touching the database. Tests replace it."""
    return get_revoked_sessions_collection


# Revocations are kept at least this long, so shortening the token settings
# later can't let a revocation expire before a token issued under the old,
# longer ones. A few bytes per sign-out.
MINIMUM_KEEP = timedelta(hours=24)


def session_lifetime() -> timedelta:
    # A verified token can be issued near the end of the limited one's life,
    # so a session can last up to both lifetimes together.
    return timedelta(minutes=config.JWT_EXPIRE_MINUTES + config.VERIFIED_TOKEN_MINUTES)


def keep_for() -> timedelta:
    return max(session_lifetime(), MINIMUM_KEEP)


def revoke(revoked: Collection, sid: str, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    try:
        revoked.update_one(
            {"_id": sid},
            {"$setOnInsert": {"revoked_at": now, "expires_at": now + keep_for()}},
            upsert=True,
        )
    except DuplicateKeyError:
        # Two sign-outs of one session at the same moment: the other one
        # recorded it, which is all that's needed.
        pass


def _user_key(user_id: str) -> str:
    # Session ids are hex, so this can't clash with one.
    return f"user:{user_id}"


def revoke_all(revoked: Collection, user_id: str, now: datetime | None = None) -> None:
    """End every session of this account that has started by now."""
    now = now or datetime.now(UTC)
    # $max: a later reset moves the line forward; one recorded at the same
    # moment by another request can't move it back.
    revoked.update_one(
        {"_id": _user_key(user_id)},
        {"$max": {"before": now, "expires_at": now + keep_for()}},
        upsert=True,
    )


def revoke_all_again(revoked: Collection, user_id: str, logger: logging.Logger, event: str) -> None:
    """The second "end every session", once a new password or Voice ID is
    saved (#236): a sign-in that started after the first one, but read the
    old password or could be checked against the old voice, ends too.

    The change is already saved by then, so a database failure here is
    logged as `event` and the caller carries on. That leaves only a session
    that started in the moment between the two lines: every session from
    before already ended at the first, and a voice check that used the old
    voiceprint counts for nothing anyway (routers/verify.py)."""
    try:
        revoke_all(revoked, user_id)
    except PyMongoError:
        logger.exception("%s user=%s", event, user_id)


def is_revoked(revoked: Collection, sid: str, user_id: str | None = None, session_started: float | None = None) -> bool:
    """True if this session was signed out, or (given the account and when
    the session started) all the account's sessions were ended after it
    started. Pass security.session_started(claims), never the token's "iat":
    a token issued later in the same session would slip past the line (#236).
    One database lookup either way."""
    keys = [sid] if user_id is None else [sid, _user_key(user_id)]
    for entry in revoked.find({"_id": {"$in": keys}}):
        if entry["_id"] == sid:
            return True
        # Token times are whole seconds, rounded down: a token from the same
        # second as the reset counts as before it. A sign-in in that second
        # just has to be repeated; a stolen token never survives.
        before = entry["before"]
        before = before if before.tzinfo else before.replace(tzinfo=UTC)
        if session_started is None or session_started <= before.timestamp():
            return True
    return False
