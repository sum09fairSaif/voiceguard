import logging
import time
from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

import analytics
import config
import switches
from audio_upload import read_recording
from audit import track
from challenges import refusal_reason, use_challenge
from content_check import check_content
from db import (
    get_challenges_collection,
    get_rate_limits_collection,
    get_users_collection,
    get_voice_failures_collection,
    get_voiceprints_collection,
)
from decision import decide
from email_verification import require_verified_email
from embedding import Embedder, Embedding, get_embedder, timed_embed
from identity_check import IdentityResult, IdentityUnavailable, check_identity
from liveness_check import LivenessResult, check_liveness
from rate_limit import count_client_request, count_request
from schemas import ContentScore, VerifyResponse
from security import (
    create_verified_token,
    ensure_session_not_ended,
    get_current_user_id,
    get_token_claims,
    session_started,
)
from session_cookie import set_session_cookie
from sessions import revoked_sessions
from transcription import Transcriber, get_transcriber, transcribe_and_log
from transcription_budget import release_transcription, reserve_transcription
from voice_attempts import ensure_not_locked, forget_rejection, record_outcome
from voiceprints import load_voiceprint_and_version, voiceprint_version

router = APIRouter(prefix="/api", tags=["verify"])

logger = logging.getLogger("voiceguard.verify")

# What the user is told while VERIFY_CHECK_DETAILS is off (#112). None of
# them says which check decided it. "incomplete" only ever means the account
# has no voiceprint yet, which the user needs to know to set one up.
GENERAL_REASONS = {
    "approved": "You're verified.",
    "rejected": "We couldn't verify you. Please try again with a new passage.",
    "incomplete": "This account hasn't set up Voice ID yet, so we couldn't finish the check.",
}


