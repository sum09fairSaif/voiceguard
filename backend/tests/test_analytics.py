"""Operational events for the dashboards (#278): PostHog only, allowlisted."""

import pytest

import analytics
import audit
import config
import posthog_queue
from audit import hashed


@pytest.fixture
def sent(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    # Like the real queue: True when queued.
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: queued.append(args) or True)
    return queued


def test_an_event_goes_to_posthog_with_its_fields(sent):
    analytics.record("speech_to_text_call", "u1", outcome="ok", seconds=1.6, format="webm", purpose="verify")

    assert sent == [
        (
            "speech_to_text_call",
            hashed("u1"),
            None,
            {"outcome": "ok", "seconds": 1.6, "format": "webm", "purpose": "verify"},
        )
    ]


def test_without_a_user_it_is_anonymous(sent):
    analytics.record("api_started", version="abc1234")

    assert sent == [("api_started", None, None, {"version": "abc1234"})]


def test_fields_not_listed_for_the_event_are_dropped(sent):
    analytics.record("email_not_sent", purpose="reset_link", reason="ConnectError", email="sam@example.com", to="x")

    assert sent[0][3] == {"purpose": "reset_link", "reason": "ConnectError"}


def test_values_that_arent_plain_are_dropped(sent):
    analytics.record("health_warning", kind="switch_unreadable", name={"nested": "dict"})

    assert sent[0][3] == {"kind": "switch_unreadable"}


def test_an_unknown_event_is_only_logged(sent, caplog):
    analytics.record("made_up_event", outcome="ok")

    assert sent == []
    assert "analytics_not_recorded where=unknown_event event=made_up_event" in caplog.text


def test_nothing_is_sent_without_a_posthog_key(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: queued.append(args))

    analytics.record("api_started", version="abc1234")

    assert queued == []


def test_a_queue_problem_never_reaches_the_caller(monkeypatch, caplog):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def broken(*args):
        raise RuntimeError("queue broke")

    monkeypatch.setattr(posthog_queue, "enqueue", broken)

    analytics.record("api_started", version="abc1234")  # no exception

    assert "analytics_not_recorded where=posthog event=api_started reason=RuntimeError" in caplog.text


def test_operational_events_are_not_security_events():
    # They never reach audit_events or the Activity screen.
    assert not set(analytics.FIELDS) & audit.EVENTS


# --- Calls to outside services ----------------------------------------------


def test_a_model_service_call_is_timed_and_its_outcome_sent(sent):
    from embedding import Embedding, timed_embed

    result = Embedding(vector=[1.0], speech_seconds=1.0, clipped_share=0.0, liveness_model="aasist-xlsr-tune")

    assert timed_embed(lambda audio, name: result, b"x", "a.webm", "u1", "enroll") is result

    ((event, user, _reason, fields),) = sent
    assert (event, user, fields["outcome"], fields["purpose"]) == ("model_service_call", hashed("u1"), "ok", "enroll")
    assert fields["seconds"] >= 0


@pytest.mark.parametrize(
    ("error", "outcome"),
    [("unreadable", "unreadable"), ("unavailable", "unavailable"), ("other", "error")],
)
def test_a_failed_model_service_call_is_sent_and_still_raised(sent, error, outcome):
    from embedding import timed_embed
    from identity_check import IdentityUnavailable
    from transcription import AudioNotUnderstood

    exc = {"unreadable": AudioNotUnderstood("x"), "unavailable": IdentityUnavailable("x"), "other": RuntimeError("x")}[
        error
    ]

    def failing(audio, name):
        raise exc

    with pytest.raises(type(exc)):
        timed_embed(failing, b"x", "a.webm", "u1", "verify")

    assert sent[0][3]["outcome"] == outcome


@pytest.mark.parametrize(("purpose"), ["verify", "enroll"])
def test_a_speech_to_text_call_is_sent_without_the_words(sent, purpose):
    import logging

    from transcription import transcribe_and_log

    transcribe_and_log(
        lambda audio, name: "the secret passage",
        b"x",
        "attempt.webm",
        "u1",
        "a1",
        logging.getLogger("t"),
        purpose=purpose,
    )

    ((event, user, _reason, fields),) = sent
    assert event == "speech_to_text_call" and user == hashed("u1")
    assert fields["outcome"] == "ok" and fields["format"] == "webm" and fields["purpose"] == purpose
    assert "the secret passage" not in str(sent)


