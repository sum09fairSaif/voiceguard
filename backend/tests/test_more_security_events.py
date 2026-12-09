"""Rate-limit hits, pause-switch changes and the recovery events on the
Activity screen, as security events (#251)."""

import sys
import time
from pathlib import Path

import pytest

import audit
import config
import posthog_queue
import switches
from audit import SHOWN_TO_USER, hashed, recent_events, track
from email_sender import get_email_sender
from main import app
from rate_limit import RateLimited, count_client_request, count_request
from security import create_access_token, create_verified_token

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import switch as script


def events(store, name):
    return list(store.find({"event": name}, {"_id": 0}))


def signed_in(user_id: str, address: str = "203.0.113.1") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)}", "CF-Connecting-IP": address}


@pytest.fixture(autouse=True)
def cloudflare_source(monkeypatch):
    monkeypatch.setattr(config, "CLIENT_IP_SOURCE", "cf-connecting-ip")


# --- rate_limited -----------------------------------------------------------------


def test_a_per_account_limit_is_recorded_under_the_account(client, audit_events, monkeypatch, new_account):
    monkeypatch.setattr(config, "CHALLENGE_RATE_LIMIT", 1)
    user_id = new_account()
    assert client.post("/api/challenge", headers=signed_in(user_id)).status_code == 201
    assert events(audit_events, "rate_limited") == []

    assert client.post("/api/challenge", headers=signed_in(user_id)).status_code == 429

    (event,) = events(audit_events, "rate_limited")
    assert event["reason"] == "challenge"
    assert event["user"] == hashed(user_id)


def test_a_per_client_limit_is_recorded_with_the_action_and_no_one(client, audit_events, monkeypatch):
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 1)
    attempt = {"email": "sam@example.com", "password": "wrong-password-123"}
    client.post("/api/auth/login", json=attempt, headers={"CF-Connecting-IP": "203.0.113.1"})

    refused = client.post("/api/auth/login", json=attempt, headers={"CF-Connecting-IP": "203.0.113.1"})

    assert refused.status_code == 429
    (event,) = events(audit_events, "rate_limited")
    assert event["reason"] == "login"
    assert event["user"] is None
    assert "sam@example.com" not in str(event)
    assert "203.0.113.1" not in str(event)


def test_a_per_address_limit_never_records_the_address(client, audit_events, monkeypatch):
    # A sender that sends nothing, so a missing email setting can't answer
    # 503 before the limit is reached.
    app.dependency_overrides[get_email_sender] = lambda: lambda *args, **kwargs: None
    monkeypatch.setattr(config, "PASSWORD_RESET_EMAIL_LIMIT", 1)
    body = {"email": "sam@example.com"}
    client.post("/api/auth/password-reset", json=body)

    assert client.post("/api/auth/password-reset", json=body).status_code == 429

    (event,) = events(audit_events, "rate_limited")
    assert event["reason"] == "password_reset_email"
    # Counted by a hash of the address, which is no account's id.
    assert event["user"] is None
    assert "sam@example.com" not in str(event)


def test_the_handler_records_what_the_limit_says(client, audit_events, new_account):
    # The handler records whatever the raised limit says, whichever route.
    user_id = new_account()

    @app.get("/test-only/limited")
    def limited():
        raise RateLimited(retry_after=60, action="verify-day", account=user_id, first_hit=True)

    try:
        assert client.get("/test-only/limited").status_code == 429
    finally:
        app.router.routes.pop()

    (event,) = events(audit_events, "rate_limited")
    assert event == {**event, "reason": "verify-day", "user": hashed(user_id)}


def test_the_limit_says_what_was_hit(rate_limits):
    # Limit 0: even the first request is over.
    with pytest.raises(RateLimited) as hit:
        count_request(rate_limits, "verify", "u1", 0, 3600, account="u1")
    assert (hit.value.action, hit.value.account) == ("verify", "u1")

    with pytest.raises(RateLimited) as hit:
        count_request(rate_limits, "signup", "all", 0, 3600)
    assert (hit.value.action, hit.value.account) == ("signup", None)


def test_a_client_limit_is_named_by_its_plain_action(rate_limits):
    class FromClient:
        def __init__(self):
            self.headers = {"cf-connecting-ip": "203.0.113.1"}
            self.client = None

    with pytest.raises(RateLimited) as hit:
        count_client_request(rate_limits, "enroll", FromClient(), 0)
    assert (hit.value.action, hit.value.account) == ("enroll", None)


def refused_login(client):
    return client.post(
        "/api/auth/login",
        json={"email": "sam@example.com", "password": "wrong-password-123"},
        headers={"CF-Connecting-IP": "203.0.113.1"},
    )


