import logging
import time

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

import analytics
import config
import switches
from audio_upload import read_recording
from audit import track
from content_check import ContentResult
from db import (
    get_enroll_prompts_collection,
    get_enrollments_collection,
    get_rate_limits_collection,
    get_users_collection,
    get_voice_failures_collection,
    get_voiceprints_collection,
)
from email_sender import EmailSender, EmailUnavailable, get_optional_email_sender
from email_verification import require_verified_email
from embedding import Embedder, Embedding, get_embedder, timed_embed
from enrollment import (
    INCONSISTENT,
    NOT_LIVE,
    TOO_LOUD,
    TOO_SHORT,
    WRONG_WORDS,
    accepted_samples,
    add_sample,
    count_samples,
    discard_prompts,
    discard_samples,
    issue_prompt,
    sample_problem,
    take_samples,
    use_prompt,
)
from enrollment_window import may_enroll
from identity_check import ServiceMisconfigured
from login_lockout import clear_failures
from rate_limit import count_client_request, count_request
from recovery import clear_grant, in_recovery_session, replaced_email
from schemas import EnrollmentStatus
from security import get_current_user_id, get_token_claims
from sessions import revoke_all, revoke_all_again, revoked_sessions
from transcription import AudioNotUnderstood, Transcriber, get_transcriber, transcribe_and_log
from transcription_budget import reserve_transcription
from voiceprints import build_voiceprint, has_voiceprint, save_voiceprint

router = APIRouter(prefix="/api/enroll", tags=["enroll"])

logger = logging.getLogger("voiceguard.enroll")

# What the user is told when a sample is turned away. Each says how to fix it.
RETRY_MESSAGES = {
    TOO_SHORT: "That recording was too short or too quiet. Please read the whole sentence clearly, "
    "close to your microphone.",
    TOO_LOUD: "That recording was too loud and sounds distorted. Please move a little further "
    "from your microphone and try again.",
    NOT_LIVE: "That recording didn't sound like a live voice. Please read the sentence yourself, "
    "straight into your microphone, not from a recording or a speaker.",
    WRONG_WORDS: "We didn't hear every word of the sentence, in order. Please read the whole sentence "
    "exactly as shown, without skipping any words.",
    INCONSISTENT: "That recording doesn't sound like your earlier ones. Please record it again in the same "
    "quiet place. If this keeps happening, start over.",
}
UNREADABLE_MESSAGE = "We couldn't read that recording. Please record it again."
# A recovery session whose time ran out while it was recording (#20).
RECOVERY_ENDED = "Your time to record a new Voice ID has run out. Please ask for a new code."
NOT_NOW = (
    "Voice ID can only be set up right after creating your account. Please contact the VoiceGuard team to set it up."
)


