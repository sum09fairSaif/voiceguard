import logging
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from bson import ObjectId
from pymongo.errors import ServerSelectionTimeoutError

import config
import posthog_queue
from audio_upload import MAX_AUDIO_BYTES
from challenges import create_challenge
from db import get_challenges_collection, get_users_collection
from embedding import Embedding, get_embedder
from identity_check import IdentityUnavailable
from main import app
from security import create_access_token
from transcription import AudioNotUnderstood, TranscriptionUnavailable, get_openai_client, get_transcriber
from voiceprints import save_voiceprint

VERIFY_URL = "/api/verify"
USER_ID = str(ObjectId())
RECORDING = b"pretend this is a few seconds of speech"


def signed_in(user_id=USER_ID):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


@pytest.fixture(autouse=True)
def _account(new_account):
    # Tokens are refused once their account is gone (#194).
    new_account(USER_ID)


class FakeTranscriber:
    # Stands in for Whisper: "hears" whatever the test says and remembers
    # what it was sent.
    def __init__(self, heard="", error=None):
        self.heard = heard
        self.error = error
        self.calls = []

    def __call__(self, audio, filename):
        self.calls.append((audio, filename))
        if self.error:
            raise self.error
        return self.heard


@pytest.fixture
def transcriber():
    fake = FakeTranscriber()
    app.dependency_overrides[get_transcriber] = lambda: fake
    return fake


# Either side of the fake model's threshold (1.0, tests/conftest.py).
LIVE = 2.0
SPOOFED = 0.0


class FakeEmbedder:
    # Stands in for the model service: returns whatever voice and liveness
    # score the test sets and remembers what it was sent.
    def __init__(self, voice=None, error=None):
        self.voice = voice
        self.liveness = LIVE
        self.liveness_model = "aasist-test"
        self.error = error
        self.calls = []

    def __call__(self, audio, filename):
        self.calls.append((audio, filename))
        if self.error:
            raise self.error
        return Embedding(
            vector=self.voice,
            speech_seconds=2.0,
            clipped_share=0.0,
            liveness_model=self.liveness_model,
            liveness=self.liveness,
        )


# Two made-up voices at right angles to each other: similarity 0.
USERS_VOICE = [0.6, 0.8, 0.0]
OTHER_VOICE = [0.0, 0.0, 1.0]


@pytest.fixture
def embedder():
    fake = FakeEmbedder(voice=USERS_VOICE)
    app.dependency_overrides[get_embedder] = lambda: fake
    return fake


@pytest.fixture
def enrolled(voiceprints):
    save_voiceprint(voiceprints, USER_ID, USERS_VOICE)


@pytest.fixture
def attempt(challenges):
    challenge = create_challenge(challenges, USER_ID)
    return {"id": str(challenge["_id"]), "passage": challenge["passage"]}


def submit(client, attempt_id, audio=RECORDING, content_type="audio/webm;codecs=opus", headers=None):
    return client.post(
        VERIFY_URL,
        headers=signed_in() if headers is None else headers,
        files={"audio": ("../../etc/recording.webm", audio, content_type)},
        data={"attempt_id": attempt_id},
    )


def is_unused(challenges, attempt_id):
    return challenges.find_one({"_id": ObjectId(attempt_id)})["used"] is False


# --- The voice check itself -------------------------------------------------


def test_reading_the_passage_without_a_voiceprint_is_not_approved(client, challenges, transcriber, attempt):
    # Speech-to-text may change capitals and punctuation; that still counts.
    transcriber.heard = attempt["passage"].upper().rstrip(".") + "!"
    response = submit(client, attempt["id"])

    assert response.status_code == 200
    assert response.json() == {
        "decision": "incomplete",
        "reason": "The passage was read correctly, but this account has no voiceprint yet.",
        "content": {"passed": True, "score": 1.0, "matched": 6, "total": 6},
        "identity": "not_enrolled",
        "liveness": "not_checked",
        "attempts_left": config.VOICE_MAX_FAILURES,
        "fallback_required": False,
        # Not approved, so no voice-verified token.
        "access_token": None,
    }
    assert not is_unused(challenges, attempt["id"])


def test_wrong_words_are_rejected(client, transcriber, attempt):
    transcriber.heard = "the quick brown fox jumps over"
    response = submit(client, attempt["id"])

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "rejected"
    assert body["reason"] == "The words didn't match the passage."
    assert body["content"]["passed"] is False


def test_recording_reaches_whisper_with_a_safe_filename(client, transcriber, attempt):
    submit(client, attempt["id"])

    # The format comes from the content type; the uploaded filename is ignored.
    assert transcriber.calls == [(RECORDING, "attempt.webm")]


@pytest.mark.parametrize(
    "content_type, filename",
    [("audio/mp4", "attempt.mp4"), ("audio/ogg", "attempt.ogg"), ("audio/wav", "attempt.wav")],
)
def test_other_browser_formats_are_accepted(client, transcriber, attempt, content_type, filename):
    response = submit(client, attempt["id"], content_type=content_type)

    assert response.status_code == 200
    assert transcriber.calls[0][1] == filename


# --- Replay protection: each passage works once, for its owner, in time -----


def test_same_passage_cannot_be_checked_twice(client, transcriber, attempt):
    transcriber.heard = attempt["passage"]
    assert submit(client, attempt["id"]).status_code == 200

    response = submit(client, attempt["id"])

    assert response.status_code == 400
    assert response.json()["detail"] == "This passage has expired or was already used. Please get a new one."


