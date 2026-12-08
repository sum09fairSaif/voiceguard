import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import bcrypt
import jwt
from bson import ObjectId
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.collection import Collection

import config
from audit import measure, route_of
from db import get_users_collection
from session_cookie import token_from_cookie
from sessions import is_revoked, revoked_sessions

# Reads the "Authorization: Bearer <token>" header. auto_error=False lets us
# send our own clear 401 message when it's missing.
_bearer = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


@lru_cache
def _dummy_hash() -> bytes:
    return bcrypt.hashpw(secrets.token_bytes(16), bcrypt.gensalt())


def check_password(password: str, password_hash: str | None) -> bool:
    """True if `password` matches `password_hash`. Pass None when there's
    no such account: a dummy hash is still checked, so the answer takes as
    long either way and doesn't give away which emails have accounts."""
    password_bytes = password.encode("utf-8")
    # Signup refuses passwords over 72 bytes (bcrypt reads no further), so
    # a longer one can't be right.
    if len(password_bytes) > 72:
        return False
    if password_hash is None:
        bcrypt.checkpw(password_bytes, _dummy_hash())
        return False
    return bcrypt.checkpw(password_bytes, password_hash.encode("utf-8"))


# Two kinds of sign-in token. A password alone gives a limited one: it can
# only start the voice check (passages, checks, enrollment). An approved voice
# check gives a voice-verified one, the only kind that opens the account.
# Both are signed, so neither the scope nor the factors can be edited.
PENDING = "pending"
VERIFIED = "verified"


def _encode(payload: dict, minutes: int) -> str:
    if not config.JWT_SECRET:
        raise config.NotConfigured("JWT_SECRET is not set. Add it to your .env file.")
    now = datetime.now(UTC)
    payload = {
        **payload,
        "jti": uuid.uuid4().hex,
        "iss": config.JWT_ISSUER,
        "aud": config.JWT_AUDIENCE,
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)


def _session_start(moment: datetime | None) -> int:
    # Whole seconds, rounded down, like `iat`: a session from the same
    # second as an "end every session" line counts as before it.
    return int((moment or datetime.now(UTC)).timestamp())


def create_access_token(
    user_id: str, source: str = "login", session_id: str | None = None, started: datetime | None = None
) -> str:
    """A limited token after a password, starting a new session: `source` is
    "signup" or "login" (enrollment uses it to tell the signup session apart).
    `session_id` only when the caller must record it first. `started` is
    when the session began (sst): for a sign-in, before the password was
    read, so ending every session after a password change also ends one that
    checked the old password (#236)."""
    return _encode(
        {
            "sub": user_id,
            "sid": session_id or uuid.uuid4().hex,
            "sst": _session_start(started),
            "scope": PENDING,
            "amr": ["pwd"],
            "src": source,
        },
        config.JWT_EXPIRE_MINUTES,
    )


def create_verified_token(user_id: str, session_id: str, session_started: int | None = None) -> str:
    """A voice-verified token, only after an approved voice check. It belongs
    to the same session as the limited token that ran the check, so signing
    out ends both, and so does ending every session that started before a
    line, however late the check finished (#236)."""
    return _encode(
        {
            "sub": user_id,
            "sid": session_id,
            "sst": _session_start(None) if session_started is None else session_started,
            "scope": VERIFIED,
            "amr": ["pwd", "voice"],
        },
        config.VERIFIED_TOKEN_MINUTES,
    )


def session_started(claims: dict) -> int | None:
    """When the token's session began: `sst`, or for a token issued before
    sessions carried it, when the token itself was issued."""
    started = claims.get("sst", claims.get("iat"))
    return started if isinstance(started, int | float) and not isinstance(started, bool) else None


class NotSignedIn(HTTPException):
    """A 401 that also says why, as a word, for the dashboard (#278)."""

    def __init__(self, detail: str, reason: str):
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})
        self.reason = reason


def _not_signed_in(detail: str, reason: str) -> NotSignedIn:
    return NotSignedIn(detail, reason)


