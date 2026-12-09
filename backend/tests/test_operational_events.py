"""Operational events for the dashboard (#278): how the outside services,
emails and voice checks behave. PostHog only, never our own collection,
and nothing personal or any score."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import jwt
import mongomock
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.errors import ServerSelectionTimeoutError

import audit
import client_address
import config
import email_sender
import embedding
import main
import switches
import transcription
from audit import FIELD_KINDS, MEASURES, VOICE_CHECK_DETAILS, hashed, measure, track
from challenges import create_challenge, refusal_reason, use_challenge
from email_sender import EmailUnavailable, send_email
from embedding import get_embedder
from identity_check import IdentityUnavailable
from main import app
from routers import verify as verify_route
from security import create_access_token
from tests.test_verify import LIVE, SPOOFED, USERS_VOICE, FakeEmbedder, FakeTranscriber
from transcription import get_transcriber
from voiceprints import save_voiceprint

USER_ID = str(ObjectId())


@pytest.fixture
def sent(monkeypatch, audit_events):
    """What would go to PostHog, as (event, user, properties). Nothing leaves
    the machine."""
    # After audit_events (which empties the key), so the key set here holds.
    captured = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    # True: queued, as the real queue says when it has room.
    monkeypatch.setattr(audit, "_enqueue", lambda *args: captured.append(args) or True)
    monkeypatch.setattr(audit, "_last_warned", {})
    monkeypatch.setattr(audit, "_burst", {})
    return captured


def named(sent, event):
    return [properties for name, _, properties in sent if name == event]


def signed_in(user_id=USER_ID):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


# --- The schema --------------------------------------------------------------


def test_nothing_is_sent_without_a_posthog_key(monkeypatch):
    captured = []
    monkeypatch.setattr(audit, "_enqueue", lambda *args: captured.append(args))

    measure("email_sent", purpose="password_reset")

    assert captured == []


def test_an_event_goes_to_posthog_with_its_fields(sent):
    measure("speech_to_text_call", USER_ID, purpose="verify", outcome="ok", duration_ms=840, model="whisper-1")

    assert sent == [
        (
            "speech_to_text_call",
            hashed(USER_ID),
            {"purpose": "verify", "outcome": "ok", "duration_ms": 840, "model": "whisper-1"},
        )
    ]


def test_operational_events_are_never_saved_in_our_own_collection(sent, audit_events):
    measure("email_sent", purpose="password_reset")

    assert audit_events.count_documents({}) == 0


def test_an_unknown_event_is_refused(sent, caplog):
    measure("something_made_up", reason="x")

    assert sent == []
    assert "where=unknown_event" in caplog.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("purpose", "sam@example.com"),  # an email address isn't a code word
        ("purpose", "a whole sentence the user said"),  # nor is a sentence
        ("purpose", "x" * 65),  # nor anything long
        ("duration_ms", True),  # a yes/no isn't a count
        ("duration_ms", -5),
        ("duration_ms", 1.5),
        ("score", 1.27),  # not a field any event takes
        ("email", "sam@example.com"),
    ],
)
def test_a_field_of_the_wrong_kind_is_dropped_and_logged_by_name_only(sent, caplog, field, value):
    measure("email_sent", **{"purpose": "password_reset", field: value})

    [properties] = named(sent, "email_sent")
    assert field not in properties
    assert f"analytics_field_dropped event=email_sent field={field}" in caplog.text
    assert str(value) not in caplog.text


def test_every_field_an_event_takes_has_a_kind():
    for fields in MEASURES.values():
        assert fields <= set(FIELD_KINDS)
    assert set(VOICE_CHECK_DETAILS) <= set(FIELD_KINDS)


def test_no_field_holds_a_score_or_personal_data():
    banned = ("score", "email", "address", "ip", "token", "password", "transcript", "passage", "name")
    for field in FIELD_KINDS:
        assert not any(word in field.split("_") for word in banned), field


def test_numbers_are_rounded(sent):
    track("voice_check_approved", USER_ID, details={"speech_seconds": 2.123456, "clipped_share": 0.0001234})

    [properties] = named(sent, "voice_check_approved")
    assert properties["speech_seconds"] == 2.123
    assert properties["clipped_share"] == 0.0


def test_recording_never_fails_the_caller(monkeypatch, caplog):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def broken(*args):
        raise RuntimeError("queue broken")

    monkeypatch.setattr(audit, "_enqueue", broken)

    measure("email_sent", purpose="password_reset")  # no exception

    assert "audit_not_recorded where=posthog event=email_sent" in caplog.text


def test_a_health_warning_goes_once_in_a_while_not_with_every_request(sent, monkeypatch):
    for _ in range(5):
        measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")
    measure("switch_unreadable", switch="enrollment", error="ServerSelectionTimeoutError")

    assert len(named(sent, "switch_unreadable")) == 2

    # And again once the quiet time is over.
    later = audit.time.monotonic() + audit.HEALTH_EVERY_SECONDS + 1
    monkeypatch.setattr(audit.time, "monotonic", lambda: later)
    measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")

    assert len(named(sent, "switch_unreadable")) == 3


def test_a_flood_of_refused_requests_cant_fill_the_queue(sent, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(audit.time, "monotonic", lambda: clock["now"])
    # Neither a new path nor a new reason each time gets around it: the limit
    # is per event, so a flood across every reason still can't fill the queue.
    reasons = ["other_site", "invalid", "expired", "ended", "account_gone", "outdated"]
    for i in range(audit.BURST_LIMIT + 40):
        measure("session_refused", reason=reasons[i % len(reasons)], path=f"/x{i}")

    assert len(named(sent, "session_refused")) == audit.BURST_LIMIT
    # Other events have their own allowance.
    measure("service_unavailable", part="database", path="/api/me")
    assert len(named(sent, "service_unavailable")) == 1

    # The next minute starts afresh.
    clock["now"] += 60
    measure("session_refused", reason="other_site", path="/api/me")
    assert len(named(sent, "session_refused")) == audit.BURST_LIMIT + 1


def test_a_health_warning_dropped_from_a_full_queue_doesnt_silence_the_next(monkeypatch):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(audit, "_last_warned", {})
    tries = []
    room = {"queue_has_room": False}
    monkeypatch.setattr(audit, "_enqueue", lambda *args: tries.append(args) or room["queue_has_room"])

    measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")
    room["queue_has_room"] = True
    measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")
    measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")

    # The first was dropped, so the second still went; then it's quiet.
    assert len(tries) == 2


def test_an_event_dropped_from_a_full_queue_doesnt_use_up_the_minutes_allowance(monkeypatch):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(audit, "_burst", {})
    monkeypatch.setattr(audit.time, "monotonic", lambda: 1000.0)
    queued = []
    room = {"queue_has_room": False}

    def enqueue(*args):
        if room["queue_has_room"]:
            queued.append(args)
        return room["queue_has_room"]

    monkeypatch.setattr(audit, "_enqueue", enqueue)

    # A full queue drops these: none of them counts towards the limit.
    for _ in range(audit.BURST_LIMIT):
        measure("session_refused", reason="invalid", path="/api/me")
    room["queue_has_room"] = True
    for _ in range(audit.BURST_LIMIT + 5):
        measure("session_refused", reason="invalid", path="/api/me")

    assert len(queued) == audit.BURST_LIMIT


def test_a_health_warnings_error_name_doesnt_make_it_a_new_kind(sent):
    measure("switch_unreadable", switch="signups", error="ServerSelectionTimeoutError")
    measure("switch_unreadable", switch="signups", error="AutoReconnect")

    assert len(named(sent, "switch_unreadable")) == 1


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_number_that_isnt_valid_json_is_dropped(sent, value):
    track("voice_check_approved", USER_ID, details={"speech_seconds": value, "voice_passed": True})

    assert named(sent, "voice_check_approved") == [{"reason": None, "voice_passed": True}]


def test_other_events_are_never_held_back(sent):
    for _ in range(5):
        measure("email_sent", purpose="password_reset")

    assert len(named(sent, "email_sent")) == 5


# --- A voice check's detail --------------------------------------------------


def test_a_voice_checks_detail_goes_to_posthog_only(sent, audit_events):
    track("voice_check_rejected", USER_ID, reason="words", details={"words_passed": False, "liveness_passed": False})

    [record] = audit_events.find({}, {"_id": 0})
    assert set(record) == {"at", "event", "user", "reason", "expires_at"}
    [properties] = named(sent, "voice_check_rejected")
    assert properties == {"reason": "words", "words_passed": False, "liveness_passed": False}


def test_other_security_events_take_no_detail(sent):
    track("login_failed", USER_ID, reason="wrong_password", details={"words_passed": False})

    assert named(sent, "login_failed") == [{"reason": "wrong_password"}]


def test_a_voice_check_detail_that_isnt_listed_is_dropped(sent, caplog):
    track("voice_check_approved", USER_ID, details={"liveness_score": 1.27, "voice_passed": True})

    assert named(sent, "voice_check_approved") == [{"reason": None, "voice_passed": True}]
    assert "field=liveness_score" in caplog.text


# --- Through the voice-check route ---------------------------------------------


@pytest.fixture
def voice_check(client, challenges, voiceprints, new_account, monkeypatch):
    """An enrolled account, a fresh passage, and fake speech-to-text and
    model service. Returns a function that runs one voice check."""
    new_account(USER_ID)
    save_voiceprint(voiceprints, USER_ID, USERS_VOICE)
    transcriber = FakeTranscriber()
    embedder = FakeEmbedder(voice=USERS_VOICE)
    # A clock the fakes move on: speech-to-text takes 0.8 s, the model
    # service 1.5 s, so each duration can be checked exactly.
    clock = SimpleNamespace(now=100.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    for module in (transcription, embedding, verify_route):
        monkeypatch.setattr(module, "time", fake_time)

    def slow(fake, seconds):
        def call(audio, filename):
            clock.now += seconds
            return fake(audio, filename)

        return call

    app.dependency_overrides[get_transcriber] = lambda: slow(transcriber, 0.8)
    app.dependency_overrides[get_embedder] = lambda: slow(embedder, 1.5)

    def run(said=None, liveness=LIVE, attempt_id=None):
        if attempt_id is None:
            challenge = create_challenge(challenges, USER_ID)
            attempt_id = str(challenge["_id"])
            transcriber.heard = challenge["passage"] if said is None else said
        embedder.liveness = liveness
        return client.post(
            "/api/verify",
            headers=signed_in(),
            files={"audio": ("recording.webm", b"x" * 4096, "audio/webm")},
            data={"attempt_id": attempt_id},
        )

    run.transcriber = transcriber
    run.embedder = embedder
    return run


def test_an_approved_check_records_each_check_and_the_recording(sent, voice_check):
    assert voice_check().json()["decision"] == "approved"

    [properties] = named(sent, "voice_check_approved")
    assert properties["words_passed"] is properties["voice_passed"] is properties["liveness_passed"] is True
    assert properties["paused"] is False
    assert properties["attempts_left"] == config.VOICE_MAX_FAILURES
    assert properties["format"] == "webm"
    assert properties["recording_kb"] == 4
    assert properties["speech_seconds"] == 2.0
    assert properties["clipped_share"] == 0.0
    assert properties["liveness_model"] == "aasist-test"
    # Both calls, and nothing else that takes time here.
    assert properties["duration_ms"] == 800 + 1500


def test_a_replay_that_fails_the_words_and_liveness_shows_both(sent, voice_check):
    # The security event's reason names only the check that decided it.
    assert voice_check(said="something else entirely", liveness=SPOOFED).json()["decision"] == "rejected"

    [properties] = named(sent, "voice_check_rejected")
    assert properties["reason"] == "words"
    assert properties["words_passed"] is False
    assert properties["liveness_passed"] is False
    assert properties["voice_passed"] is True
    assert properties["attempts_left"] == config.VOICE_MAX_FAILURES - 1


def test_the_check_that_pauses_voice_checks_says_so(sent, voice_check):
    for _ in range(config.VOICE_MAX_FAILURES):
        voice_check(said="something else entirely")

    paused = [p["paused"] for p in named(sent, "voice_check_rejected")]
    assert paused == [False] * (config.VOICE_MAX_FAILURES - 1) + [True]


def test_a_voice_check_sends_no_score(sent, voice_check):
    voice_check(liveness=1.2345)

    for _, user, properties in sent:
        assert user != USER_ID
        for value in properties.values():
            assert value != 1.2345 and value != 1.235
        assert not any("score" in key for key in properties)


def test_each_service_call_records_its_outcome_and_duration(sent, voice_check):
    voice_check()

    [stt] = named(sent, "speech_to_text_call")
    assert stt["purpose"] == "verify" and stt["outcome"] == "ok" and stt["format"] == "webm"
    assert stt["model"] == config.WHISPER_MODEL and stt["duration_ms"] == 800
    [model] = named(sent, "model_service_call")
    assert model["purpose"] == "verify" and model["outcome"] == "ok"
    assert model["liveness_model"] == "aasist-test" and model["duration_ms"] == 1500


def test_a_model_service_outage_is_recorded_as_a_call_and_an_outage(sent, voice_check):
    voice_check.embedder.error = IdentityUnavailable("down")

    assert voice_check().status_code == 503

    [model] = named(sent, "model_service_call")
    assert model["outcome"] == "unavailable" and model["liveness_model"] is None
    assert named(sent, "service_unavailable") == [{"part": "voice_model", "path": "/api/verify"}]


def test_a_used_passage_is_recorded_with_why(sent, voice_check, challenges):
    challenge = create_challenge(challenges, USER_ID)
    voice_check.transcriber.heard = challenge["passage"]
    assert voice_check(attempt_id=str(challenge["_id"])).status_code == 200

    assert voice_check(attempt_id=str(challenge["_id"])).status_code == 400

    assert named(sent, "passage_refused") == [{"reason": "used"}]


def test_an_expired_passage_is_told_apart_until_the_database_deletes_it():
    # MongoDB deletes expired passages within about a minute (the TTL
    # index), after which one counts as not_found. A collection without that
    # index shows the moment before.
    store = mongomock.MongoClient()["voiceguard_test"]["challenges_no_ttl"]
    challenge = create_challenge(store, USER_ID)
    store.update_one({"_id": challenge["_id"]}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(1)}})

    assert use_challenge(store, str(challenge["_id"]), USER_ID) is None
    assert refusal_reason(store, str(challenge["_id"]), USER_ID) == "expired"
    # Someone else's passage is as good as none.
    assert refusal_reason(store, str(challenge["_id"]), str(ObjectId())) == "not_found"
    assert refusal_reason(store, "not-an-id", USER_ID) == "not_found"


def test_a_passage_reason_the_database_cant_give_is_unknown():
    class Unreachable:
        def find_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("down")

    assert refusal_reason(Unreachable(), str(ObjectId()), USER_ID) == "unknown"


def test_a_passage_that_ran_out_and_was_then_replaced_counts_as_expired():
    store = mongomock.MongoClient()["voiceguard_test"]["challenges_no_ttl_2"]
    first = create_challenge(store, USER_ID)
    store.update_one({"_id": first["_id"]}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(1)}})
    create_challenge(store, USER_ID)  # replaces the first, already run out

    assert refusal_reason(store, str(first["_id"]), USER_ID) == "expired"


def test_a_replaced_or_unknown_passage_is_recorded_with_why(sent, voice_check, challenges):
    first = create_challenge(challenges, USER_ID)
    create_challenge(challenges, USER_ID)  # asking again cancels the first

    voice_check(attempt_id=str(first["_id"]))
    voice_check(attempt_id=str(ObjectId()))

    assert named(sent, "passage_refused") == [{"reason": "replaced"}, {"reason": "not_found"}]


# --- Outages -------------------------------------------------------------------


def test_a_database_outage_is_recorded(sent, client, monkeypatch, new_account):
    new_account(USER_ID)

    def down(*args, **kwargs):
        raise ServerSelectionTimeoutError("down")

    monkeypatch.setattr("routers.challenge.create_challenge", down)

    assert client.post("/api/challenge", headers=signed_in()).status_code == 503

    assert named(sent, "service_unavailable") == [{"part": "database", "path": "/api/challenge"}]


def test_a_paused_part_is_recorded_as_a_503_on_purpose(sent, client, monkeypatch, new_account):
    new_account(USER_ID)
    monkeypatch.setattr(config, "VOICE_CHECKS_ENABLED", False)

    assert client.post("/api/challenge", headers=signed_in()).status_code == 503

    assert named(sent, "service_unavailable") == [{"part": "paused_voice_checks", "path": "/api/challenge"}]


def test_a_missing_setting_is_told_apart_from_a_service_thats_down(sent, voice_check):
    voice_check.embedder.error = IdentityUnavailable("EMBEDDING_SERVICE_URL or EMBEDDING_SERVICE_TOKEN is not set.")

    assert voice_check().status_code == 503

    assert named(sent, "service_unavailable") == [{"part": "not_configured", "path": "/api/verify"}]


def test_email_not_set_up_is_recorded_as_an_outage(sent, client, monkeypatch):
    monkeypatch.setattr(config, "EMAIL_VERIFICATION_REQUIRED", True)
    response = client.post(
        "/api/auth/signup",
        json={"full_name": "Sam Doe", "email": "sam@example.com", "password": "correct-horse-battery"},
    )

    assert response.status_code == 503
    # Not set up at all: a missing setting, not an email outage.
    assert named(sent, "service_unavailable") == [{"part": "not_configured", "path": "/api/auth/signup"}]


# --- Emails ----------------------------------------------------------------------


@pytest.fixture
def resend(monkeypatch):
    answers = {"response": httpx.Response(200, json={"id": "abc"}), "error": None}

    def handle(request):
        if answers["error"]:
            raise answers["error"]
        return answers["response"]

    real_client = httpx.Client
    monkeypatch.setattr(
        email_sender.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs)
    )
    return answers


def email(purpose="password_reset"):
    send_email("re_key", "VoiceGuard <noreply@example.com>", "sam@example.com", "Subject", "Body 123456", purpose)


def test_a_sent_email_is_recorded_by_purpose_only(sent, resend):
    email()

    assert named(sent, "email_sent") == [{"purpose": "password_reset"}]
    assert "sam@example.com" not in str(sent) and "123456" not in str(sent)


def test_an_email_the_provider_refused_is_recorded_with_why(sent, resend):
    resend["response"] = httpx.Response(422, json={"name": "validation_error"})

    with pytest.raises(EmailUnavailable):
        email("voice_recovery")

    assert named(sent, "email_not_sent") == [{"purpose": "voice_recovery", "reason": "refused_422"}]


def test_an_email_that_couldnt_reach_the_provider_is_recorded(sent, resend):
    resend["error"] = httpx.ConnectError("unreachable")

    with pytest.raises(EmailUnavailable):
        email("account_deleted")

    assert named(sent, "email_not_sent") == [{"purpose": "account_deleted", "reason": "unreachable"}]


def test_a_notice_skipped_because_email_isnt_set_up_is_recorded(sent):
    email_sender.not_sent("voice_replaced", "not_configured")

    assert named(sent, "email_not_sent") == [{"purpose": "voice_replaced", "reason": "not_configured"}]


def test_an_email_for_an_account_is_recorded_under_its_stand_in(sent, resend):
    send_email(
        "re_key", "VoiceGuard <noreply@example.com>", "sam@example.com", "Subject", "Body", "voice_recovery",
        user_id=USER_ID,
    )

    assert [(user, props) for name, user, props in sent if name == "email_sent"] == [
        (hashed(USER_ID), {"purpose": "voice_recovery"})
    ]


def test_an_email_that_didnt_go_is_recorded_under_the_accounts_stand_in(sent, resend):
    resend["error"] = httpx.ConnectError("unreachable")

    with pytest.raises(EmailUnavailable):
        send_email("re_key", "s", "sam@example.com", "Subject", "Body", "account_deleted", user_id=USER_ID)
    email_sender.not_sent("voice_replaced", "not_configured", USER_ID)

    assert [user for name, user, _ in sent if name == "email_not_sent"] == [hashed(USER_ID), hashed(USER_ID)]


# --- Health warnings -------------------------------------------------------------


def test_an_unreadable_switch_is_recorded(sent, monkeypatch):
    monkeypatch.setattr(switches, "_cache", {})

    class Unreachable:
        def find_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("down")

    switches.is_on("voice_checks", lambda: Unreachable(), now=0.0)

    assert named(sent, "switch_unreadable") == [{"switch": "voice_checks", "error": "ServerSelectionTimeoutError"}]


def test_a_missing_client_address_is_recorded(sent, monkeypatch):
    from starlette.requests import Request

    monkeypatch.setattr(config, "CLIENT_IP_SOURCE", "cf-connecting-ip")
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("10.0.0.1", 1)})

    assert client_address.client_address(request) is None

    assert named(sent, "client_address_missing") == [{"header_source": "cf-connecting-ip"}]


def test_a_security_event_the_database_didnt_save_is_recorded(sent, monkeypatch):
    class Unreachable:
        def insert_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("down")

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())

    track("login_failed", USER_ID, reason="wrong_password")

    assert named(sent, "audit_not_recorded") == [
        {"where": "database", "error": "ServerSelectionTimeoutError", "event": "login_failed"}
    ]
    # PostHog still gets the security event itself.
    assert named(sent, "login_failed") == [{"reason": "wrong_password"}]


# --- Start-up --------------------------------------------------------------------


def test_the_api_records_its_start_with_the_deployed_commit(sent, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef0123456789abcdef01234567")

    with TestClient(app):
        pass

    assert named(sent, "api_started") == [{"version": "0123456"}]


def test_off_render_the_version_is_local(monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)

    assert main.deployed_version() == "local"


# --- Refused sessions --------------------------------------------------------------


def test_an_expired_session_is_recorded_with_why(sent, client, new_account):
    new_account(USER_ID)
    expired = jwt.encode(
        {
            "sub": USER_ID,
            "exp": datetime.now(UTC) - timedelta(minutes=1),
            "jti": "j",
            "sid": "s",
            "iss": config.JWT_ISSUER,
            "aud": config.JWT_AUDIENCE,
        },
        config.JWT_SECRET,
        algorithm=config.JWT_ALGORITHM,
    )

    assert client.get("/api/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    assert named(sent, "session_refused") == [{"reason": "expired", "path": "/api/me"}]


def test_an_invalid_session_is_recorded_without_the_token(sent, client):
    assert client.get("/api/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401

    assert named(sent, "session_refused") == [{"reason": "invalid", "path": "/api/me"}]
    assert "not-a-token" not in str(sent)


def test_a_signed_out_session_is_recorded(sent, client, new_account):
    new_account(USER_ID)
    headers = signed_in()
    client.post("/api/auth/logout", headers=headers)

    assert client.post("/api/challenge", headers=headers).status_code == 401

    assert named(sent, "session_refused") == [{"reason": "ended", "path": "/api/challenge"}]


def test_a_deleted_accounts_session_is_recorded(sent, client):
    assert client.post("/api/challenge", headers=signed_in(str(ObjectId()))).status_code == 401

    assert named(sent, "session_refused") == [{"reason": "account_gone", "path": "/api/challenge"}]


def test_a_request_from_another_site_is_recorded(sent, client):
    response = client.post("/api/auth/logout", headers={"Origin": "https://evil.example.com"})

    assert response.status_code == 403
    # No path: the check runs before routing, when the path is only what the
    # client sent.
    assert named(sent, "session_refused") == [{"reason": "other_site"}]
    assert "evil" not in str(sent)


def test_a_path_the_client_made_up_never_reaches_posthog(sent, client):
    # Only routes as written in the code are sent: a token pasted into a
    # path (here, one the cross-site check refuses) stays on the server.
    client.post("/api/eyJhbGciOiJIUzI1NiJ9.secret/logout", headers={"Origin": "https://evil.example.com"})

    assert "eyJhbGciOiJIUzI1NiJ9" not in str(sent)


def test_a_refused_session_at_sign_out_is_recorded(sent, client):
    response = client.post("/api/auth/logout", headers={"Authorization": "Bearer not-a-token"})

    assert response.status_code == 401
    assert named(sent, "session_refused") == [{"reason": "invalid", "path": "/api/auth/logout"}]


def test_signing_out_with_no_session_isnt_recorded(sent, client):
    client.post("/api/auth/logout")

    assert named(sent, "session_refused") == []


def test_not_being_signed_in_at_all_isnt_recorded(sent, client):
    assert client.post("/api/challenge").status_code == 401

    assert named(sent, "session_refused") == []


def test_nothing_new_logs_at_error_level_in_a_normal_check(sent, voice_check, caplog):
    with caplog.at_level(logging.ERROR):
        voice_check()

    assert "analytics_field_dropped" not in caplog.text


def test_a_speech_to_text_outage_is_recorded_as_a_call_and_an_outage(sent, voice_check):
    from transcription import TranscriptionUnavailable

    voice_check.transcriber.error = TranscriptionUnavailable("down", "APIConnectionError status=- code=-")

    assert voice_check().status_code == 503

    [stt] = named(sent, "speech_to_text_call")
    assert stt["outcome"] == "unavailable"
    assert named(sent, "service_unavailable") == [{"part": "speech_to_text", "path": "/api/verify"}]


@pytest.mark.parametrize(
    ("filename", "purpose"), [("attempt.webm", "verify"), ("sample.ogg", "enroll"), ("other.mp4", "other")]
)
def test_each_call_says_what_it_was_for(filename, purpose):
    from transcription import call_purpose

    assert call_purpose(filename) == purpose
