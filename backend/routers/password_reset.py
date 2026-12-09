"""Forgot password: ask for a reset link, then set a new password with it
(#109). See password_reset.py for how the links work."""

import logging

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pymongo.collection import Collection

import config
from audit import track
from client_address import client_key
from db import (
    get_login_failures_collection,
    get_password_resets_collection,
    get_rate_limits_collection,
    get_users_collection,
)
from email_sender import EmailSender, EmailUnavailable, get_email_sender
from keyed_hash import RESET_REQUEST, address_key
from login_lockout import clear_failures, login_subjects
from password_policy import password_problem
from password_reset import find_token, issue_token, reset_email, use_token
from rate_limit import count_request
from schemas import PASSWORD_PROBLEMS, PasswordResetCheck, PasswordResetConfirm, PasswordResetRequest
from security import hash_password
from sessions import revoke_all, revoke_all_again, revoked_sessions

router = APIRouter(prefix="/api/auth/password-reset", tags=["auth"])

logger = logging.getLogger("voiceguard.auth")

# The same answer for every address, so it never says which have accounts.
SENT = "If there's an account with that email, we've sent it a link to reset the password."
LINK_NOT_USABLE = "This reset link has expired or has already been used. Please ask for a new one."


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def request_reset(
    body: PasswordResetRequest,
    background: BackgroundTasks,
    users: Collection = Depends(get_users_collection),
    resets: Collection = Depends(get_password_resets_collection),
    rate_limits: Collection = Depends(get_rate_limits_collection),
    send: EmailSender = Depends(get_email_sender),
) -> dict:
    """Email a reset link if the address has an account. The answer is the
    same either way, and the email is sent after the answer, so how long the
    answer takes doesn't give it away either."""
    email = body.email.lower()
    # A keyed hash, like the sign-in lockout: the counters never keep
    # addresses, or anything that leads back to one (#270). Made before
    # anything is counted: without JWT_SECRET it raises (503), and counting
    # first would use up everyone's shared allowance on requests that can't
    # succeed, blocking resets for the rest of the window once it's fixed.
    address = address_key(RESET_REQUEST, email)
    # Both limits count every request, account or not.
    count_request(
        rate_limits, "password_reset", "all", config.PASSWORD_RESET_RATE_LIMIT, config.RATE_LIMIT_WINDOW_SECONDS
    )
    count_request(
        rate_limits,
        "password_reset_email",
        address,
        config.PASSWORD_RESET_EMAIL_LIMIT,
        config.RATE_LIMIT_WINDOW_SECONDS,
    )

    user = users.find_one({"email": email}, {"_id": 1})
    # Recorded either way, so both answers take the same time; with the
    # account's stand-in only when there is one, so a reset nobody asked for
    # shows in that account's record.
    track("password_reset_requested", str(user["_id"]) if user else None)
    if user is not None:
        user_id = str(user["_id"])
        subject, text = reset_email(issue_token(resets, user_id))
        background.add_task(_send_reset_email, send, email, subject, text, user_id)
    return {"detail": SENT}


def _send_reset_email(send: EmailSender, email: str, subject: str, text: str, user_id: str) -> None:
    # After the answer has gone: a failure can only be logged. The user
    # sees no email and asks again.
    try:
        send(email, subject, text, "password_reset", user_id=user_id)
        logger.info("password_reset_sent user=%s", user_id)
    except EmailUnavailable as exc:
        logger.warning("password_reset_not_sent user=%s reason=%s", user_id, exc)


@router.post("/check", status_code=status.HTTP_204_NO_CONTENT)
def check_link(
    body: PasswordResetCheck,
    users: Collection = Depends(get_users_collection),
    resets: Collection = Depends(get_password_resets_collection),
) -> None:
    """Whether an emailed link still works, without using it up, so the reset
    screen can say at once that a used or expired link can't be used instead
    of after a new password is typed. Says nothing about the account."""
    user_id = find_token(resets, body.token)
    if not (user_id and ObjectId.is_valid(user_id) and users.count_documents({"_id": ObjectId(user_id)}, limit=1)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=LINK_NOT_USABLE)


@router.post("/confirm", status_code=status.HTTP_204_NO_CONTENT)
def confirm_reset(
    body: PasswordResetConfirm,
    request: Request,
    users: Collection = Depends(get_users_collection),
    resets: Collection = Depends(get_password_resets_collection),
    login_failures: Collection = Depends(get_login_failures_collection),
    revoked=Depends(revoked_sessions),
) -> None:
    """Set a new password with the emailed link. The link, and any other
    link for the account, stops working; the sign-in lockout is cleared;
    every session the account had is ended. The user then signs in."""
    user_id = find_token(resets, body.token)
    user = users.find_one({"_id": ObjectId(user_id)}) if user_id and ObjectId.is_valid(user_id) else None
    if user is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=LINK_NOT_USABLE)

    # The signup rules that need the account's email, answered the same
    # way signup answers them. Checked before the link is used up.
    problem = password_problem(body.password, user["email"])
    if problem:
        raise RequestValidationError(
            [{"type": f"password_{problem}", "loc": ("body", "password"), "msg": PASSWORD_PROBLEMS[problem]}]
        )

    password_hash = hash_password(body.password)
    # Sessions end first, then the link is used up, then the password
    # changes. If the database fails partway, it fails safe: never a new
    # password with old sessions still working, and if only the sessions
    # were ended, the link still works for another try.
    revoke_all(revoked(), user_id)
    if use_token(resets, body.token) != user_id:
        # Another request used the link in the meantime.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=LINK_NOT_USABLE)
    users.update_one({"_id": user["_id"]}, {"$set": {"password_hash": password_hash}})
    # And again now that it has: a sign-in that read the old password after
    # the first line started before this one, so it ends too (#236). If this
    # one fails, the reset carries on: the user gets their answer and the
    # lockout clears.
    revoke_all_again(revoked(), user_id, logger, "password_reset_second_revoke_failed")
    # The account-wide count, and this client's (the one that proved it
    # owns the email). Other clients' counts stay: they may be a guesser's.
    for subject in login_subjects(client_key(request), user["email"]):
        clear_failures(login_failures, subject)
    track("password_reset", user_id)
    logger.info("password_reset user=%s", user_id)
