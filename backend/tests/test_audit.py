"""The security event record (#167)."""

from datetime import UTC, timedelta

import pytest
from pymongo.errors import ServerSelectionTimeoutError

import audit
import config
import posthog_queue
from audit import EVENTS, hashed, track

SIGNUP = {"full_name": "Sam Doe", "email": "sam@example.com", "password": "correct-horse-battery"}
LOGIN = {"email": "sam@example.com", "password": "correct-horse-battery"}


def events(store, name=None):
    query = {"event": name} if name else {}
    return list(store.find(query, {"_id": 0}))


# --- What a record holds -------------------------------------------------------


def test_a_record_holds_only_the_fixed_fields(audit_events):
    track("login_succeeded", "64b000000000000000000001", reason="test")

    (record,) = events(audit_events)
    assert set(record) == {"at", "event", "user", "reason", "expires_at"}
    assert record["user"] == hashed("64b000000000000000000001")
    assert "64b000000000000000000001" not in str(record)


def test_user_ids_are_hashed_and_stable():
    assert hashed("abc") == hashed("abc")
    assert hashed("abc") != hashed("abd")
    assert len(hashed("abc")) == 16
    assert hashed(None) is None


def test_records_expire_after_the_retention_period(audit_events):
    track("signup", "u1")

    (record,) = events(audit_events)
    kept = record["expires_at"].replace(tzinfo=UTC) - record["at"].replace(tzinfo=UTC)
    assert kept == timedelta(days=config.AUDIT_RETENTION_DAYS)
    assert any(index.get("expireAfterSeconds") == 0 for index in audit_events.index_information().values())


def test_only_known_events_are_recorded(audit_events, caplog):
    track("something_made_up", "u1")

    assert events(audit_events) == []
    assert "audit_not_recorded" in caplog.text


def test_track_takes_no_free_form_fields():
    with pytest.raises(TypeError):
        track("signup", "u1", email="sam@example.com")


def test_a_database_failure_never_fails_the_caller(monkeypatch, caplog):
    class Unreachable:
        def insert_one(self, *args, **kwargs):
            raise ServerSelectionTimeoutError("database unreachable")

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())

    track("signup", "u1")  # no exception

    assert "audit_not_recorded where=database event=signup" in caplog.text


# --- PostHog --------------------------------------------------------------------


def test_nothing_leaves_the_server_without_a_posthog_key(monkeypatch):
    sent = []
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: sent.append(args))

    track("signup", "u1")

    assert sent == []


def test_with_a_key_the_same_event_goes_to_posthog_in_the_background(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: sent.append(args))

    track("voice_check_rejected", "u1", reason="voice")

    assert sent == [("voice_check_rejected", hashed("u1"), "voice", {})]


def test_the_posthog_payload_holds_no_personal_data(monkeypatch):
    posted = {}
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    class Response:
        def raise_for_status(self):
            return None

    def fake_post(url, json):
        posted.update(url=url, json=json)
        return Response()

    monkeypatch.setattr(posthog_queue._http, "post", fake_post)

    posthog_queue._send_to_posthog("login_failed", hashed("u1"), "wrong_password")

    assert posted["url"] == "https://us.i.posthog.com/capture/"
    assert posthog_queue._http.timeout.read == 2.0
    assert posted["json"]["distinct_id"] == hashed("u1")
    assert posted["json"]["properties"] == {"reason": "wrong_password", "source": "backend"}


def test_a_posthog_failure_is_only_logged(monkeypatch, caplog):
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")

    def unreachable(*args, **kwargs):
        raise audit.httpx.ConnectError("unreachable")

    monkeypatch.setattr(posthog_queue._http, "post", unreachable)

    posthog_queue._send_to_posthog("signup", None, None)  # no exception

    assert "audit_not_recorded where=posthog event=signup" in caplog.text


