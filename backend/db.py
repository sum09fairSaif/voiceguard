from functools import lru_cache

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection

import config


@lru_cache
def get_switches_collection() -> Collection:
    # Pause switches (switches.py): one document per switch, set by
    # scripts/switch.py. No index needed beyond _id.
    return get_client()[config.MONGO_DB_NAME]["switches"]


@lru_cache
def get_revoked_sessions_collection() -> Collection:
    # Signed-out sessions (sessions.py). MongoDB deletes each once all the
    # session's tokens would have expired. Checked on every signed-in
    # request, so the index is made once per process, not every time.
    revoked = get_client()[config.MONGO_DB_NAME]["revoked_sessions"]
    revoked.create_index("expires_at", expireAfterSeconds=0)
    return revoked


@lru_cache
def get_audit_events_collection() -> Collection:
    # Security events (audit.py). MongoDB deletes each after
    # AUDIT_RETENTION_DAYS. Made once per process: written on many requests.
    events = get_client()[config.MONGO_DB_NAME]["audit_events"]
    events.create_index("expires_at", expireAfterSeconds=0)
    # A user's own events, newest first (GET /api/activity).
    events.create_index([("user", ASCENDING), ("at", DESCENDING)])
    return events


@lru_cache
def get_client() -> MongoClient:
    if not config.MONGO_URI:
        raise config.NotConfigured("MONGO_URI is not set. Add it to your .env file.")
    # Give up after 5 seconds if the database can't be reached, instead of
    # leaving the user waiting for the default 30.
    return MongoClient(config.MONGO_URI, serverSelectionTimeoutMS=5000)


@lru_cache
def get_users_collection() -> Collection:
    users = get_client()[config.MONGO_DB_NAME]["users"]
    # The database itself refuses a second account with the same email,
    # even if two signups arrive at the same moment.
    users.create_index([("email", ASCENDING)], unique=True)
    # Accounts that never confirmed their email (#110) are deleted once
    # this time passes. Only those carry the field: it's removed when the
    # email is confirmed, and other accounts never have it.
    users.create_index("unverified_expires_at", expireAfterSeconds=0)
    return users


@lru_cache
def get_email_codes_collection() -> Collection:
    # The current email-confirmation code per account, hashed (#110).
    # MongoDB deletes each once it has expired.
    codes = get_client()[config.MONGO_DB_NAME]["email_codes"]
    codes.create_index("expires_at", expireAfterSeconds=0)
    return codes


@lru_cache
def get_recovery_codes_collection() -> Collection:
    # The current code for recording a new Voice ID per account, hashed
    # (#20). Kept apart from email_codes, so neither kind works for the other.
    codes = get_client()[config.MONGO_DB_NAME]["recovery_codes"]
    codes.create_index("expires_at", expireAfterSeconds=0)
    return codes


@lru_cache
def get_challenges_collection() -> Collection:
    challenges = get_client()[config.MONGO_DB_NAME]["challenges"]
    # MongoDB deletes each attempt by itself once its expiry time has passed.
    # Its clean-up only runs about once a minute, so the code still checks
    # the expiry time too.
    challenges.create_index("expires_at", expireAfterSeconds=0)
    # Speeds up finding a user's earlier passages to cancel them.
    challenges.create_index("user_id")
    return challenges


@lru_cache
def get_voiceprints_collection() -> Collection:
    # One encrypted voiceprint per user, keyed by user id.
    return get_client()[config.MONGO_DB_NAME]["voiceprints"]


@lru_cache
def get_rate_limits_collection() -> Collection:
    rate_limits = get_client()[config.MONGO_DB_NAME]["rate_limits"]
    # One counter per user per time window. MongoDB deletes each counter
    # once its window has ended.
    rate_limits.create_index("expires_at", expireAfterSeconds=0)
    return rate_limits


@lru_cache
def get_login_failures_collection() -> Collection:
    # Wrong-password counts and lockouts, one per email. MongoDB deletes
    # each once its window and any lockout have ended.
    login_failures = get_client()[config.MONGO_DB_NAME]["login_failures"]
    login_failures.create_index("expires_at", expireAfterSeconds=0)
    return login_failures


@lru_cache
def get_voice_failures_collection() -> Collection:
    # Rejected voice checks and lockouts, one per user. MongoDB deletes
    # each once its window and any lockout have ended.
    voice_failures = get_client()[config.MONGO_DB_NAME]["voice_failures"]
    voice_failures.create_index("expires_at", expireAfterSeconds=0)
    return voice_failures


@lru_cache
def get_enrollments_collection() -> Collection:
    # Samples a user has given towards a voiceprint, keyed by user id.
    # MongoDB deletes an unfinished enrollment once it has expired.
    enrollments = get_client()[config.MONGO_DB_NAME]["enrollments"]
    enrollments.create_index("expires_at", expireAfterSeconds=0)
    return enrollments


@lru_cache
def get_enroll_prompts_collection() -> Collection:
    # Sentences handed out for enrollment samples, one per document, so a
    # sample can be checked against what the user was asked to read.
    # MongoDB deletes each once it has expired.
    prompts = get_client()[config.MONGO_DB_NAME]["enroll_prompts"]
    prompts.create_index("expires_at", expireAfterSeconds=0)
    prompts.create_index("user_id")
    return prompts


@lru_cache
def get_password_resets_collection() -> Collection:
    # Password-reset links, by the hash of their token (#109). MongoDB
    # deletes each once it has expired.
    resets = get_client()[config.MONGO_DB_NAME]["password_resets"]
    resets.create_index("expires_at", expireAfterSeconds=0)
    resets.create_index("user_id")
    return resets