def test_a_flood_is_recorded_once_per_window(client, audit_events, monkeypatch):
    # Recording every refused request would grow the database with the flood.
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 1)
    refused_login(client)

    for _ in range(5):
        assert refused_login(client).status_code == 429

    (event,) = events(audit_events, "rate_limited")
    assert event["reason"] == "login"


def test_only_the_first_refused_request_is_a_first_hit(rate_limits):
    hits = []
    for _ in range(4):
        try:
            count_request(rate_limits, "verify", "u1", 1, 3600, account="u1")
        except RateLimited as hit:
            hits.append(hit.first_hit)

    assert hits == [True, False, False]


def test_the_429_records_under_the_short_write_deadline(client, monkeypatch):
    # A stub can't be slowed by pymongo's deadline, so check the deadline is
    # in force while the 429's event is written (pymongo.timeout(), as for
    # every event: a slow database delays the answer by at most that).
    from pymongo import _csot  # where pymongo.timeout() keeps the current deadline

    seen = []

    class Watching:
        def insert_one(self, document):
            seen.append(_csot.get_timeout())

    monkeypatch.setattr(audit, "_collection", lambda: Watching())
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 0)

    assert refused_login(client).status_code == 429
    assert seen and 0 < seen[0] <= audit.WRITE_SECONDS


def test_the_collection_itself_is_fetched_under_the_deadline(client, monkeypatch):
    # On a fresh worker, fetching the collection connects and makes its
    # indexes: that must be inside the short deadline too, or a 429 could
    # wait the client's full server-selection time with the database down.
    from pymongo import _csot

    seen = []

    class Collection:
        def insert_one(self, document):
            pass

    def fetch():
        seen.append(_csot.get_timeout())
        return Collection()

    monkeypatch.setattr(audit, "_collection", fetch)
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 0)

    assert refused_login(client).status_code == 429
    assert seen and 0 < seen[0] <= audit.WRITE_SECONDS


def test_a_failed_record_still_answers_429(client, monkeypatch):
    class Unreachable:
        def insert_one(self, document):
            raise TimeoutError

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 0)

    response = refused_login(client)

    assert response.status_code == 429
    assert "Retry-After" in response.headers


# --- switch_paused / switch_resumed -----------------------------------------------


def test_turning_a_switch_off_and_on_is_recorded(switch_store, audit_events):
    switches.set_switch(switch_store, "signups", False, by="Gabriel", reason="signup flood")
    switches.set_switch(switch_store, "signups", True, by="Gabriel", reason="flood over")

    recorded = [(e["event"], e["reason"], e["user"]) for e in audit_events.find({}, {"_id": 0})]
    assert recorded == [("switch_paused", "signups", None), ("switch_resumed", "signups", None)]


def test_who_and_why_stay_with_the_switch(switch_store, audit_events):
    switches.set_switch(switch_store, "enrollment", False, by="Gabriel", reason="model service down")

    (event,) = events(audit_events, "switch_paused")
    assert "Gabriel" not in str(event)
    assert "model service down" not in str(event)
    record = switch_store.find_one({"_id": "enrollment"})
    assert (record["changed_by"], record["reason"]) == ("Gabriel", "model service down")


def test_setting_a_switch_to_what_it_already_is_records_nothing(switch_store, audit_events):
    # Every switch starts on.
    switches.set_switch(switch_store, "voice_checks", True, by="Gabriel", reason="just checking")
    switches.set_switch(switch_store, "voice_checks", False, by="Gabriel", reason="abuse")
    switches.set_switch(switch_store, "voice_checks", False, by="Nicole", reason="still abuse")

    assert events(audit_events, "switch_resumed") == []
    assert len(events(audit_events, "switch_paused")) == 1


def test_an_unknown_switch_records_nothing(switch_store, audit_events):
    with pytest.raises(ValueError):
        switches.set_switch(switch_store, "everything", False, by="Gabriel", reason="test")

    assert list(audit_events.find()) == []


def test_a_failed_record_still_flips_the_switch(switch_store, monkeypatch, caplog):
    class Unreachable:
        def insert_one(self, document):
            raise TimeoutError

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())

    switches.set_switch(switch_store, "signups", False, by="Gabriel", reason="flood")

    assert switch_store.find_one({"_id": "signups"})["on"] is False
    assert "audit_not_recorded" in caplog.text


def test_the_script_warns_when_posthog_may_not_have_the_event(switch_store, monkeypatch, capsys):
    monkeypatch.setattr(posthog_queue, "flush", lambda seconds=3.0: False)

    script.main(["signups", "off", "--by", "Gabriel", "--reason", "signup flood"], store=switch_store)

    assert "PostHog" in capsys.readouterr().err