# --- Outages, emails and health warnings -------------------------------------


def _fields(sent, event):
    return [fields for name, _user, _reason, fields in sent if name == event]


def test_an_outage_says_which_part_and_route_never_the_address(sent, client, monkeypatch):
    # Signup needs the database; a broken one answers 503 through main.py.
    from pymongo.errors import ServerSelectionTimeoutError

    from db import get_users_collection
    from main import app

    class Down:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ServerSelectionTimeoutError("down")

            return fail

    app.dependency_overrides[get_users_collection] = lambda: Down()
    try:
        response = client.post(
            "/api/auth/login?who=sam@example.com", json={"email": "sam@example.com", "password": "x" * 12}
        )
    finally:
        app.dependency_overrides.pop(get_users_collection, None)

    assert response.status_code == 503
    assert _fields(sent, "service_unavailable") == [{"part": "database", "path": "/api/auth/login"}]
    assert "sam@example.com" not in str(sent)


@pytest.mark.parametrize(
    ("handler", "exc", "part"),
    [
        ("voice_check_unavailable", "TranscriptionUnavailable", "speech_to_text"),
        ("voice_check_unavailable", "IdentityUnavailable", "model_service"),
        ("voice_check_unavailable", "ServiceMisconfigured", "config"),
        ("voice_check_unavailable", "ModelMismatch", "model_mismatch"),
        ("email_unavailable", "EmailUnavailable", "email"),
        ("not_configured", "NotConfigured", "config"),
        ("budget_used_up", "BudgetUsedUp", "budget"),
    ],
)
def test_each_kind_of_outage_names_its_part(sent, handler, exc, part):
    from starlette.requests import Request

    import main
    from email_sender import EmailUnavailable
    from identity_check import IdentityUnavailable, ModelMismatch, ServiceMisconfigured
    from transcription import TranscriptionUnavailable
    from transcription_budget import BudgetUsedUp

    errors = {
        "TranscriptionUnavailable": lambda: TranscriptionUnavailable("down", "-"),
        "IdentityUnavailable": lambda: IdentityUnavailable("down"),
        "ServiceMisconfigured": lambda: ServiceMisconfigured("VOICEPRINT_KEY is not set."),
        "ModelMismatch": lambda: ModelMismatch("too old"),
        "EmailUnavailable": lambda: EmailUnavailable("down"),
        "NotConfigured": lambda: config.NotConfigured("X is not set"),
        "BudgetUsedUp": lambda: BudgetUsedUp(60),
    }
    request = Request({"type": "http", "method": "POST", "path": "/api/verify", "headers": []})

    assert getattr(main, handler)(request, errors[exc]()).status_code == 503

    # No route matched in this hand-made request, so it's "unknown".
    assert _fields(sent, "service_unavailable") == [{"part": part, "path": "unknown"}]


def test_a_sent_email_says_only_what_it_was_for(sent, monkeypatch):
    import httpx

    import email_sender

    real_client = httpx.Client
    answer = httpx.Response(200, json={"id": "abc"})
    monkeypatch.setattr(
        email_sender.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(lambda r: answer), **kw)
    )

    email_sender.send_email("key", "from@example.com", "sam@example.com", "Subject", "Code 123456", "password_reset")

    ((fields),) = _fields(sent, "email_sent")
    assert fields.pop("seconds") >= 0
    assert fields == {"purpose": "password_reset"}
    assert "sam@example.com" not in str(sent) and "123456" not in str(sent)


@pytest.mark.parametrize(("problem", "reason"), [("refused", "refused_422"), ("unreachable", "unreachable")])
def test_an_email_not_sent_says_why(sent, monkeypatch, problem, reason):
    import httpx

    import email_sender

    def provider(request):
        if problem == "unreachable":
            raise httpx.ConnectTimeout("timed out")
        return httpx.Response(422, json={"name": "validation_error"})

    real_client = httpx.Client
    monkeypatch.setattr(
        email_sender.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(provider), **kw)
    )

    with pytest.raises(email_sender.EmailUnavailable):
        email_sender.send_email("key", "from@example.com", "sam@example.com", "S", "T", "voice_recovery")

    ((fields),) = _fields(sent, "email_not_sent")
    assert fields.pop("seconds") >= 0
    assert fields == {"purpose": "voice_recovery", "reason": reason}