def test_expired_passage_is_refused(client, challenges, transcriber, attempt):
    challenges.update_one(
        {"_id": ObjectId(attempt["id"])},
        {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}},
    )

    assert submit(client, attempt["id"]).status_code == 400
    assert transcriber.calls == []


def test_someone_elses_passage_is_refused(client, challenges, transcriber, attempt, new_account):
    response = submit(client, attempt["id"], headers=signed_in(new_account()))

    assert response.status_code == 400
    assert is_unused(challenges, attempt["id"])


@pytest.mark.parametrize("attempt_id", ["not-an-id", str(ObjectId())], ids=["malformed", "unknown"])
def test_unknown_attempt_is_refused(client, transcriber, attempt_id):
    assert submit(client, attempt_id).status_code == 400


# --- Bad requests are turned away without using up the passage -------------


def test_no_token_is_refused(client, challenges, transcriber, attempt):
    response = submit(client, attempt["id"], headers={})

    assert response.status_code == 401
    assert is_unused(challenges, attempt["id"])


def test_non_audio_upload_is_refused(client, challenges, transcriber, attempt):
    response = submit(client, attempt["id"], content_type="text/plain")

    assert response.status_code == 415
    assert is_unused(challenges, attempt["id"])


def test_oversized_recording_is_refused(client, challenges, transcriber, attempt):
    response = submit(client, attempt["id"], audio=b"x" * (MAX_AUDIO_BYTES + 1))

    assert response.status_code == 413
    assert is_unused(challenges, attempt["id"])
    assert transcriber.calls == []


def test_empty_recording_is_refused(client, challenges, transcriber, attempt):
    response = submit(client, attempt["id"], audio=b"")

    assert response.status_code == 400
    assert is_unused(challenges, attempt["id"])


def test_missing_attempt_id_is_refused(client, transcriber):
    response = client.post(
        VERIFY_URL,
        headers=signed_in(),
        files={"audio": ("recording.webm", RECORDING, "audio/webm")},
    )

    assert response.status_code == 422


# --- Outages ----------------------------------------------------------------


def test_missing_openai_key_returns_503_and_keeps_the_passage(client, challenges, attempt, monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    get_openai_client.cache_clear()
    response = submit(client, attempt["id"])
    get_openai_client.cache_clear()

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are temporarily unavailable. Please try again shortly."
    assert is_unused(challenges, attempt["id"])


def test_transcription_outage_returns_503(client, transcriber, attempt):
    transcriber.error = TranscriptionUnavailable("Speech-to-text request failed.")

    response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are temporarily unavailable. Please try again shortly."


def test_unreadable_recording_asks_for_a_new_passage(client, transcriber, attempt):
    transcriber.error = AudioNotUnderstood("Speech-to-text couldn't read the recording.")

    response = submit(client, attempt["id"])

    assert response.status_code == 422
    assert response.json()["detail"] == "We couldn't process that recording. Please get a new passage and record again."


class UnreachableDatabase:
    def find_one_and_update(self, query, update):
        raise ServerSelectionTimeoutError("database unreachable")


def test_database_outage_returns_503(client, transcriber):
    app.dependency_overrides[get_challenges_collection] = lambda: UnreachableDatabase()

    assert submit(client, str(ObjectId())).status_code == 503


# --- Rate limit and spend log -------------------------------------------------


def test_too_many_checks_are_refused_without_using_the_passage(client, challenges, transcriber, monkeypatch):
    monkeypatch.setattr(config, "VERIFY_RATE_LIMIT", 2)
    for _ in range(2):
        submit(client, str(create_challenge(challenges, USER_ID)["_id"]))
    attempt_id = str(create_challenge(challenges, USER_ID)["_id"])

    response = submit(client, attempt_id)

    assert response.status_code == 429
    assert "Retry-After" in response.headers
    assert len(transcriber.calls) == 2
    assert is_unused(challenges, attempt_id)


def test_each_transcription_is_logged_without_the_words(client, transcriber, attempt, caplog):
    transcriber.heard = attempt["passage"]

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    [line] = [r.getMessage() for r in caplog.records if r.name == "voiceguard.verify"]
    assert line.startswith(f"transcription user={USER_ID} attempt={attempt['id']} ")
    assert f"bytes={len(RECORDING)}" in line
    assert "format=webm" in line
    assert "outcome=ok" in line
    for word in attempt["passage"].split():
        assert word not in line


@pytest.mark.parametrize(
    "error, outcome",
    [
        (AudioNotUnderstood("bad audio"), "unreadable"),
        (TranscriptionUnavailable("down"), "unavailable"),
    ],
    ids=["unreadable", "unavailable"],
)
def test_failed_transcription_is_logged_too(client, transcriber, attempt, caplog, error, outcome):
    transcriber.error = error

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    [line] = [r.getMessage() for r in caplog.records if r.name == "voiceguard.verify"]
    assert f"outcome={outcome}" in line


def test_failed_transcription_logs_what_openai_answered(client, transcriber, attempt, caplog):
    transcriber.error = TranscriptionUnavailable("down", "RateLimitError status=429 code=insufficient_quota")

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    [line] = [r.getMessage() for r in caplog.records if r.name == "voiceguard.verify"]
    assert line.endswith("error=RateLimitError status=429 code=insufficient_quota")


def test_speech_to_text_outage_logs_one_warning_without_private_data(client, transcriber, attempt, caplog):
    transcriber.error = TranscriptionUnavailable("Speech-to-text request failed: RateLimitError status=429.")

    with caplog.at_level(logging.WARNING, logger="voiceguard"):
        response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["detail"]
    [line] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == "voiceguard"]
    assert "path=/api/verify part=speech_to_text" in line
    assert "RateLimitError status=429" in line
    assert "RateLimitError" not in response.text
    for word in attempt["passage"].split():
        assert word not in line
    assert RECORDING.decode() not in caplog.text