def test_queued_events_are_sent_by_the_background_thread(monkeypatch):
    import threading

    delivered = threading.Event()
    sent = []

    def fake_send(*args):
        sent.append(args)
        delivered.set()

    monkeypatch.setattr(posthog_queue, "_send_to_posthog", fake_send)

    posthog_queue.enqueue("signup", hashed("u1"), None)

    assert delivered.wait(2)
    assert sent == [("signup", hashed("u1"), None, None)]


def test_a_full_queue_drops_events_with_a_log_line_instead_of_growing(monkeypatch, caplog):
    import queue

    small = queue.Queue(maxsize=2)
    monkeypatch.setattr(posthog_queue, "_queue", small)
    monkeypatch.setattr(posthog_queue, "_dropped", 0)
    # A worker that's busy (never takes from the queue), as in a flood.
    monkeypatch.setattr(posthog_queue, "_worker", type("Busy", (), {"is_alive": lambda self: True})())

    for _ in range(5):
        posthog_queue.enqueue("login_failed", None, "wrong_password")

    assert small.qsize() == 2
    assert posthog_queue._dropped == 3
    # Logged once for the first drop, not once per drop.
    assert caplog.text.count("where=posthog_queue_full") == 1


def test_the_queue_has_a_limit():
    assert 0 < posthog_queue._queue.maxsize == posthog_queue.QUEUE_LIMIT <= 10_000


# --- The user-id stand-in is keyed (Sumehra's review on #168) ------------------


def test_the_stand_in_needs_the_server_secret(monkeypatch):
    import hashlib

    user_id = "64b000000000000000000001"
    monkeypatch.setattr(config, "JWT_SECRET", "secret-one")
    first = hashed(user_id)

    # A plain hash of the id (what anyone could compute) doesn't match it...
    assert first != hashlib.sha256(user_id.encode()).hexdigest()[:16]
    # ...and another server secret gives another stand-in.
    monkeypatch.setattr(config, "JWT_SECRET", "secret-two")
    assert hashed(user_id) != first


def test_the_database_write_has_a_short_deadline(monkeypatch, audit_events):
    from pymongo import _csot  # where pymongo.timeout() keeps the current deadline

    seen = []

    class Watching:
        def insert_one(self, document):
            seen.append(_csot.get_timeout())

    monkeypatch.setattr(audit, "_collection", lambda: Watching())

    track("signup", "u1")

    assert seen and 0 < seen[0] <= audit.WRITE_SECONDS


# --- From the routes --------------------------------------------------------------


def test_signup_and_sign_in_are_recorded(client, audit_events):
    client.post("/api/auth/signup", json=SIGNUP)
    client.post("/api/auth/login", json={**LOGIN, "password": "wrong-horse-battery"})
    client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong-horse-battery"})
    token = client.post("/api/auth/login", json=LOGIN).json()["access_token"]
    client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})

    recorded = [(e["event"], e["reason"]) for e in events(audit_events)]
    assert recorded == [
        ("signup", None),
        ("login_failed", "wrong_password"),
        ("login_failed", "unknown_account"),
        ("login_succeeded", None),
        ("logout", None),
    ]
    assert "sam@example.com" not in str(events(audit_events))


def test_signup_and_sign_in_give_the_browser_the_same_stand_in_as_the_security_events(client, audit_events):
    # The browser's analytics identifies people by this (#170), so its events
    # and the server's can be linked without either holding the account id.
    signed_up = client.post("/api/auth/signup", json=SIGNUP).json()["user"]
    signed_in = client.post("/api/auth/login", json=LOGIN).json()["user"]

    assert signed_up["analytics_id"] == signed_in["analytics_id"] == hashed(signed_up["id"])
    assert signed_up["analytics_id"] != signed_up["id"]
    assert [e["user"] for e in events(audit_events, "signup")] == [signed_up["analytics_id"]]


def test_a_lockout_is_recorded(client, audit_events):
    client.post("/api/auth/signup", json=SIGNUP)
    for _ in range(config.LOGIN_MAX_FAILURES + 1):
        client.post("/api/auth/login", json={**LOGIN, "password": "wrong-horse-battery"})

    assert [e["reason"] for e in events(audit_events, "login_locked")] == ["wrong_password"]
    assert events(audit_events, "login_failed")[-1]["reason"] == "locked"