@router.post(
    "/verify",
    response_model=VerifyResponse,
    # Paused first. Then, before the paid speech-to-text call: no voice
    # checks until the email address is confirmed (#110).
    dependencies=[Depends(switches.require("voice_checks")), Depends(require_verified_email)],
)
def verify(
    response: Response,
    request: Request,
    audio: UploadFile = File(...),
    attempt_id: str = Form(...),
    user_id: str = Depends(get_current_user_id),
    claims: dict = Depends(get_token_claims),
    challenges: Collection = Depends(get_challenges_collection),
    rate_limits: Collection = Depends(get_rate_limits_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
    voice_failures: Collection = Depends(get_voice_failures_collection),
    users: Collection = Depends(get_users_collection),
    transcribe: Transcriber = Depends(get_transcriber),
    embed: Embedder | None = Depends(get_embedder),
    revoked=Depends(revoked_sessions),
) -> VerifyResponse:
    # For the dashboards: the server's time from upload to decision (#278).
    started = time.monotonic()
    # Checked before the passage is used up, so a refused request doesn't
    # cost the user their passage.
    ensure_not_locked(voice_failures, user_id)
    count_client_request(rate_limits, "verify", request, config.VERIFY_CLIENT_LIMIT)
    count_request(
        rate_limits, "verify", user_id, config.VERIFY_RATE_LIMIT, config.RATE_LIMIT_WINDOW_SECONDS, account=user_id
    )
    count_request(rate_limits, "verify-day", user_id, config.VERIFY_DAILY_LIMIT, 24 * 3600, account=user_id)

    recording, extension = read_recording(audio)

    # None if the user hasn't enrolled. Checked before the passage is used
    # up, so a misconfigured server doesn't cost the user their passage.
    voiceprint, version = load_voiceprint_and_version(voiceprints, user_id)
    if voiceprint is not None and embed is None:
        raise IdentityUnavailable("EMBEDDING_SERVICE_URL or EMBEDDING_SERVICE_TOKEN is not set.")

    # Before the passage is used up, so a spent budget doesn't cost the
    # user their passage. Given back below if no paid call follows.
    reserve_transcription(rate_limits)

    # Use up the attempt before transcribing, so a passage can never be
    # checked twice, even if transcription fails part-way.
    try:
        passage = use_challenge(challenges, attempt_id, user_id)
    except Exception:
        release_transcription(rate_limits)
        raise
    if passage is None:
        release_transcription(rate_limits)
        analytics.record(
            "passage_refused", user_id, reason=refusal_reason(challenges, attempt_id, user_id), purpose="verify"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This passage has expired or was already used. Please get a new one.",
        )

    transcript = transcribe_and_log(transcribe, recording, f"attempt.{extension}", user_id, attempt_id, logger)
    content = check_content(passage, transcript)
    identity = liveness = None
    embedding: Embedding | None = None
    if voiceprint is not None:
        # One model-service call gives both the voice embedding and the
        # liveness score.
        embedding = timed_embed(embed, recording, f"attempt.{extension}", user_id, "verify")
        if embedding.liveness_model is None:
            raise IdentityUnavailable("The model service is too old to check liveness.")
        try:
            identity = check_identity(voiceprint, embedding.vector)
        except ValueError as exc:
            # Sizes differ: the service is running a different model.
            raise IdentityUnavailable("The embedding doesn't match the voiceprint's model.") from exc
        liveness = check_liveness(embedding.liveness, embedding.liveness_model)
        # The scores stay on the server (see VerifyResponse); log them so
        # the thresholds can be tuned from real attempts.
        logger.info(
            "identity user=%s attempt=%s score=%.3f passed=%s", user_id, attempt_id, identity.score, identity.passed
        )
        logger.info(
            "liveness user=%s attempt=%s model=%s score=%s passed=%s",
            user_id,
            attempt_id,
            embedding.liveness_model,
            "-" if liveness.score is None else f"{liveness.score:.3f}",
            liveness.passed,
        )
    result = decide(content, identity, liveness)
    # The check takes a while. If a new Voice ID (#20) or a password reset
    # happened meanwhile, the outcome counts for nothing (#236): it may have
    # used the old voiceprint, and a rejection mustn't pause the checks a
    # replacement just cleared.
    _ensure_still_counts(revoked(), claims, voiceprints, user_id, version)
    attempts_left = record_outcome(voice_failures, user_id, result.decision)
    # And again now that it's counted, for a replacement that cleared the
    # failed checks in between: then this rejection is taken back. Also
    # before any token is made.
    try:
        _ensure_still_counts(revoked(), claims, voiceprints, user_id, version)
    except HTTPException:
        if result.decision == "rejected":
            forget_rejection(voice_failures, user_id)
        raise
    if result.decision == "rejected":
        # The words' outcome too: with VERIFY_CHECK_DETAILS off, the log is
        # the only place that says which check failed. Counts only, never
        # the transcript.
        logger.info(
            "voice_check_rejected user=%s attempt=%s attempts_left=%d words_passed=%s words_matched=%d/%d",
            user_id,
            attempt_id,
            attempts_left,
            content.passed,
            content.matched,
            content.total,
        )
    # Which check decided it, as a word: never a score. The dashboards also
    # get which checks passed (pass/fail only) and how the recording sounded
    # (#278), in PostHog only.
    track(
        f"voice_check_{result.decision}",
        user_id,
        reason=result.check,
        details={
            "seconds": round(time.monotonic() - started, 2),
            "words_passed": content.passed,
            "voice_passed": None if identity is None else identity.passed,
            "liveness_passed": None if liveness is None else liveness.passed,
            "liveness_model": None if embedding is None else embedding.liveness_model,
            "attempts_left": attempts_left,
            "paused": result.decision == "rejected" and attempts_left == 0,
            "format": extension,
            "bytes": len(recording),
            "speech_seconds": None if embedding is None else embedding.speech_seconds,
            "clipped_share": None if embedding is None else embedding.clipped_share,
        },
    )
    if result.decision == "rejected" and attempts_left == 0:
        track("voice_checks_paused", user_id)
    access_token = None
    if result.decision == "approved":
        # Only an approval opens the account: password, voice and liveness.
        # Same session as the token that ran the check: signing out ends both.
        access_token = create_verified_token(user_id, claims["sid"], session_started(claims))
        # The voice-verified token replaces the limited one in the cookie.
        set_session_cookie(response, access_token, config.VERIFIED_TOKEN_MINUTES)
        if not config.TOKEN_IN_RESPONSE_BODY:
            access_token = None
        _record_sign_in(users, user_id)
        logger.info("voice_check_approved user=%s attempt=%s", user_id, attempt_id)
    fallback_required = result.decision == "rejected" and attempts_left == 0
    if not config.VERIFY_CHECK_DETAILS:
        # Only the outcome and what to do next (#112): nothing that says
        # which check failed.
        return VerifyResponse(
            decision=result.decision,
            reason=GENERAL_REASONS[result.decision],
            content=None,
            identity=None,
            liveness=None,
            attempts_left=attempts_left,
            fallback_required=fallback_required,
            access_token=access_token,
        )
    return VerifyResponse(
        decision=result.decision,
        reason=result.reason,
        content=ContentScore(
            passed=content.passed,
            score=content.score,
            matched=content.matched,
            total=content.total,
        ),
        identity=_identity_status(identity),
        liveness=_liveness_status(liveness),
        attempts_left=attempts_left,
        fallback_required=fallback_required,
        access_token=access_token,
    )


def _record_sign_in(users: Collection, user_id: str) -> None:
    """Note this voice-verified sign-in, keeping the one before it so the
    account page can show it. One atomic update, so two approvals at once
    can't leave an older time behind. Best effort: the user has passed every
    check, so a failed write is logged rather than costing them the sign-in."""
    if not ObjectId.is_valid(user_id):
        return
    try:
        users.update_one(
            {"_id": ObjectId(user_id)},
            # A pipeline update reads the old last_verified_at in the same step.
            [{"$set": {"previous_verified_at": "$last_verified_at", "last_verified_at": datetime.now(UTC)}}],
        )
    except PyMongoError as exc:
        logger.warning("sign_in_history_not_saved user=%s reason=%s", user_id, type(exc).__name__)


def _ensure_still_counts(
    revoked: Collection, claims: dict, voiceprints: Collection, user_id: str, version: str | None
) -> None:
    """A 401 if this check's outcome can't count any more: its session has
    ended, or the voiceprint it was compared with has been replaced. The
    second holds even if the replacement's sessions failed to end (#236)."""
    ensure_session_not_ended(revoked, claims, path="/api/verify")
    if voiceprint_version(voiceprints, user_id) != version:
        logger.info("voice_check_outdated user=%s", user_id)
        analytics.record("session_refused", reason="outdated", path="/api/verify")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This sign-in has ended. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _identity_status(identity: IdentityResult | None) -> str:
    if identity is None:
        return "not_enrolled"
    return "passed" if identity.passed else "failed"


def _liveness_status(liveness: LivenessResult | None) -> str:
    if liveness is None:
        return "not_checked"
    return "passed" if liveness.passed else "failed"