@router.get("", response_model=EnrollmentStatus)
def enrollment_status(
    user_id: str = Depends(get_current_user_id),
    claims: dict = Depends(get_token_claims),
    users: Collection = Depends(get_users_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
    enrollments: Collection = Depends(get_enrollments_collection),
    prompts: Collection = Depends(get_enroll_prompts_collection),
) -> EnrollmentStatus:
    return _status_for(users, claims, voiceprints, enrollments, prompts, user_id)


@router.post(
    "/samples",
    response_model=EnrollmentStatus,
    # Paused first. Then, before anything else, an unconfirmed email address
    # (#110) gets its own answer, not the "only right after signup" one.
    dependencies=[Depends(switches.require("enrollment")), Depends(require_verified_email)],
)
def add_enrollment_sample(
    request: Request,
    audio: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
    claims: dict = Depends(get_token_claims),
    users: Collection = Depends(get_users_collection),
    rate_limits: Collection = Depends(get_rate_limits_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
    enrollments: Collection = Depends(get_enrollments_collection),
    prompts: Collection = Depends(get_enroll_prompts_collection),
    embed: Embedder | None = Depends(get_embedder),
    transcribe: Transcriber = Depends(get_transcriber),
    voice_failures: Collection = Depends(get_voice_failures_collection),
    revoked=Depends(revoked_sessions),
    send: EmailSender | None = Depends(get_optional_email_sender),
) -> EnrollmentStatus:
    # Replacing a voiceprint needs more than a password: otherwise anyone
    # who learned the password could swap in their own voice and pass the
    # voice check from then on.
    # Per client first, refused or not: one address flooding uploads runs out
    # of its own allowance (the owner, elsewhere, is unaffected).
    count_client_request(rate_limits, "enroll", request, config.ENROLL_CLIENT_LIMIT)
    # The one exception: a session that confirmed an emailed recovery code
    # (#20) may record a new voice over the old one, which keeps working
    # until the new one is complete.
    replacing = has_voiceprint(voiceprints, user_id)
    if replacing and not _recovering(users, claims, user_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Your voice is already enrolled.")
    # Setting the voice needs more than a password, too: only the signup
    # session (or the one-off grace period) may do it. Checked before the
    # count, so refused requests can't use up the owner's allowance.
    if not replacing and not _may_enroll(users, claims, user_id):
        track("enroll_sample_refused", user_id, reason="not_signup_session")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_NOW)
    count_request(
        rate_limits, "enroll", user_id, config.ENROLL_RATE_LIMIT, config.RATE_LIMIT_WINDOW_SECONDS, account=user_id
    )

    # For the dashboards (#278): from upload to decision, as for a voice check.
    started = time.monotonic()
    recording, extension = read_recording(audio)
    size = len(recording)
    # Checked before the model-service call, so a misconfigured server
    # fails straight away instead of after the user has recorded.
    if embed is None:
        raise ServiceMisconfigured("EMBEDDING_SERVICE_URL or EMBEDDING_SERVICE_TOKEN is not set.")
    if not config.VOICEPRINT_KEY:
        raise ServiceMisconfigured("VOICEPRINT_KEY is not set.")

    earlier = accepted_samples(enrollments, user_id)
    try:
        # The answer is checked there (quality measures, a liveness model,
        # the earlier samples' size), so an unusable one counts as such.
        sample = timed_embed(
            embed,
            recording,
            f"sample.{extension}",
            user_id,
            "enroll",
            expected_size=len(earlier[0]) if earlier else None,
            needs_quality=True,
        )
    except AudioNotUnderstood:
        _log(user_id, "unreadable", None, None, None)
        track(
            "enroll_sample_refused",
            user_id,
            reason="unreadable",
            details=_sample_details(started, extension, size, None, len(earlier)),
        )
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=UNREADABLE_MESSAGE)

    problem, similarity = sample_problem(sample, earlier)
    content = None
    if problem is None:
        # The words are checked last: speech-to-text is a paid call, so a
        # sample already turned away for its sound doesn't use one. It counts
        # against the same daily budget as voice checks (#151); a spent
        # budget is a 503 "try later", and nothing about the sample is kept.
        # Taken right before the call, so there's nothing to give back.
        reserve_transcription(rate_limits)
        try:
            transcript = transcribe_and_log(
                transcribe, recording, f"sample.{extension}", user_id, "enroll", logger, purpose="enroll"
            )
        except AudioNotUnderstood:
            _log(user_id, "unreadable", sample, similarity, None)
            track(
                "enroll_sample_refused",
                user_id,
                reason="unreadable",
                details=_sample_details(started, extension, size, sample, len(earlier)),
            )
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=UNREADABLE_MESSAGE)
        content = use_prompt(prompts, user_id, transcript)
        if not content.passed:
            problem = WRONG_WORDS
        if content.total == 0:
            # No current sentence: it expired or was already used.
            analytics.record("passage_refused", user_id, reason="expired_or_used", purpose="enroll")
    # The recording isn't needed past this point and is never stored.
    del recording

    _log(user_id, problem or "accepted", sample, similarity, content)
    if problem is not None:
        track(
            "enroll_sample_refused",
            user_id,
            reason=problem,
            details=_sample_details(started, extension, size, sample, len(earlier)),
        )
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=RETRY_MESSAGES[problem])
    # The grant was checked before the model and speech-to-text calls, which
    # take a while: check it again, so a grant that ran out or was replaced
    # in the meantime can't add to (or finish) the new recording.
    if replacing and not _recovering(users, claims, user_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=RECOVERY_ENDED)
    # Saved first, so "accepted" only reports a stored sample, with the count
    # the database gave back. A sample that passed every check but couldn't
    # be saved still gets its security record (AU-2), as refused.
    try:
        accepted = add_sample(enrollments, user_id, sample.vector)
    except PyMongoError:
        track(
            "enroll_sample_refused",
            user_id,
            reason="not_saved",
            details=_sample_details(started, extension, size, sample, len(earlier)),
        )
        raise
    track(
        "enroll_sample_accepted",
        user_id,
        details=_sample_details(started, extension, size, sample, accepted),
    )

    if accepted >= config.ENROLL_SAMPLES_REQUIRED:
        samples = take_samples(enrollments, user_id)
        # None if a request arriving at the same moment already finished.
        if samples is not None:
            if replacing:
                # Sessions end before the new voice is saved, so a failure
                # in between fails safe: the person signs in again with the
                # old voice, never a new voice with old sessions still on.
                revoke_all(revoked(), user_id)
            # One write: until here the old voiceprint is the one checked.
            save_voiceprint(voiceprints, user_id, build_voiceprint(samples))
            discard_prompts(prompts, user_id)
            logger.info("enrolled user=%s samples=%d replaced=%s", user_id, len(samples), replacing)
            if replacing:
                # And again now that it's saved: a sign-in that started after
                # the first line could have been checked against the old
                # voice, so it ends too (#236). Don't remove either line.
                revoke_all_again(revoked(), user_id, logger, "voiceprint_replaced_second_revoke_failed")
                _finish_replacing(users, voice_failures, send, user_id)
            else:
                track("enrolled", user_id)
    return _status_for(users, claims, voiceprints, enrollments, prompts, user_id)


