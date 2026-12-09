import logging
import math
from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

import config
from account_deletion import AccountRecords, delete_account, deleted_email
from audit import recent_events, track
from client_address import client_key
from db import (
    get_challenges_collection,
    get_email_codes_collection,
    get_enroll_prompts_collection,
    get_enrollments_collection,
    get_login_failures_collection,
    get_password_resets_collection,
    get_rate_limits_collection,
    get_recovery_codes_collection,
    get_users_collection,
    get_voice_failures_collection,
    get_voiceprints_collection,
)
from email_sender import EmailSender, EmailUnavailable, get_optional_email_sender, not_sent
from login_lockout import login_subjects, record_failure, seconds_locked
from rate_limit import count_client_request
from schemas import AccountDeleted, ActivityEvent, ActivityResponse, DeleteAccountRequest, MeResponse
from security import check_password, get_verified_user_id
from session_cookie import clear_session_cookie
from sessions import revoke_all, revoked_sessions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["account"])

WRONG_PASSWORD = "The password is incorrect."
DELETED = "Your account was deleted."


def _utc(moment: datetime | None) -> datetime | None:
    # MongoDB hands dates back without a time zone; they are UTC. Without
    # one, a browser would read them as local time and show the wrong hour.
    if moment is None or moment.tzinfo:
        return moment
    return moment.replace(tzinfo=UTC)


@router.get("/me", response_model=MeResponse)
def me(
    user_id: str = Depends(get_verified_user_id),
    users: Collection = Depends(get_users_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
) -> MeResponse:
    """The account summary. Needs a voice-verified token (password and an
    approved voice check); a password alone gets 403."""
    user = users.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    if user is None:
        # The token is genuine but the account is gone.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    voiceprint = voiceprints.find_one({"_id": user_id}, {"created_at": 1})
    return MeResponse(
        full_name=user["full_name"],
        email=user["email"],
        created_at=_utc(user["created_at"]),
        enrolled_at=_utc(voiceprint["created_at"]) if voiceprint else None,
        previous_sign_in_at=_utc(user.get("previous_verified_at")),
    )


@router.get("/activity", response_model=ActivityResponse)
def activity(user_id: str = Depends(get_verified_user_id)) -> ActivityResponse:
    """The user's own security events from the last AUDIT_RETENTION_DAYS,
    newest first: what happened and when, never why. Needs a voice-verified
    token, like the account summary."""
    events = recent_events(user_id)
    return ActivityResponse(events=[ActivityEvent(kind=e["event"], at=_utc(e["at"])) for e in events])


def account_records(
    users: Collection = Depends(get_users_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
    enrollments: Collection = Depends(get_enrollments_collection),
    enroll_prompts: Collection = Depends(get_enroll_prompts_collection),
    challenges: Collection = Depends(get_challenges_collection),
    password_resets: Collection = Depends(get_password_resets_collection),
    email_codes: Collection = Depends(get_email_codes_collection),
    recovery_codes: Collection = Depends(get_recovery_codes_collection),
    voice_failures: Collection = Depends(get_voice_failures_collection),
    login_failures: Collection = Depends(get_login_failures_collection),
) -> AccountRecords:
    return AccountRecords(
        users=users,
        voiceprints=voiceprints,
        enrollments=enrollments,
        enroll_prompts=enroll_prompts,
        challenges=challenges,
        password_resets=password_resets,
        email_codes=email_codes,
        recovery_codes=recovery_codes,
        voice_failures=voice_failures,
        login_failures=login_failures,
    )


def _locked(seconds: int) -> HTTPException:
    minutes = math.ceil(seconds / 60)
    wait = "1 minute" if minutes == 1 else f"{minutes} minutes"
    return HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail=f"Too many wrong passwords, so this is locked for now. Please try again in {wait}.",
        headers={"Retry-After": str(seconds)},
    )


@router.delete("/account", response_model=AccountDeleted)
def delete_my_account(
    body: DeleteAccountRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    user_id: str = Depends(get_verified_user_id),
    records: AccountRecords = Depends(account_records),
    rate_limits: Collection = Depends(get_rate_limits_collection),
    revoked=Depends(revoked_sessions),
    send: EmailSender | None = Depends(get_optional_email_sender),
) -> AccountDeleted:
    """Delete the account and everything kept for it (account_deletion.py).
    Needs a voice-verified token (403 for a password alone) and the password
    typed again. Wrong passwords count towards the sign-in lockout, so a
    session left open can't be used to guess it."""
    count_client_request(rate_limits, "delete_account", request, config.LOGIN_CLIENT_LIMIT)
    user = records.users.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    email = user["email"]
    this_client, everyone = login_subjects(client_key(request), email)
    locked = max(seconds_locked(records.login_failures, this_client), seconds_locked(records.login_failures, everyone))
    if locked:
        raise _locked(locked)
    if not check_password(body.password, user.get("password_hash")):
        window, lockout = config.LOGIN_FAILURE_WINDOW_SECONDS, config.LOGIN_LOCKOUT_SECONDS
        locked = max(
            record_failure(records.login_failures, everyone, config.LOGIN_ACCOUNT_MAX_FAILURES, window, lockout),
            record_failure(records.login_failures, this_client, config.LOGIN_MAX_FAILURES, window, lockout),
        )
        # Shown on the owner's Activity screen, like any wrong password.
        track("login_locked" if locked else "login_failed", user_id, reason="delete_account")
        if locked:
            raise _locked(locked)
        # 400, not 401: the session is fine, only the password was wrong.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=WRONG_PASSWORD)

    # A database error here is answered 503 with the account still in
    # place (it goes last), and this session still works to try again.
    delete_account(records, user_id, email, (this_client, everyone))
    logger.info("account_deleted user=%s", user_id)
    track("account_deleted", user_id)
    # Tokens for an account that's gone are refused already (#194); this
    # also ends them if the same id ever came back. Best effort: the
    # account is gone either way.
    try:
        revoke_all(revoked(), user_id)
    except PyMongoError:
        logger.exception("account_deleted_revoke_failed user=%s", user_id)
    if send is None:
        logger.warning("account_deleted_notice_not_sent user=%s reason=not_configured", user_id)
        not_sent("account_deleted", "not_configured", user_id)
    else:
        background.add_task(_send_deleted_notice, send, email, user_id)
    clear_session_cookie(response)
    return AccountDeleted(detail=DELETED)


def _send_deleted_notice(send: EmailSender, email: str, user_id: str) -> None:
    subject, text = deleted_email()
    try:
        send(email, subject, text, "account_deleted", user_id=user_id)
    except EmailUnavailable as exc:
        logger.warning("account_deleted_notice_not_sent user=%s reason=%s", user_id, type(exc).__name__)