def test_an_unreadable_switch_is_a_health_warning(sent):
    from pymongo.errors import ServerSelectionTimeoutError

    from switches import is_on

    class Unreachable:
        def find_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("database unreachable")

    is_on("enrollment", lambda: Unreachable(), now=10_000.0)

    assert _fields(sent, "health_warning") == [{"kind": "switch_unreadable", "name": "enrollment"}]


def test_a_missing_client_address_is_a_health_warning_once(sent, monkeypatch):
    from starlette.requests import Request

    import client_address

    monkeypatch.setattr(client_address, "_warned_missing", False)
    monkeypatch.setattr(config, "CLIENT_IP_SOURCE", "cf-connecting-ip")
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("10.0.0.9", 1)})

    client_address.client_address(request)
    client_address.client_address(request)

    assert _fields(sent, "health_warning") == [{"kind": "client_address_missing"}]


def test_a_security_event_missing_our_database_is_a_health_warning(sent, monkeypatch):
    class Unreachable:
        def insert_one(self, *args, **kwargs):
            from pymongo.errors import ServerSelectionTimeoutError

            raise ServerSelectionTimeoutError("down")

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())

    audit.track("login_failed", "u1", reason="wrong_password")

    assert _fields(sent, "health_warning") == [{"kind": "audit_not_saved", "name": "login_failed"}]
    # The event itself still goes to PostHog.
    assert _fields(sent, "login_failed") == [{}]


# --- Server start, passages and sessions -------------------------------------


@pytest.mark.parametrize(
    ("commit", "version"),
    [("0123456789abcdef0123456789abcdef01234567", "0123456"), ("", "unknown"), ("not a commit", "unknown")],
)
def test_the_start_event_carries_the_deployed_commit_only(sent, monkeypatch, commit, version):
    from fastapi.testclient import TestClient

    from main import app

    monkeypatch.setenv("RENDER_GIT_COMMIT", commit)
    with TestClient(app):
        pass

    assert _fields(sent, "api_started") == [{"version": version}]


def _token(user_id, **changes):
    import jwt

    from security import create_access_token

    claims = jwt.decode(create_access_token(user_id), options={"verify_signature": False})
    claims.update(changes)
    return jwt.encode(claims, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)


def _status_with(client, token):
    return client.get("/api/enroll", headers={"Authorization": f"Bearer {token}"}).status_code


def test_an_expired_session_is_recorded(sent, client, new_account):
    assert _status_with(client, _token(new_account(), exp=1)) == 401
    assert _fields(sent, "session_refused") == [{"reason": "expired", "path": "/api/enroll"}]


def test_an_invalid_session_is_recorded(sent, client):
    assert _status_with(client, "not-a-token") == 401
    assert _fields(sent, "session_refused") == [{"reason": "invalid", "path": "/api/enroll"}]


def test_a_signed_out_session_is_recorded(sent, client, new_account, revoked):
    import jwt

    from sessions import revoke

    token = _token(new_account())
    revoke(revoked, jwt.decode(token, options={"verify_signature": False})["sid"])

    assert _status_with(client, token) == 401
    assert _fields(sent, "session_refused") == [{"reason": "signed_out", "path": "/api/enroll"}]


def test_a_session_for_a_deleted_account_is_recorded(sent, client):
    from bson import ObjectId

    assert _status_with(client, _token(str(ObjectId()))) == 401
    assert _fields(sent, "session_refused") == [{"reason": "account_gone", "path": "/api/enroll"}]


def test_no_session_at_all_is_not_recorded(sent, client):
    assert client.get("/api/enroll").status_code == 401
    assert _fields(sent, "session_refused") == []


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({"Origin": "https://evil.example.com"}, "other_site"),
        ({"Cookie": "voiceguard_session=x"}, "no_origin"),
    ],
)
def test_a_change_from_another_site_is_recorded(sent, client, monkeypatch, headers, reason):
    import session_cookie

    if "Cookie" in headers:
        headers = {"Cookie": f"{session_cookie.cookie_name()}=x"}
    assert client.post("/api/auth/logout", headers=headers).status_code == 403
    assert _fields(sent, "session_refused") == [{"reason": reason}]