def test_every_event_name_is_one_the_record_accepts():
    assert {"signup", "login_succeeded", "login_failed", "login_locked", "logout"} <= EVENTS


# Details for the dashboards (#278): PostHog only, allowlisted, plain values.


def test_details_go_to_posthog_but_never_into_the_record(monkeypatch, audit_events):
    sent = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: sent.append(args))

    track("voice_check_rejected", "u1", reason="liveness", details={"seconds": 2.5, "liveness_passed": False})

    assert sent == [("voice_check_rejected", hashed("u1"), "liveness", {"seconds": 2.5, "liveness_passed": False})]
    (record,) = audit_events.find({}, {"_id": 0})
    assert set(record) == {"at", "event", "user", "reason", "expires_at"}


def test_details_not_on_the_events_list_are_dropped(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: sent.append(args))

    track("voice_check_approved", "u1", details={"seconds": 1.0, "liveness_score": 1.4, "email": "sam@example.com"})
    track("login_failed", "u1", reason="wrong_password", details={"seconds": 1.0})

    assert sent[0][3] == {"seconds": 1.0}
    assert sent[1][3] == {}


# Each field holds one kind of value (from Sumehra's #279).
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", "sam@example.com"),  # an @: not a code word
        ("format", "a whole sentence"),  # spaces
        ("format", "x" * 65),
        ("format", {"nested": 1}),
        ("format", b"bytes"),
        ("format", 3),
        ("bytes", -1),  # a count is 0 or more
        ("bytes", True),  # true/false isn't a number
        ("bytes", 2.5),
        ("seconds", float("nan")),  # PostHog would refuse the event
        ("seconds", float("inf")),
        ("seconds", "2.5"),
        ("paused", 1),  # a flag is true/false only
        ("unlisted", 1),  # no kind at all
    ],
)
def test_a_field_of_the_wrong_kind_is_dropped_and_logged_by_name_only(field, value, caplog):
    assert posthog_queue.clean_fields("voice_check_approved", {field: value}, frozenset({field})) == {}
    assert f"analytics_field_dropped event=voice_check_approved field={field}" in caplog.text
    assert "sam@example.com" not in caplog.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", "webm"),
        ("liveness_model", "aasist-xlsr-tune"),
        ("format", "x" * 64),
        ("bytes", 0),
        ("seconds", 2),
        ("seconds", 2.5),
        ("paused", False),
        ("format", None),
    ],
)
def test_a_field_of_the_right_kind_passes(field, value):
    assert posthog_queue.clean_fields("voice_check_approved", {field: value}, frozenset({field})) == {field: value}


def test_numbers_are_rounded():
    assert posthog_queue.clean_fields("e", {"seconds": 1.23456789}, frozenset({"seconds"})) == {"seconds": 1.235}


def test_every_allowed_field_has_a_kind():
    import analytics

    for fields in [*audit.DETAILS.values(), *analytics.FIELDS.values()]:
        assert fields <= set(posthog_queue.FIELD_KINDS), fields - set(posthog_queue.FIELD_KINDS)


def test_details_never_replace_the_source(monkeypatch):
    posted = {}

    class Response:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(config, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_queue._http, "post", lambda url, json: posted.update(json=json) or Response())

    posthog_queue._send_to_posthog("voice_check_approved", hashed("u1"), None, {"seconds": 1.5, "source": "frontend"})

    assert posted["json"]["properties"] == {"reason": None, "seconds": 1.5, "source": "backend"}


def test_without_a_key_details_are_not_sent_either(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "POSTHOG_API_KEY", "")
    monkeypatch.setattr(posthog_queue, "enqueue", lambda *args: sent.append(args))

    track("voice_check_approved", "u1", details={"seconds": 1.0})

    assert sent == []