def test_missing_openai_key_logs_a_clear_warning(client, attempt, caplog, monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    get_openai_client.cache_clear()

    with caplog.at_level(logging.WARNING, logger="voiceguard"):
        response = submit(client, attempt["id"])
    get_openai_client.cache_clear()

    assert response.status_code == 503
    assert "part=speech_to_text reason=OPENAI_API_KEY is not set." in caplog.text


def test_refused_requests_are_not_logged_as_transcriptions(client, transcriber, attempt, caplog):
    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"], content_type="text/plain")

    assert not [r for r in caplog.records if r.name == "voiceguard.verify"]


# --- Identity check ------------------------------------------------------------


def test_enrolled_user_reading_live_in_their_own_voice_is_approved(client, transcriber, embedder, enrolled, attempt):
    transcriber.heard = attempt["passage"]
    response = submit(client, attempt["id"])

    assert response.status_code == 200
    body = response.json()
    # Approved: a voice-verified token comes back (checked in detail below).
    assert body.pop("access_token")
    assert body == {
        "decision": "approved",
        "reason": "The passage, the voice and liveness all checked out.",
        "content": {"passed": True, "score": 1.0, "matched": 6, "total": 6},
        "identity": "passed",
        "liveness": "passed",
        "attempts_left": config.VOICE_MAX_FAILURES,
        "fallback_required": False,
    }
    assert embedder.calls == [(RECORDING, "attempt.webm")]


def test_different_speaker_is_rejected(client, transcriber, embedder, enrolled, attempt):
    transcriber.heard = attempt["passage"]
    embedder.voice = OTHER_VOICE
    response = submit(client, attempt["id"])

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "rejected"
    assert body["reason"] == "The voice didn't match this account."
    assert body["identity"] == "failed"


def test_identity_and_liveness_scores_are_not_sent_back(client, transcriber, embedder, enrolled, attempt):
    # A score would let someone tune a voice clone until it gets through.
    transcriber.heard = attempt["passage"]
    body = submit(client, attempt["id"]).json()

    assert body["identity"] == "passed"
    assert body["liveness"] == "passed"
    assert set(body) == {
        "decision",
        "reason",
        "content",
        "identity",
        "liveness",
        "attempts_left",
        "fallback_required",
        "access_token",
    }


def test_identity_score_is_logged_for_tuning(client, transcriber, embedder, enrolled, attempt, caplog):
    embedder.voice = [0.6, 0.0, 0.8]  # similarity 0.36 with USERS_VOICE: below the threshold

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    lines = [r.getMessage() for r in caplog.records if r.message.startswith("identity ")]
    assert lines == [f"identity user={USER_ID} attempt={attempt['id']} score=0.360 passed=False"]


def test_user_without_a_voiceprint_is_not_sent_to_the_model_service(client, transcriber, embedder, attempt):
    body = submit(client, attempt["id"]).json()

    assert body["identity"] == "not_enrolled"
    assert body["liveness"] == "not_checked"
    assert embedder.calls == []


def test_unconfigured_model_service_returns_503_and_keeps_the_passage(
    client, challenges, transcriber, enrolled, attempt
):
    app.dependency_overrides[get_embedder] = lambda: None
    response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are temporarily unavailable. Please try again shortly."
    assert is_unused(challenges, attempt["id"])
    assert transcriber.calls == []


def test_missing_voiceprint_key_returns_503_and_keeps_the_passage(
    client, challenges, transcriber, embedder, enrolled, attempt, monkeypatch
):
    monkeypatch.setattr(config, "VOICEPRINT_KEY", "")
    response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert is_unused(challenges, attempt["id"])


def test_model_service_outage_returns_503(client, transcriber, embedder, enrolled, attempt):
    embedder.error = IdentityUnavailable("The model service can't be reached.")

    response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are temporarily unavailable. Please try again shortly."


def test_embedding_from_a_different_model_returns_503(client, transcriber, embedder, enrolled, attempt):
    embedder.voice = [0.1, 0.2]  # not the voiceprint's size

    assert submit(client, attempt["id"]).status_code == 503


def test_recording_the_model_service_cannot_read_asks_for_a_new_passage(
    client, transcriber, embedder, enrolled, attempt
):
    embedder.error = AudioNotUnderstood("The model service couldn't read the recording.")

    response = submit(client, attempt["id"])

    assert response.status_code == 422
    assert response.json()["detail"] == "We couldn't process that recording. Please get a new passage and record again."


# --- Liveness check ------------------------------------------------------------


def test_replay_or_clone_of_the_users_own_voice_is_rejected(client, transcriber, embedder, enrolled, attempt):
    # The veto: the voice matches, but it isn't a live person.
    transcriber.heard = attempt["passage"]
    embedder.liveness = SPOOFED

    body = submit(client, attempt["id"]).json()

    assert body["decision"] == "rejected"
    assert body["reason"] == "The recording didn't sound like a live voice."
    assert body["identity"] == "passed"
    assert body["liveness"] == "failed"


def test_liveness_rejects_even_when_the_voice_is_also_wrong(client, transcriber, embedder, enrolled, attempt):
    transcriber.heard = attempt["passage"]
    embedder.voice = OTHER_VOICE
    embedder.liveness = SPOOFED

    body = submit(client, attempt["id"]).json()

    assert body["decision"] == "rejected"
    assert body["identity"] == "failed"
    assert body["liveness"] == "failed"


def test_score_exactly_at_the_threshold_passes(client, transcriber, embedder, enrolled, attempt):
    transcriber.heard = attempt["passage"]
    embedder.liveness = config.LIVENESS_THRESHOLDS["aasist-test"]

    assert submit(client, attempt["id"]).json()["liveness"] == "passed"


def test_recording_with_nothing_to_judge_fails_liveness(client, transcriber, embedder, enrolled, attempt):
    # A check that couldn't run must not let the attempt through.
    transcriber.heard = attempt["passage"]
    embedder.liveness = None

    body = submit(client, attempt["id"]).json()

    assert body["decision"] == "rejected"
    assert body["liveness"] == "failed"


def test_model_service_without_liveness_returns_503(client, transcriber, embedder, enrolled, attempt):
    # An older model service sends no liveness score at all: that's a
    # server problem, not the user's.
    embedder.liveness_model = None
    embedder.liveness = None

    response = submit(client, attempt["id"])

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are temporarily unavailable. Please try again shortly."


def test_liveness_score_is_logged_for_tuning(client, transcriber, embedder, enrolled, attempt, caplog, monkeypatch):
    monkeypatch.setitem(config.LIVENESS_THRESHOLDS, "aasist-test", 0.5)
    embedder.liveness = 0.25

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    lines = [r.getMessage() for r in caplog.records if r.message.startswith("liveness ")]
    assert lines == [f"liveness user={USER_ID} attempt={attempt['id']} model=aasist-test score=0.250 passed=False"]


def test_missing_liveness_score_is_logged_as_a_dash(client, transcriber, embedder, enrolled, attempt, caplog):
    embedder.liveness = None

    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        submit(client, attempt["id"])

    [line] = [r.getMessage() for r in caplog.records if r.message.startswith("liveness ")]
    assert "score=- passed=False" in line


# --- Failed checks and the lockout (voice_attempts.py) -----------------------

MAX = config.VOICE_MAX_FAILURES


def check(client, challenges, transcriber, embedder, *, words_right=True, voice=USERS_VOICE, user_id=USER_ID):
    """One voice check from a fresh passage."""
    challenge = create_challenge(challenges, user_id)
    transcriber.heard = challenge["passage"] if words_right else "the quick brown fox jumps over"
    embedder.voice = voice
    return submit(client, str(challenge["_id"]), headers=signed_in(user_id))


def test_each_rejection_uses_up_an_attempt(client, challenges, transcriber, embedder, enrolled):
    for left in range(MAX - 1, 0, -1):
        body = check(client, challenges, transcriber, embedder, voice=OTHER_VOICE).json()
        assert body["decision"] == "rejected"
        assert body["attempts_left"] == left
        assert body["fallback_required"] is False


def test_the_last_rejection_asks_for_the_fallback(client, challenges, transcriber, embedder, enrolled):
    for _ in range(MAX - 1):
        check(client, challenges, transcriber, embedder, voice=OTHER_VOICE)

    response = check(client, challenges, transcriber, embedder, voice=OTHER_VOICE)

    # The answer still says why it was rejected; the lockout starts after it.
    assert response.status_code == 200
    assert response.json()["decision"] == "rejected"
    assert response.json()["attempts_left"] == 0
    assert response.json()["fallback_required"] is True


def test_wrong_words_count_as_a_rejection_too(client, challenges, transcriber, embedder, enrolled):
    body = check(client, challenges, transcriber, embedder, words_right=False).json()

    assert body["decision"] == "rejected"
    assert body["attempts_left"] == MAX - 1


def lock(client, challenges, transcriber, embedder):
    for _ in range(MAX):
        check(client, challenges, transcriber, embedder, voice=OTHER_VOICE)


def test_no_new_passage_once_locked(client, challenges, transcriber, embedder, enrolled):
    lock(client, challenges, transcriber, embedder)

    response = client.post("/api/challenge", headers=signed_in())

    assert response.status_code == 423
    assert int(response.headers["Retry-After"]) == config.VOICE_LOCKOUT_SECONDS
    assert "Too many failed voice checks" in response.json()["detail"]


def test_no_check_once_locked_and_the_passage_is_kept(client, challenges, transcriber, embedder, enrolled):
    # A passage made directly, as if fetched before the lockout started.
    lock(client, challenges, transcriber, embedder)
    attempt_id = str(create_challenge(challenges, USER_ID)["_id"])
    calls = len(transcriber.calls)

    response = submit(client, attempt_id)

    assert response.status_code == 423
    assert len(transcriber.calls) == calls  # no paid speech-to-text call
    assert is_unused(challenges, attempt_id)


def test_the_lockout_ends(client, challenges, transcriber, embedder, enrolled, voice_failures):
    lock(client, challenges, transcriber, embedder)
    # As if the lockout and the window had both run out.
    voice_failures.delete_many({})

    assert client.post("/api/challenge", headers=signed_in()).status_code == 201


def test_an_approval_resets_the_count(client, challenges, transcriber, embedder, enrolled):
    for _ in range(MAX - 1):
        check(client, challenges, transcriber, embedder, voice=OTHER_VOICE)

    approved = check(client, challenges, transcriber, embedder).json()
    after = check(client, challenges, transcriber, embedder, voice=OTHER_VOICE).json()

    assert approved["decision"] == "approved"
    assert approved["attempts_left"] == MAX
    assert after["attempts_left"] == MAX - 1


def test_not_being_enrolled_doesnt_count(client, challenges, transcriber, embedder):
    for _ in range(MAX + 1):
        body = check(client, challenges, transcriber, embedder).json()
        assert body["decision"] == "incomplete"
        assert body["attempts_left"] == MAX

    assert client.post("/api/challenge", headers=signed_in()).status_code == 201


def test_an_outage_doesnt_count(client, challenges, transcriber, embedder, enrolled):
    transcriber.error = TranscriptionUnavailable("Speech-to-text request failed.")
    for _ in range(MAX):
        challenge = create_challenge(challenges, USER_ID)
        assert submit(client, str(challenge["_id"])).status_code == 503
    transcriber.error = None

    assert check(client, challenges, transcriber, embedder, voice=OTHER_VOICE).json()["attempts_left"] == MAX - 1


def test_one_users_failures_dont_lock_another(
    client, challenges, transcriber, embedder, enrolled, voiceprints, new_account
):
    other = new_account()
    save_voiceprint(voiceprints, other, USERS_VOICE)
    lock(client, challenges, transcriber, embedder)

    assert client.post("/api/challenge", headers=signed_in(other)).status_code == 201
    body = check(client, challenges, transcriber, embedder, user_id=other).json()
    assert body["decision"] == "approved"


def test_rejections_are_logged_with_what_is_left(client, challenges, transcriber, embedder, enrolled, caplog):
    with caplog.at_level("INFO", logger="voiceguard.verify"):
        check(client, challenges, transcriber, embedder, voice=OTHER_VOICE)

    assert any(f"attempts_left={MAX - 1}" in r.getMessage() for r in caplog.records)


# --- Daily speech-to-text budget ---------------------------------------------


def test_a_spent_budget_refuses_before_the_paid_call(client, transcriber, attempt, challenges, monkeypatch):
    monkeypatch.setattr(config, "TRANSCRIPTION_DAILY_BUDGET", 1)
    transcriber.heard = attempt["passage"]
    assert submit(client, attempt["id"]).status_code == 200
    second = create_challenge(challenges, USER_ID)

    response = submit(client, str(second["_id"]))

    assert response.status_code == 503
    assert response.json()["detail"] == "Voice checks are busy right now. Please try again later."
    assert 0 < int(response.headers["Retry-After"]) <= 24 * 3600
    assert len(transcriber.calls) == 1
    # The user keeps their passage for when the budget is back.
    assert is_unused(challenges, str(second["_id"]))


def test_a_failed_passage_lookup_gives_the_budget_slot_back(client, transcriber, attempt, rate_limits, monkeypatch):
    class Broken:
        def find_one_and_update(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("database unreachable")

    monkeypatch.setattr(config, "TRANSCRIPTION_DAILY_BUDGET", 1)
    app.dependency_overrides[get_challenges_collection] = lambda: Broken()

    assert submit(client, attempt["id"]).status_code == 503
    budget = rate_limits.find_one({"_id": {"$regex": "^transcription-budget:"}})
    assert budget["count"] == 0


def test_requests_that_fail_before_the_paid_call_dont_use_the_budget(client, transcriber, attempt, monkeypatch):
    monkeypatch.setattr(config, "TRANSCRIPTION_DAILY_BUDGET", 1)
    # An unknown passage is refused before any paid call.
    assert submit(client, str(ObjectId())).status_code == 400

    transcriber.heard = attempt["passage"]
    assert submit(client, attempt["id"]).status_code == 200


# --- The voice-verified token -------------------------------------------------


def token_claims(token):
    return jwt.decode(
        token,
        config.JWT_SECRET,
        algorithms=[config.JWT_ALGORITHM],
        audience=config.JWT_AUDIENCE,
        issuer=config.JWT_ISSUER,
    )


def test_an_approved_check_returns_a_voice_verified_token(client, transcriber, embedder, enrolled, attempt):
    transcriber.heard = attempt["passage"]

    token = submit(client, attempt["id"]).json()["access_token"]

    claims = token_claims(token)
    assert claims["sub"] == USER_ID
    assert claims["scope"] == "verified"
    assert claims["amr"] == ["pwd", "voice"]


@pytest.mark.parametrize(
    "setup",
    ["wrong_words", "other_voice", "not_live", "not_enrolled"],
)
def test_anything_but_approval_returns_no_token(client, transcriber, embedder, voiceprints, attempt, setup):
    transcriber.heard = "the quick brown fox jumps over" if setup == "wrong_words" else attempt["passage"]
    if setup != "not_enrolled":
        save_voiceprint(voiceprints, USER_ID, USERS_VOICE)
    if setup == "other_voice":
        embedder.voice = OTHER_VOICE
    if setup == "not_live":
        embedder.liveness = config.LIVENESS_THRESHOLDS["aasist-test"] - 1.0

    body = submit(client, attempt["id"]).json()

    assert body["decision"] != "approved"
    assert body["access_token"] is None


def test_a_failed_sign_in_history_write_still_signs_the_user_in(
    client, users, transcriber, embedder, enrolled, attempt, caplog
):
    class BrokenUsers:
        def find_one(self, *args, **kwargs):
            # Reads still work (the email check, #110); only the write fails.
            return users.find_one(*args, **kwargs)

        def update_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("database unreachable")

    app.dependency_overrides[get_users_collection] = lambda: BrokenUsers()
    transcriber.heard = attempt["passage"]

    with caplog.at_level(logging.WARNING, logger="voiceguard.verify"):
        response = submit(client, attempt["id"])

    assert response.status_code == 200
    assert response.json()["decision"] == "approved"
    assert response.json()["access_token"]
    assert any("sign_in_history_not_saved" in r.getMessage() for r in caplog.records)


def test_an_approval_moves_the_last_sign_in_to_previous(client, users, transcriber, embedder, enrolled, attempt):
    earlier = datetime(2026, 11, 13, 18, 30)
    users.update_one({"_id": ObjectId(USER_ID)}, {"$set": {"last_verified_at": earlier}})
    transcriber.heard = attempt["passage"]

    submit(client, attempt["id"])

    record = users.find_one({"_id": ObjectId(USER_ID)})
    assert record["previous_verified_at"] == earlier
    assert record["last_verified_at"] > earlier


def test_the_voice_verified_token_belongs_to_the_same_sign_in(client, transcriber, embedder, enrolled, attempt):
    limited = create_access_token(USER_ID)
    transcriber.heard = attempt["passage"]

    verified = submit(client, attempt["id"], headers={"Authorization": f"Bearer {limited}"}).json()["access_token"]

    assert token_claims(verified)["sid"] == token_claims(limited)["sid"]
    assert token_claims(verified)["jti"] != token_claims(limited)["jti"]


def test_the_voice_verified_token_keeps_the_sessions_start(client, transcriber, embedder, enrolled, attempt):
    # So ending every session that started before a line also ends a check
    # that finished after it (#236).
    from datetime import UTC, datetime, timedelta

    limited = create_access_token(USER_ID, started=datetime.now(UTC) - timedelta(minutes=10))
    transcriber.heard = attempt["passage"]

    verified = submit(client, attempt["id"], headers={"Authorization": f"Bearer {limited}"}).json()["access_token"]

    assert token_claims(verified)["sst"] == token_claims(limited)["sst"]
    assert token_claims(verified)["sst"] < token_claims(verified)["iat"]


# --- Security events (#167) ----------------------------------------------------


def recorded(audit_events):
    return [(e["event"], e["reason"]) for e in audit_events.find({}, {"_id": 0})]


def test_an_approval_is_recorded_without_scores(client, transcriber, embedder, enrolled, attempt, audit_events):
    transcriber.heard = attempt["passage"]
    submit(client, attempt["id"])

    assert recorded(audit_events) == [("voice_check_approved", None)]
    assert "score" not in str(list(audit_events.find()))


def test_a_rejection_records_which_check_failed(client, transcriber, embedder, enrolled, attempt, audit_events):
    transcriber.heard = attempt["passage"]
    embedder.voice = OTHER_VOICE
    submit(client, attempt["id"])

    assert recorded(audit_events) == [("voice_check_rejected", "voice")]


def test_a_clone_that_fails_both_checks_is_recorded_as_liveness(
    client, transcriber, embedder, enrolled, attempt, audit_events
):
    # Sumehra's review on #168: liveness is the veto, so it's what the user is
    # told and what the record says.
    transcriber.heard = attempt["passage"]
    embedder.voice = OTHER_VOICE
    embedder.liveness = SPOOFED

    body = submit(client, attempt["id"]).json()

    assert body["reason"] == "The recording didn't sound like a live voice."
    assert recorded(audit_events) == [("voice_check_rejected", "liveness")]


def test_an_unenrolled_check_is_recorded_as_incomplete(client, transcriber, attempt, audit_events):
    transcriber.heard = attempt["passage"]
    submit(client, attempt["id"])

    assert recorded(audit_events) == [("voice_check_incomplete", "not_enrolled")]


def test_the_pause_after_too_many_rejections_is_recorded(client, challenges, transcriber, audit_events):
    transcriber.heard = "the quick brown fox jumps over"
    for _ in range(config.VOICE_MAX_FAILURES):
        challenge = create_challenge(challenges, USER_ID)
        submit(client, str(challenge["_id"]))

    names = [event for event, _ in recorded(audit_events)]
    assert names.count("voice_check_rejected") == config.VOICE_MAX_FAILURES
    assert names[-1] == "voice_checks_paused"


# --- Daily cap per account (Sumehra's review on #152) --------------------------


def test_one_account_hits_its_daily_cap_while_the_shared_budget_has_room(
    client, challenges, transcriber, rate_limits, monkeypatch
):
    monkeypatch.setattr(config, "VERIFY_RATE_LIMIT", 100)  # past the hourly limit
    monkeypatch.setattr(config, "VERIFY_DAILY_LIMIT", 2)
    monkeypatch.setattr(config, "TRANSCRIPTION_DAILY_BUDGET", 300)
    transcriber.heard = "the quick brown fox jumps over"

    statuses = []
    for _ in range(3):
        challenge = create_challenge(challenges, USER_ID)
        statuses.append(submit(client, str(challenge["_id"])).status_code)

    assert statuses[:2] == [200, 200]
    assert statuses[2] == 429
    # The refused check never reserved a slot of the shared budget.
    budget = rate_limits.find_one({"_id": {"$regex": "^transcription-budget:"}})
    assert budget["count"] == 2
    assert len(transcriber.calls) == 2


def test_the_daily_cap_is_per_account(client, challenges, transcriber, monkeypatch, new_account):
    monkeypatch.setattr(config, "VERIFY_DAILY_LIMIT", 1)
    transcriber.heard = "the quick brown fox jumps over"
    other = new_account()

    first = create_challenge(challenges, USER_ID)
    assert submit(client, str(first["_id"])).status_code == 200
    second = create_challenge(challenges, other)

    response = submit(client, str(second["_id"]), headers=signed_in(other))

    assert response.status_code == 200


def test_the_daily_cap_resets_each_day(rate_limits):
    from datetime import UTC, datetime, timedelta

    from rate_limit import RateLimited, count_request

    # Noon today: a fixed past date would have expired under the TTL index.
    day = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    count_request(rate_limits, "verify-day", "u1", 1, 24 * 3600, now=day)
    with pytest.raises(RateLimited):
        count_request(rate_limits, "verify-day", "u1", 1, 24 * 3600, now=day)

    count_request(rate_limits, "verify-day", "u1", 1, 24 * 3600, now=day + timedelta(hours=12, seconds=1))


# --- Hiding which check failed (#112) ----------------------------------------


@pytest.fixture
def details_hidden(monkeypatch):
    monkeypatch.setattr(config, "VERIFY_CHECK_DETAILS", False)


def test_details_are_hidden_unless_switched_on():
    # A fresh interpreter without the setting: the live server hides them
    # unless VERIFY_CHECK_DETAILS=true is set on purpose.
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {k: v for k, v in os.environ.items() if k != "VERIFY_CHECK_DETAILS"}
    backend = Path(__file__).resolve().parent.parent
    shown = subprocess.run(
        [sys.executable, "-c", "import config; print(config.VERIFY_CHECK_DETAILS)"],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert shown == "False"


HIDDEN_FIELDS = ("content", "identity", "liveness")


def rejected_by(client, challenges, transcriber, embedder, failing):
    """A rejection caused by one check only: "words", "voice" or "liveness"."""
    challenge = create_challenge(challenges, USER_ID)
    transcriber.heard = "nothing like the passage" if failing == "words" else challenge["passage"]
    embedder.voice = OTHER_VOICE if failing == "voice" else USERS_VOICE
    embedder.liveness = SPOOFED if failing == "liveness" else LIVE
    return submit(client, str(challenge["_id"])).json()


def test_with_details_on_the_answer_says_which_check_failed(client, challenges, transcriber, embedder, enrolled):
    body = rejected_by(client, challenges, transcriber, embedder, "liveness")

    assert body["liveness"] == "failed"
    assert body["identity"] == "passed"
    assert body["content"]["passed"] is True


def test_with_details_off_a_rejection_never_says_which_check_failed(
    client, challenges, transcriber, embedder, enrolled, details_hidden
):
    answers = [rejected_by(client, challenges, transcriber, embedder, f) for f in ("words", "voice", "liveness")]

    for body in answers:
        assert body["decision"] == "rejected"
        assert all(body[field] is None for field in HIDDEN_FIELDS)
    # Apart from the attempts left, the three answers are the same.
    same = [{k: v for k, v in body.items() if k not in ("attempts_left", "fallback_required")} for body in answers]
    assert same[0] == same[1] == same[2]
    for word in ("words", "passage", "voice", "live", "recording"):
        assert word not in answers[0]["reason"].replace("new passage", "")


def test_with_details_off_an_approval_still_signs_in(client, transcriber, embedder, enrolled, attempt, details_hidden):
    transcriber.heard = attempt["passage"]

    body = submit(client, attempt["id"]).json()

    assert body["decision"] == "approved"
    assert body["access_token"]
    assert all(body[field] is None for field in HIDDEN_FIELDS)


def test_with_details_off_an_unenrolled_account_is_told_to_set_up_voice_id(
    client, transcriber, attempt, details_hidden
):
    transcriber.heard = attempt["passage"]

    body = submit(client, attempt["id"]).json()

    assert body["decision"] == "incomplete"
    assert "Voice ID" in body["reason"]
    assert all(body[field] is None for field in HIDDEN_FIELDS)


def test_with_details_off_the_retry_and_pause_still_work(
    client, challenges, transcriber, embedder, enrolled, details_hidden
):
    answers = [
        rejected_by(client, challenges, transcriber, embedder, "voice") for _ in range(config.VOICE_MAX_FAILURES)
    ]

    assert [body["attempts_left"] for body in answers] == list(range(config.VOICE_MAX_FAILURES - 1, -1, -1))
    assert answers[-1]["fallback_required"] is True


def test_the_log_still_says_which_check_failed(
    client, challenges, transcriber, embedder, enrolled, details_hidden, caplog
):
    with caplog.at_level(logging.INFO, logger="voiceguard.verify"):
        rejected_by(client, challenges, transcriber, embedder, "words")

    rejected = [r.getMessage() for r in caplog.records if r.getMessage().startswith("voice_check_rejected")]
    assert len(rejected) == 1
    assert "words_passed=False" in rejected[0]
    assert "nothing like the passage" not in caplog.text


@pytest.mark.parametrize("reading", ["the passage", "wrong words"])
def test_a_check_whose_session_ended_while_it_ran_counts_for_nothing(
    client, transcriber, embedder, enrolled, attempt, revoked, voice_failures, monkeypatch, reading
):
    # A new Voice ID (#20) or a password reset ends every session while the
    # check is running (#236): it may have used the old voiceprint, so no
    # token comes back, and a rejection doesn't pause the checks again.
    import routers.verify
    from sessions import revoke_all

    real_decide = routers.verify.decide

    def decide_just_after_a_replacement(*args, **kwargs):
        revoke_all(revoked, USER_ID)
        return real_decide(*args, **kwargs)

    monkeypatch.setattr(routers.verify, "decide", decide_just_after_a_replacement)
    transcriber.heard = attempt["passage"] if reading == "the passage" else "the quick brown fox jumps over"

    response = submit(client, attempt["id"])

    assert response.status_code == 401
    assert response.json()["detail"] == "This sign-in has ended. Please sign in again."
    assert "set-cookie" not in response.headers
    assert voice_failures.count_documents({}) == 0


@pytest.mark.parametrize("reading", ["the passage", "wrong words"])
def test_a_check_against_a_voiceprint_replaced_while_it_ran_counts_for_nothing(
    client, transcriber, embedder, enrolled, attempt, voiceprints, voice_failures, monkeypatch, reading
):
    # The replacement saved the new voice but failed to end the sessions
    # afterwards (#236): the check still can't count, since it compared
    # against the old voiceprint.
    import routers.verify

    real_decide = routers.verify.decide

    def decide_just_after_a_new_voice_is_saved(*args, **kwargs):
        save_voiceprint(voiceprints, USER_ID, OTHER_VOICE)
        return real_decide(*args, **kwargs)

    monkeypatch.setattr(routers.verify, "decide", decide_just_after_a_new_voice_is_saved)
    transcriber.heard = attempt["passage"] if reading == "the passage" else "the quick brown fox jumps over"

    response = submit(client, attempt["id"])

    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert voice_failures.count_documents({}) == 0


def test_a_rejection_counted_just_after_a_replacement_is_taken_back(
    client, transcriber, embedder, enrolled, attempt, revoked, voiceprints, voice_failures, monkeypatch
):
    # The narrow order (#236): the check finds its session still live, then
    # the replacement saves, ends every session and clears the failed
    # checks, and only then is the rejection counted. It mustn't stay.
    import routers.verify
    from login_lockout import clear_failures, failure_count
    from sessions import revoke_all

    real_record = routers.verify.record_outcome

    def replaced_just_before_counting(*args, **kwargs):
        save_voiceprint(voiceprints, USER_ID, OTHER_VOICE)
        revoke_all(revoked, USER_ID)
        clear_failures(voice_failures, USER_ID)
        return real_record(*args, **kwargs)

    monkeypatch.setattr(routers.verify, "record_outcome", replaced_just_before_counting)
    transcriber.heard = "the quick brown fox jumps over"

    response = submit(client, attempt["id"])

    assert response.status_code == 401
    assert failure_count(voice_failures, USER_ID) == 0


# --- Dashboard details (#278): PostHog only, never a score -------------------


@pytest.fixture
def posthog(monkeypatch):

    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: queued.append(args))
    return queued


def _sent(posthog, event):
    return [extra for name, _user, _reason, extra in posthog if name == event]


def test_an_approval_sends_which_checks_passed_and_how_it_sounded(
    client, transcriber, embedder, enrolled, attempt, posthog
):
    transcriber.heard = attempt["passage"]
    submit(client, attempt["id"])

    (details,) = _sent(posthog, "voice_check_approved")
    seconds = details.pop("seconds")
    assert 0 <= seconds < 5
    assert details == {
        "words_passed": True,
        "voice_passed": True,
        "liveness_passed": True,
        "liveness_model": "aasist-test",
        "attempts_left": config.VOICE_MAX_FAILURES,
        "paused": False,
        "format": "webm",
        "bytes": len(RECORDING),
        "speech_seconds": 2.0,
        "clipped_share": 0.0,
    }
    assert {e["purpose"] for e in _sent(posthog, "model_service_call")} == {"verify"}
    assert {e["outcome"] for e in _sent(posthog, "speech_to_text_call")} == {"ok"}


def test_a_liveness_rejection_says_which_check_failed_but_not_the_score(
    client, transcriber, embedder, enrolled, attempt, posthog
):
    transcriber.heard = attempt["passage"]
    embedder.liveness = SPOOFED
    submit(client, attempt["id"])

    (details,) = _sent(posthog, "voice_check_rejected")
    assert details["liveness_passed"] is False
    assert details["attempts_left"] == config.VOICE_MAX_FAILURES - 1
    assert not {"score", "liveness", "similarity", "liveness_score"} & set(details)


def test_without_a_voice_id_the_voice_and_liveness_checks_are_unknown(client, transcriber, attempt, posthog):
    transcriber.heard = attempt["passage"]
    submit(client, attempt["id"])

    (details,) = _sent(posthog, "voice_check_incomplete")
    assert details["voice_passed"] is None
    assert details["liveness_passed"] is None
    assert details["speech_seconds"] is None
    assert _sent(posthog, "model_service_call") == []


def test_a_model_service_outage_is_recorded_as_unavailable(client, transcriber, enrolled, attempt, posthog):
    transcriber.heard = attempt["passage"]
    broken = FakeEmbedder(voice=USERS_VOICE, error=IdentityUnavailable("down"))
    app.dependency_overrides[get_embedder] = lambda: broken
    submit(client, attempt["id"])

    (call,) = _sent(posthog, "model_service_call")
    assert call["outcome"] == "unavailable"
    assert call["purpose"] == "verify"


def test_a_used_passage_is_recorded_as_refused(client, transcriber, attempt, posthog):
    transcriber.heard = attempt["passage"]
    submit(client, attempt["id"])
    submit(client, attempt["id"])

    assert _sent(posthog, "passage_refused") == [{"reason": "used", "purpose": "verify"}]


def test_a_refused_passage_isnt_looked_up_when_nothing_is_sent(client, transcriber, attempt, monkeypatch):
    # Saying why takes a database read: none when PostHog is off.
    import routers.verify

    looked_up = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "")
    monkeypatch.setattr(routers.verify, "refusal_reason", lambda *args: looked_up.append(args) or "used")
    submit(client, attempt["id"])

    assert submit(client, attempt["id"]).status_code == 400
    assert looked_up == []