# --- No field can carry personal data, a secret or a score --------------------

# Words that would mean a field could carry personal data, a secret, the
# recording or what was said, or a score. A field name is split into words, so
# "user_email" or "liveness_score" is caught, but "clipped_share" isn't an "ip".
FORBIDDEN_WORDS = {
    "email",
    "address",
    "ip",
    "password",
    "token",
    "secret",
    "key",
    "cookie",
    "phone",
    "audio",
    "recording",
    "transcript",
    "transcription",
    "passage",
    "text",
    "score",
    "similarity",
    "embedding",
    "voiceprint",
}


def _every_allowed_field():
    for event, fields in {**audit.DETAILS, **analytics.FIELDS}.items():
        for field in fields:
            yield event, field


@pytest.mark.parametrize(("event", "field"), sorted(_every_allowed_field()))
def test_no_allowed_field_could_carry_personal_data_or_a_score(event, field):
    assert not set(field.lower().split("_")) & FORBIDDEN_WORDS, f"{event}.{field}"


def test_the_check_would_catch_a_bad_field():
    for bad in ("user_email", "client_ip", "liveness_score", "audio", "passage_text"):
        assert set(bad.split("_")) & FORBIDDEN_WORDS, bad


# --- Adopted from Sumehra's #279: flood caps, passage reasons, pauses, models -


def test_a_health_warning_goes_once_per_problem_every_ten_minutes(sent, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: clock[0])

    for _ in range(3):
        analytics.record("health_warning", kind="switch_unreadable", name="enrollment")
    analytics.record("health_warning", kind="switch_unreadable", name="signups")  # another problem
    clock[0] += analytics.HEALTH_EVERY_SECONDS
    analytics.record("health_warning", kind="switch_unreadable", name="enrollment")

    assert [f["name"] for f in _fields(sent, "health_warning")] == ["enrollment", "signups", "enrollment"]


def test_a_warning_dropped_from_a_full_queue_doesnt_silence_the_next(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    answers = iter([False, True])
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: queued.append(args) or next(answers))

    analytics.record("health_warning", kind="audit_not_saved", name="signup")
    analytics.record("health_warning", kind="audit_not_saved", name="signup")

    assert len(queued) == 2


def test_a_flood_of_one_kind_is_capped_without_hiding_the_others(sent, monkeypatch):
    monkeypatch.setattr(analytics.time, "monotonic", lambda: 120.0)

    for _ in range(analytics.BURST_LIMIT + 20):
        analytics.record("session_refused", reason="other_site")
        analytics.record("service_unavailable", part="paused_signups", path="/api/auth/signup")
    analytics.record("session_refused", reason="signed_out", path="/api/me")
    analytics.record("service_unavailable", part="database", path="/api/verify")
    analytics.record("passage_refused", reason="used", purpose="verify")

    refused = [f["reason"] for f in _fields(sent, "session_refused")]
    outages = [f["part"] for f in _fields(sent, "service_unavailable")]
    assert refused.count("other_site") == analytics.BURST_LIMIT and refused.count("signed_out") == 1
    assert outages.count("paused_signups") == analytics.BURST_LIMIT and outages.count("database") == 1
    assert len(_fields(sent, "passage_refused")) == 1


def test_the_cap_starts_again_each_minute(sent, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: clock[0])
    for _ in range(analytics.BURST_LIMIT + 1):
        analytics.record("service_unavailable", part="database", path="/api/verify")
    clock[0] = 60.0
    analytics.record("service_unavailable", part="database", path="/api/verify")

    assert len(_fields(sent, "service_unavailable")) == analytics.BURST_LIMIT + 1


def test_security_events_and_calls_are_never_capped(sent):
    for _ in range(analytics.BURST_LIMIT + 5):
        analytics.record("speech_to_text_call", outcome="ok", seconds=1.0, purpose="verify")

    assert len(_fields(sent, "speech_to_text_call")) == analytics.BURST_LIMIT + 5


@pytest.fixture
def passages():
    import mongomock

    return mongomock.MongoClient()["voiceguard_test"]["challenges"]


