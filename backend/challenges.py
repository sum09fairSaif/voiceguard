from datetime import UTC, datetime, timedelta

from bson import ObjectId
from pymongo.collection import Collection

import config
from passages import generate_passage


def create_challenge(challenges: Collection, user_id: str) -> dict:
    now = datetime.now(UTC)
    # Keep one active passage per user: asking for a new one cancels any
    # earlier passage they haven't used yet.
    challenges.update_many(
        {"user_id": user_id, "used": False},
        {"$set": {"used": True, "replaced_at": now}},
    )
    challenge = {
        "_id": ObjectId(),
        "user_id": user_id,
        "passage": generate_passage(),
        "created_at": now,
        "expires_at": now + timedelta(seconds=config.CHALLENGE_TTL_SECONDS),
        "used": False,
    }
    challenges.insert_one(challenge)
    return challenge


def use_challenge(challenges: Collection, attempt_id: str, user_id: str) -> str | None:
    """Return the expected passage and mark the attempt used, or None if the
    attempt doesn't exist, belongs to someone else, has expired or was used."""
    if not ObjectId.is_valid(attempt_id):
        return None
    now = datetime.now(UTC)
    # Find and mark used in one step, so two requests can't both use it.
    challenge = challenges.find_one_and_update(
        {
            "_id": ObjectId(attempt_id),
            "user_id": user_id,
            "used": False,
            "expires_at": {"$gt": now},
        },
        {"$set": {"used": True, "used_at": now}},
    )
    return challenge["passage"] if challenge else None


def refusal_reason(challenges: Collection, attempt_id: str, user_id: str) -> str:
    """Why use_challenge() refused an attempt, for the dashboards (#278; from
    Sumehra's #279): "used" (what a replay looks like), "replaced" (a newer
    passage was asked for), "used_or_replaced" (one of the two, from before
    they were told apart), "expired", or "not_found" (no such passage for
    this account, or one so long expired the database has already deleted
    it). "unknown" if the database can't say. Only read after a refusal, so
    it never slows a voice check."""
    try:
        if not ObjectId.is_valid(attempt_id):
            return "not_found"
        challenge = challenges.find_one(
            {"_id": ObjectId(attempt_id), "user_id": user_id},
            {"used": 1, "used_at": 1, "replaced_at": 1, "expires_at": 1},
        )
    except Exception:  # noqa: BLE001  the user gets their 400 either way
        return "unknown"
    if challenge is None:
        return "not_found"
    if challenge.get("used_at"):
        return "used"
    # A passage that ran out, and was then replaced by a new one being asked
    # for, was refused for running out.
    expires_at = challenge.get("expires_at")
    if isinstance(expires_at, datetime):
        # MongoDB gives back times without a time zone; they're UTC.
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= datetime.now(UTC):
            return "expired"
    if challenge.get("replaced_at"):
        return "replaced"
    if challenge.get("used"):
        # Marked used before #278 added the stamps, when using a passage and
        # replacing it both just set `used`: one or the other, but which
        # can't be told. Still in time, so a replay is possible.
        return "used_or_replaced"
    return "expired"