def test_the_script_warns_when_a_posthog_send_fails(switch_store, audit_events, monkeypatch, capsys):
    # The queue empties, but the send itself failed: flush() alone would say
    # all is well, so the script also checks what wasn't delivered.
    import httpx

    monkeypatch.setattr(config, "POSTHOG_API_KEY", "test-key")

    def refuse(*args, **kwargs):
        raise httpx.ConnectError("PostHog is down")

    monkeypatch.setattr(posthog_queue._http, "post", refuse)

    script.main(["signups", "off", "--by", "Gabriel", "--reason", "signup flood"], store=switch_store)

    err = capsys.readouterr().err
    assert script.POSTHOG_FAILED in err
    assert script.SAVE_FAILED not in err
    assert len(events(audit_events, "switch_paused")) == 1


def test_the_script_says_when_the_event_wasnt_saved(switch_store, monkeypatch, capsys):
    class Unreachable:
        def insert_one(self, document):
            raise TimeoutError

    monkeypatch.setattr(audit, "_collection", lambda: Unreachable())

    script.main(["signups", "off", "--by", "Gabriel", "--reason", "signup flood"], store=switch_store)

    err = capsys.readouterr().err
    assert script.SAVE_FAILED in err
    # Nothing claims it's in the database, and the switch still flipped.
    assert "still in the security events" not in err
    assert switch_store.find_one({"_id": "signups"})["on"] is False


def test_the_script_is_quiet_when_everything_is_recorded(switch_store, audit_events, capsys):
    script.main(["signups", "off", "--by", "Gabriel", "--reason", "signup flood"], store=switch_store)

    err = capsys.readouterr().err
    assert script.SAVE_FAILED not in err
    assert script.POSTHOG_FAILED not in err


def test_an_unchanged_switch_warns_about_nothing(switch_store, monkeypatch, capsys):
    # Nothing changed, so nothing was recorded or sent, and nothing to warn about.
    monkeypatch.setattr(posthog_queue, "flush", lambda seconds=3.0: False)

    script.main(["signups", "on", "--by", "Gabriel", "--reason", "already on"], store=switch_store)

    assert "Warning" not in capsys.readouterr().err


def test_set_switch_says_whether_the_event_was_saved(switch_store, audit_events, monkeypatch):
    assert switches.set_switch(switch_store, "signups", False, by="Gabriel", reason="flood") is True
    assert switches.set_switch(switch_store, "signups", False, by="Gabriel", reason="still") is None

    monkeypatch.setattr(audit, "_collection", lambda: None)
    assert switches.set_switch(switch_store, "signups", True, by="Gabriel", reason="over") is False


def test_a_failed_posthog_send_is_counted(monkeypatch):
    import httpx

    monkeypatch.setattr(config, "POSTHOG_API_KEY", "test-key")
    monkeypatch.setattr(posthog_queue._http, "post", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    before = posthog_queue.not_delivered()

    posthog_queue._send_to_posthog("signup", None, None)

    assert posthog_queue.not_delivered() == before + 1


def test_the_script_records_the_change(switch_store, audit_events, capsys):
    script.main(["signups", "off", "--by", "Gabriel", "--reason", "signup flood"], store=switch_store)

    (event,) = events(audit_events, "switch_paused")
    assert event["reason"] == "signups"
    assert "signups is now OFF" in capsys.readouterr().out


def test_flush_waits_for_posthog_then_gives_up(monkeypatch):
    # Nothing queued: done at once.
    assert posthog_queue.flush(0.5) is True

    monkeypatch.setattr(posthog_queue._queue, "unfinished_tasks", 1)
    started = time.monotonic()
    assert posthog_queue.flush(0.1) is False
    assert time.monotonic() - started < 1


# --- The Activity screen ----------------------------------------------------------


@pytest.mark.parametrize("name", ["voiceprint_replaced", "recovery_code_sent"])
def test_an_owner_sees_their_voice_id_recovery(name, audit_events):
    track(name, "64b000000000000000000001")

    shown = recent_events("64b000000000000000000001")

    assert name in SHOWN_TO_USER
    assert [e["event"] for e in shown] == [name]


@pytest.mark.parametrize("name", ["rate_limited", "switch_paused", "switch_resumed"])
def test_the_new_team_events_are_not_shown_to_users(name, audit_events):
    # Recorded under the account, and still left out of what the user sees.
    track(name, "64b000000000000000000001", reason="login")
    track("login_succeeded", "64b000000000000000000001")

    shown = recent_events("64b000000000000000000001")

    assert name not in SHOWN_TO_USER
    assert [e["event"] for e in shown] == ["login_succeeded"]


def test_the_activity_route_returns_the_recovery_events(client, audit_events, new_account):
    user_id = new_account()
    track("recovery_code_sent", user_id)
    track("voiceprint_replaced", user_id)

    token = create_verified_token(user_id, "session-1")
    response = client.get("/api/activity", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    kinds = [e["kind"] for e in response.json()["events"]]
    assert sorted(kinds) == ["recovery_code_sent", "voiceprint_replaced"]