def _passage(passages, **fields):
    from datetime import UTC, datetime, timedelta

    from bson import ObjectId

    doc = {"_id": ObjectId(), "user_id": "u1", "expires_at": datetime.now(UTC) + timedelta(minutes=5), **fields}
    passages.insert_one(doc)
    return str(doc["_id"])


def test_a_refused_passage_says_why(passages):
    from datetime import UTC, datetime, timedelta

    from bson import ObjectId

    from challenges import refusal_reason

    now = datetime.now(UTC)
    past = now - timedelta(minutes=1)
    assert refusal_reason(passages, _passage(passages, used_at=now), "u1") == "used"
    assert refusal_reason(passages, _passage(passages, replaced_at=now), "u1") == "replaced"
    # Marked used before the stamps existed: a check or a newer passage, can't tell which.
    assert refusal_reason(passages, _passage(passages, used=True), "u1") == "used_or_replaced"
    assert refusal_reason(passages, _passage(passages, used=True, expires_at=past), "u1") == "expired"
    assert refusal_reason(passages, _passage(passages, expires_at=past), "u1") == "expired"
    # Ran out first, then replaced: it was refused for running out.
    assert refusal_reason(passages, _passage(passages, expires_at=past, replaced_at=now), "u1") == "expired"
    # Mongo hands back times without a zone; they're UTC.
    naive_past = past.replace(tzinfo=None)
    assert refusal_reason(passages, _passage(passages, expires_at=naive_past, replaced_at=now), "u1") == "expired"
    assert refusal_reason(passages, _passage(passages, used_at=now), "someone-else") == "not_found"
    assert refusal_reason(passages, str(ObjectId()), "u1") == "not_found"
    assert refusal_reason(passages, "not-an-id", "u1") == "not_found"


def test_a_refused_passage_says_unknown_when_the_database_cant_answer():
    from bson import ObjectId

    from challenges import refusal_reason

    class Down:
        def find_one(self, *args, **kwargs):
            raise RuntimeError("down")

    assert refusal_reason(Down(), str(ObjectId()), "u1") == "unknown"


def test_a_pause_counts_the_people_it_turned_away(sent):
    from starlette.requests import Request

    import main
    import switches

    request = Request({"type": "http", "method": "POST", "path": "/api/enroll/samples", "headers": []})
    assert main.paused(request, switches.Paused("enrollment")).status_code == 503

    assert _fields(sent, "service_unavailable") == [{"part": "paused_enrollment", "path": "unknown"}]


def test_a_refused_sign_out_names_its_route(sent, client):
    assert client.post("/api/auth/logout", headers={"Authorization": "Bearer not-a-token"}).status_code == 401
    assert _fields(sent, "session_refused") == [{"reason": "invalid", "path": "/api/auth/logout"}]


def test_a_check_against_a_replaced_voice_id_is_outdated(sent, revoked, new_account, voiceprints):
    import jwt
    from fastapi import HTTPException

    from routers.verify import _ensure_still_counts
    from security import create_access_token
    from voiceprints import save_voiceprint, voiceprint_version

    user = new_account()
    save_voiceprint(voiceprints, user, [0.6, 0.8, 0.0])
    before = voiceprint_version(voiceprints, user)
    save_voiceprint(voiceprints, user, [0.0, 0.0, 1.0])  # replaced while the check ran
    claims = jwt.decode(create_access_token(user), options={"verify_signature": False})

    with pytest.raises(HTTPException):
        _ensure_still_counts(revoked, claims, voiceprints, user, before, "/api/verify")

    assert _fields(sent, "session_refused") == [{"reason": "outdated", "path": "/api/verify"}]


def test_service_calls_name_the_model_that_answered(sent, monkeypatch):
    import logging

    from embedding import Embedding, timed_embed
    from transcription import transcribe_and_log

    monkeypatch.setattr(config, "WHISPER_MODEL", "whisper-1")
    transcribe_and_log(lambda a, n: "words", b"x", "a.webm", "u1", "a1", logging.getLogger("t"), purpose="verify")
    answer = Embedding(vector=[1.0], speech_seconds=1.0, clipped_share=0.0, liveness_model="aasist-xlsr-tune")
    timed_embed(lambda a, n: answer, b"x", "a.webm", "u1", "verify")

    assert _fields(sent, "speech_to_text_call")[0]["model"] == "whisper-1"
    assert _fields(sent, "model_service_call")[0]["liveness_model"] == "aasist-xlsr-tune"