def _finish_replacing(users: Collection, voice_failures: Collection, send: EmailSender | None, user_id: str) -> None:
    """After a new Voice ID replaces the old one (#20): it never opens the
    account by itself. Every session has already ended, once before the save
    and once after it (#236), so the person signs in again and passes a
    voice check with the new voice; the failed checks that paused them are
    forgotten; the owner is told by email."""
    clear_grant(users, user_id)
    clear_failures(voice_failures, user_id)
    track("voiceprint_replaced", user_id)
    user = users.find_one({"_id": ObjectId(user_id)}, {"email": 1})
    if send is None or user is None:
        logger.warning("voiceprint_replaced_notice_not_sent user=%s reason=not_configured", user_id)
        return
    subject, text = replaced_email()
    try:
        send(user["email"], subject, text, "voice_replaced")
    except EmailUnavailable as exc:
        # The replacement stands; the notice is best effort.
        logger.warning("voiceprint_replaced_notice_not_sent user=%s reason=%s", user_id, type(exc).__name__)


@router.delete("/samples", response_model=EnrollmentStatus)
def start_over(
    user_id: str = Depends(get_current_user_id),
    claims: dict = Depends(get_token_claims),
    users: Collection = Depends(get_users_collection),
    voiceprints: Collection = Depends(get_voiceprints_collection),
    enrollments: Collection = Depends(get_enrollments_collection),
    prompts: Collection = Depends(get_enroll_prompts_collection),
) -> EnrollmentStatus:
    """Throw away the samples given so far. Leaves a finished voiceprint alone."""
    discard_samples(enrollments, user_id)
    return _status_for(users, claims, voiceprints, enrollments, prompts, user_id)


def _recovering(users: Collection, claims: dict, user_id: str) -> bool:
    """Whether this session confirmed a recovery code recently (#20)."""
    fields = {"recovery_sid": 1, "recovery_at": 1}
    user = users.find_one({"_id": ObjectId(user_id)}, fields) if ObjectId.is_valid(user_id) else None
    return in_recovery_session(claims, user)


def _status_for(
    users: Collection, claims: dict, voiceprints: Collection, enrollments: Collection, prompts: Collection, user_id: str
) -> EnrollmentStatus:
    # A recovering session sees its new recording's progress, not the old
    # voiceprint it is replacing.
    if _recovering(users, claims, user_id):
        return _status(voiceprints, enrollments, prompts, user_id, True, replacing=True)
    return _status(voiceprints, enrollments, prompts, user_id, _may_enroll(users, claims, user_id))


def _may_enroll(users: Collection, claims: dict, user_id: str) -> bool:
    fields = {
        "created_at": 1,
        "signup_session_enrollment": 1,
        "email_verified": 1,
        "email_verified_at": 1,
        "email_verified_sid": 1,
    }
    user = users.find_one({"_id": ObjectId(user_id)}, fields) if ObjectId.is_valid(user_id) else None
    return may_enroll(claims, user)


def _status(
    voiceprints: Collection,
    enrollments: Collection,
    prompts: Collection,
    user_id: str,
    can_enroll: bool,
    replacing: bool = False,
) -> EnrollmentStatus:
    required = config.ENROLL_SAMPLES_REQUIRED
    if not replacing and has_voiceprint(voiceprints, user_id):
        return EnrollmentStatus(
            status="enrolled", samples_accepted=required, samples_required=required, prompt=None, can_enroll=False
        )
    accepted = count_samples(enrollments, user_id)
    return EnrollmentStatus(
        status="in_progress" if accepted else "not_started",
        samples_accepted=accepted,
        samples_required=required,
        prompt=issue_prompt(prompts, user_id) if can_enroll else None,
        can_enroll=can_enroll,
        replacing=replacing,
    )


def _log(
    user_id: str,
    outcome: str,
    sample: Embedding | None,
    similarity: float | None,
    content: ContentResult | None,
) -> None:
    # One line per sample, to tune the limits from real recordings. Never
    # the audio, the voice numbers, the sentence or what was heard.
    logger.info(
        "enroll_sample user=%s outcome=%s speech_seconds=%s clipped_share=%s liveness=%s similarity=%s "
        "words=%s extra_words=%s",
        user_id,
        outcome,
        "-" if sample is None else f"{sample.speech_seconds:.2f}",
        "-" if sample is None else f"{sample.clipped_share:.4f}",
        "-" if sample is None or sample.liveness is None else f"{sample.liveness:.3f}",
        "-" if similarity is None else f"{similarity:.3f}",
        "-" if content is None else f"{content.matched}/{content.total}",
        "-" if content is None else content.extra,
    )


def _sample_details(started: float, extension: str, size: int, sample: Embedding | None, accepted: int) -> dict:
    """What the dashboards get about one enrollment sample (#278), PostHog
    only: how it sounded and how far along setup is. Never the similarity."""
    return {
        **analytics.recording_details(started, extension, size, sample),
        "samples_accepted": accepted,
        "samples_required": config.ENROLL_SAMPLES_REQUIRED,
    }
