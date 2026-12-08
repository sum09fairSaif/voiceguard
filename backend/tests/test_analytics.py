"""Operational events for the dashboards (#278): PostHog only, allowlisted."""

import pytest

import analytics
import audit
import config
from audit import hashed


@pytest.fixture
def sent(monkeypatch):
    queued = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(audit, "_enqueue", lambda *args: queued.append(args))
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
    monkeypatch.setattr(audit, "_enqueue", lambda *args: queued.append(args))

    analytics.record("api_started", version="abc1234")

    assert queued == []


def test_a_queue_problem_never_reaches_the_caller(monkeypatch, caplog):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def broken(*args):
        raise RuntimeError("queue broke")

    monkeypatch.setattr(audit, "_enqueue", broken)

    analytics.record("api_started", version="abc1234")  # no exception

    assert "analytics_not_recorded where=posthog event=api_started reason=RuntimeError" in caplog.text


def test_operational_events_are_not_security_events():
    # They never reach audit_events or the Activity screen.
    assert not set(analytics.FIELDS) & audit.EVENTS


# --- Calls to outside services ----------------------------------------------


def test_a_model_service_call_is_timed_and_its_outcome_sent(sent):
    from embedding import Embedding, timed_embed

    result = Embedding(vector=[1.0], speech_seconds=1.0, clipped_share=0.0)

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
        lambda audio, name: "the secret passage", b"x", "attempt.webm", "u1", "a1", logging.getLogger("t"), purpose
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
    assert _fields(sent, "service_unavailable") == [{"part": "database", "route": "/api/auth/login"}]
    assert "sam@example.com" not in str(sent)


@pytest.mark.parametrize(
    ("handler", "exc", "part"),
    [
        ("voice_check_unavailable", "TranscriptionUnavailable", "speech_to_text"),
        ("voice_check_unavailable", "IdentityUnavailable", "model_service"),
        ("email_unavailable", "EmailUnavailable", "email"),
        ("not_configured", "NotConfigured", "config"),
        ("budget_used_up", "BudgetUsedUp", "budget"),
    ],
)
def test_each_kind_of_outage_names_its_part(sent, handler, exc, part):
    from starlette.requests import Request

    import main
    from email_sender import EmailUnavailable
    from identity_check import IdentityUnavailable
    from transcription import TranscriptionUnavailable
    from transcription_budget import BudgetUsedUp

    errors = {
        "TranscriptionUnavailable": lambda: TranscriptionUnavailable("down", "-"),
        "IdentityUnavailable": lambda: IdentityUnavailable("down"),
        "EmailUnavailable": lambda: EmailUnavailable("down"),
        "NotConfigured": lambda: config.NotConfigured("X is not set"),
        "BudgetUsedUp": lambda: BudgetUsedUp(60),
    }
    request = Request({"type": "http", "method": "POST", "path": "/api/verify", "headers": []})

    assert getattr(main, handler)(request, errors[exc]()).status_code == 503

    # No route matched in this hand-made request, so it's "unknown".
    assert _fields(sent, "service_unavailable") == [{"part": part, "route": "unknown"}]


def test_a_sent_email_says_only_what_it_was_for(sent, monkeypatch):
    import httpx

    import email_sender

    real_client = httpx.Client
    answer = httpx.Response(200, json={"id": "abc"})
    monkeypatch.setattr(
        email_sender.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(lambda r: answer), **kw)
    )

    email_sender.send_email("key", "from@example.com", "sam@example.com", "Subject", "Code 123456", "password_reset")

    assert _fields(sent, "email_sent") == [{"purpose": "password_reset"}]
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

    assert _fields(sent, "email_not_sent") == [{"purpose": "voice_recovery", "reason": reason}]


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
    assert _fields(sent, "session_refused") == [{"reason": "expired"}]


def test_an_invalid_session_is_recorded(sent, client):
    assert _status_with(client, "not-a-token") == 401
    assert _fields(sent, "session_refused") == [{"reason": "invalid"}]


def test_a_signed_out_session_is_recorded(sent, client, new_account, revoked):
    import jwt

    from sessions import revoke

    token = _token(new_account())
    revoke(revoked, jwt.decode(token, options={"verify_signature": False})["sid"])

    assert _status_with(client, token) == 401
    assert _fields(sent, "session_refused") == [{"reason": "signed_out"}]


def test_a_session_for_a_deleted_account_is_recorded(sent, client):
    from bson import ObjectId

    assert _status_with(client, _token(str(ObjectId()))) == 401
    assert _fields(sent, "session_refused") == [{"reason": "account_gone"}]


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