def test_a_redirect_from_the_email_provider_is_not_sent(sent, monkeypatch):
    import httpx

    import email_sender

    real_client = httpx.Client
    moved = httpx.Response(302, headers={"location": "https://example.com/"})
    monkeypatch.setattr(
        email_sender.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(lambda r: moved), **kw)
    )

    with pytest.raises(email_sender.EmailUnavailable):
        email_sender.send_email("key", "from@example.com", "sam@example.com", "S", "T", "password_reset")

    assert _fields(sent, "email_sent") == []
    assert _fields(sent, "email_not_sent")[0]["reason"] == "refused_302"


def test_a_health_warning_is_marked_before_queueing_and_queued_outside_the_lock(monkeypatch):
    # Marked first, so a request reporting the same problem meanwhile doesn't
    # send it again; queued without the lock, so the burst checks never wait.
    seen = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def enqueue(*args):
        seen.append((analytics._lock.locked(), ("switch_unreadable", "signups") in analytics._last_warned))
        analytics.record("health_warning", kind="switch_unreadable", name="signups")  # the same, meanwhile
        return True

    monkeypatch.setattr(posthog_queue, "enqueue", enqueue)

    analytics.record("health_warning", kind="switch_unreadable", name="signups")

    assert seen == [(False, True)]


@pytest.mark.parametrize(
    ("answer", "kwargs"),
    [
        ({"liveness_model": None}, {}),
        ({"speech_seconds": None}, {"needs_quality": True}),
        ({}, {"expected_size": 3}),
    ],
    ids=["no_liveness_model", "no_quality_measures", "wrong_size"],
)
def test_an_unusable_answer_from_the_model_service_is_not_counted_as_working(sent, answer, kwargs):
    from embedding import Embedding, timed_embed
    from identity_check import ModelMismatch

    fields = {"vector": [1.0], "speech_seconds": 1.0, "clipped_share": 0.0, "liveness_model": "aasist-xlsr-tune"}
    result = Embedding(**{**fields, **answer})

    with pytest.raises(ModelMismatch):
        timed_embed(lambda audio, name: result, b"x", "a.webm", "u1", "enroll", **kwargs)

    [call] = _fields(sent, "model_service_call")
    assert call["outcome"] == "unusable"
    # Which build answered, so a rollback shows on the dashboard.
    assert call["liveness_model"] == answer.get("liveness_model", "aasist-xlsr-tune")


def test_a_usable_answer_of_the_expected_size_is_ok(sent):
    from embedding import Embedding, timed_embed

    result = Embedding(vector=[1.0, 0.0], speech_seconds=1.0, clipped_share=0.0, liveness_model="aasist-xlsr-tune")

    timed_embed(lambda audio, name: result, b"x", "a.webm", "u1", "verify", expected_size=2, needs_quality=True)

    assert _fields(sent, "model_service_call")[0]["outcome"] == "ok"


def test_a_voice_check_and_an_enrollment_sample_describe_the_recording_alike(monkeypatch):
    from embedding import Embedding
    from routers.enroll import _sample_details

    monkeypatch.setattr(analytics.time, "monotonic", lambda: 5.0)
    answer = Embedding(vector=[1.0], speech_seconds=2.0, clipped_share=0.1, liveness_model="aasist-xlsr-tune")
    shared = analytics.recording_details(1.0, "webm", 10, answer)

    assert shared == {
        "seconds": 4.0,
        "format": "webm",
        "bytes": 10,
        "speech_seconds": 2.0,
        "clipped_share": 0.1,
        "liveness_model": "aasist-xlsr-tune",
    }
    assert shared.items() <= _sample_details(1.0, "webm", 10, answer, 1).items()


def test_the_time_since_a_start_is_rounded(monkeypatch):
    monkeypatch.setattr(analytics.time, "monotonic", lambda: 12.3456)

    assert analytics.since(10.0) == 2.35


def test_speech_to_text_calls_must_say_what_they_were_for():
    import inspect

    from transcription import transcribe_and_log

    purpose = inspect.signature(transcribe_and_log).parameters["purpose"]
    assert purpose.default is inspect.Parameter.empty