def request_token(request: Request, credentials: HTTPAuthorizationCredentials | None) -> str | None:
    """The sign-in token: an Authorization: Bearer header if there is one,
    otherwise the HttpOnly cookie (#102)."""
    return credentials.credentials if credentials is not None else token_from_cookie(request)


def user_accounts() -> Callable[[], Collection]:
    """The accounts, fetched only when needed, like the revocation list: a
    request without a valid token gets its 401 without touching the
    database. Tests replace it."""
    return get_users_collection


def get_token_claims(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    revoked: Callable = Depends(revoked_sessions),
    accounts: Callable = Depends(user_accounts),
) -> dict:
    """The claims of any valid sign-in token, limited or voice-verified, whose
    session hasn't been signed out and whose account still exists."""
    token = request_token(request, credentials)
    if token is None:
        # Not recorded: someone who isn't signed in is the usual case.
        raise _not_signed_in("Please sign in first.", "missing")
    try:
        claims = claims_for(token, revoked)
        # A token never outlives its account (#194): an unconfirmed account
        # can be deleted, or replaced by a new signup with the same email.
        if not account_exists(accounts(), claims["sub"]):
            raise _not_signed_in("This account no longer exists. Please sign up or sign in again.", "account_gone")
    except NotSignedIn as exc:
        record_refusal(exc, request)
        raise
    return claims


def record_refusal(exc: HTTPException, request: Request) -> None:
    """A session that was refused, and why, for the dashboard (#278): never
    the token, and the route as written in the code, not the path sent."""
    if isinstance(exc, NotSignedIn):
        measure("session_refused", reason=exc.reason, path=route_of(request.scope))


def account_exists(users: Collection, user_id: str) -> bool:
    return ObjectId.is_valid(user_id) and users.count_documents({"_id": ObjectId(user_id)}, limit=1) > 0


def claims_for(token: str, revoked: Callable) -> dict:
    if not config.JWT_SECRET:
        raise config.NotConfigured("JWT_SECRET is not set. Add it to your .env file.")
    try:
        claims = jwt.decode(
            token,
            config.JWT_SECRET,
            algorithms=[config.JWT_ALGORITHM],
            audience=config.JWT_AUDIENCE,
            issuer=config.JWT_ISSUER,
            options={"require": ["sub", "exp", "jti", "sid", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError:
        raise _not_signed_in("Your session has expired. Please sign in again.", "expired")
    except jwt.InvalidTokenError:
        raise _not_signed_in("Your login token is not valid. Please sign in again.", "invalid")
    # Only now the database: a database error here is a 503, never access.
    ensure_session_not_ended(revoked(), claims)
    return claims


def ensure_session_not_ended(revoked: Collection, claims: dict) -> None:
    """Every request checks this on the way in (claims_for). A request that
    runs a while (a voice check) checks again before it acts: a replacement
    or reset may have ended the session since (#236)."""
    if is_revoked(revoked, claims["sid"], claims["sub"], session_started(claims)):
        raise _not_signed_in("This sign-in has ended. Please sign in again.", "ended")


def get_current_user_id(claims: dict = Depends(get_token_claims)) -> str:
    """For the steps of signing in (passages, voice checks, enrollment): any
    valid token will do."""
    return claims["sub"]


def is_voice_verified(claims: dict) -> bool:
    # Both must hold: a token without a scope (issued before these existed)
    # or with any other value counts as limited.
    # "amr" must be a real list: "voice" in a string would match a substring.
    factors = claims.get("amr")
    return claims.get("scope") == VERIFIED and isinstance(factors, list) and "voice" in factors


def get_verified_user_id(claims: dict = Depends(get_token_claims)) -> str:
    """For the account itself: only a voice-verified token. A limited one is
    a real sign-in that hasn't passed the voice check yet, so 403, not 401."""
    if not is_voice_verified(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please complete the voice check first.",
        )
    return claims["sub"]
