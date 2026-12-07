"""Deleting an account and everything kept for it (#253).

Asked for from Settings, in a voice-verified session, with the password typed
again (routers/account.py). Removed, in this order:
1. the voiceprint, first, so a failure part-way never leaves the biometric
   behind an account that's gone;
2. every other per-account record: enrollment samples and passages, voice
   check passages, password-reset links, email and recovery codes, failed
   voice checks, and the wrong-password counts for the address;
3. the account itself, last. Until then the session still works, so if any
   step fails (503), the person can simply try again.

Kept: security events (a keyed hash of the id, no address) until they expire
after AUDIT_RETENTION_DAYS, and PostHog's copy under its own retention.
Rate-limit counters hold the id only inside a key and expire with their
window. Nothing here can be undone.
"""

from dataclasses import dataclass

from bson import ObjectId
from pymongo.collection import Collection

from login_lockout import clear_failures


@dataclass
class AccountRecords:
    users: Collection
    voiceprints: Collection
    enrollments: Collection
    enroll_prompts: Collection
    challenges: Collection
    password_resets: Collection
    email_codes: Collection
    recovery_codes: Collection
    voice_failures: Collection
    login_failures: Collection


def delete_account(records: AccountRecords, user_id: str, email: str, login_subjects: tuple[str, ...]) -> None:
    """Remove the account and every record kept for it. `login_subjects` are
    the wrong-password counts to forget (login_lockout.login_subjects): the
    address's own, and this client's. Raises on a database error, leaving
    the account in place."""
    # Records refer to the account by its id as a string; matched either
    # way so nothing is missed.
    ids = [user_id, ObjectId(user_id)]
    records.voiceprints.delete_many({"_id": {"$in": ids}})
    records.enrollments.delete_many({"_id": {"$in": ids}})
    records.enroll_prompts.delete_many({"user_id": {"$in": ids}})
    records.challenges.delete_many({"user_id": {"$in": ids}})
    records.password_resets.delete_many({"user_id": {"$in": ids}})
    records.email_codes.delete_many({"_id": {"$in": ids}})
    records.recovery_codes.delete_many({"_id": {"$in": ids}})
    # Both counted through login_lockout, under a hash of the id or address.
    clear_failures(records.voice_failures, user_id)
    for subject in login_subjects:
        clear_failures(records.login_failures, subject)
    records.users.delete_one({"_id": ObjectId(user_id), "email": email})


def deleted_email() -> tuple[str, str]:
    """Sent to the address once the account is gone."""
    subject = "Your VoiceGuard account was deleted"
    text = (
        "Your VoiceGuard account was just deleted, along with your Voice ID and your details. "
        "Every device was signed out.\n\n"
        "You can sign up again with this address at any time, as a new account.\n\n"
        "If this wasn't you, someone had your password and passed the voice check as you: "
        "tell the VoiceGuard team straight away."
    )
    return subject, text
