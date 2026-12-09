"""Deleting your account from Settings (#253)."""

import pytest
from bson import ObjectId

import config
from audit import hashed, recent_events
from challenges import create_challenge
from email_sender import EmailUnavailable, get_optional_email_sender
from email_verification import issue_code
from enrollment import add_sample, issue_prompt
from main import app
from password_reset import issue_token
from security import create_access_token, create_verified_token, hash_password
from voice_attempts import record_outcome
from voiceprints import save_voiceprint

URL = "/api/account"
EMAIL = "sam@example.com"
PASSWORD = "correct-horse-battery"
CLIENT = {"CF-Connecting-IP": "203.0.113.1"}


class Outbox:
    def __init__(self):
        self.sent = []
        self.fail = False

    def __call__(self, to, subject, text, purpose, *, user_id=None):
        if self.fail:
            raise EmailUnavailable("The email provider refused the email: status=500 error=-.")
        self.sent.append({"to": to, "subject": subject, "text": text, "purpose": purpose})


@pytest.fixture
def outbox(client):
    box = Outbox()
    app.dependency_overrides[get_optional_email_sender] = lambda: box
    return box


@pytest.fixture(autouse=True)
def cloudflare_source(monkeypatch):
    monkeypatch.setattr(config, "CLIENT_IP_SOURCE", "cf-connecting-ip")


@pytest.fixture
def account(users, voiceprints):
    user_id = ObjectId()
    users.insert_one({"_id": user_id, "full_name": "Sam Doe", "email": EMAIL, "password_hash": hash_password(PASSWORD)})
    save_voiceprint(voiceprints, str(user_id), [0.1] * 192)
    return str(user_id)


@pytest.fixture
def everything(
    client,
    account,
    enrollments,
    enroll_prompts,
    challenges,
    password_resets,
    email_codes,
    recovery_codes,
    voice_failures,
    login_failures,
):
    """A record in every per-account collection, made the way the app makes them."""
    add_sample(enrollments, account, [0.2] * 192)
    issue_prompt(enroll_prompts, account)
    create_challenge(challenges, account)
    issue_token(password_resets, account)
    issue_code(email_codes, account)
    issue_code(recovery_codes, account)
    record_outcome(voice_failures, account, "rejected")
    # A wrong password at sign-in, from this client.
    client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-horse-battery"}, headers=CLIENT)
    assert login_failures.count_documents({}) == 2
    return {
        "enrollments": enrollments,
        "enroll_prompts": enroll_prompts,
        "challenges": challenges,
        "password_resets": password_resets,
        "email_codes": email_codes,
        "recovery_codes": recovery_codes,
        "voice_failures": voice_failures,
        "login_failures": login_failures,
    }


def verified(user_id, sid="s1"):
    return {"Authorization": f"Bearer {create_verified_token(user_id, sid)}", **CLIENT}


def delete(client, user_id, password=PASSWORD, headers=None):
    return client.request("DELETE", URL, json={"password": password}, headers=headers or verified(user_id))


# --- Deleting ----------------------------------------------------------------------


def test_deleting_removes_the_account_and_every_record(client, account, everything, users, voiceprints):
    for name, collection in everything.items():
        assert collection.count_documents({}) > 0, name

    response = delete(client, account)

    assert response.status_code == 200
    assert response.json() == {"detail": "Your account was deleted."}
    assert users.find_one({"_id": ObjectId(account)}) is None
    assert voiceprints.count_documents({}) == 0
    for name, collection in everything.items():
        assert collection.count_documents({}) == 0, name


def test_the_owner_is_emailed(client, account, outbox):
    delete(client, account)

    [email] = outbox.sent
    assert email["to"] == EMAIL
    assert email["purpose"] == "account_deleted"
    assert "deleted" in email["subject"]


def test_the_deletion_stands_if_the_email_cant_be_sent(client, account, outbox, users, caplog):
    outbox.fail = True

    assert delete(client, account).status_code == 200
    assert users.find_one({"_id": ObjectId(account)}) is None
    assert "account_deleted_notice_not_sent" in caplog.text


def test_an_event_is_recorded_under_the_coded_id(client, account, audit_events):
    delete(client, account)

    (event,) = list(audit_events.find({"event": "account_deleted"}))
    assert event["user"] == hashed(account)
    assert EMAIL not in str(event)


def test_every_session_ends(client, account):
    other_device = verified(account, "s2")

    delete(client, account)

    assert client.get("/api/me", headers=verified(account)).status_code == 401
    assert client.get("/api/me", headers=other_device).status_code == 401
    password_only = {"Authorization": f"Bearer {create_access_token(account, session_id='s3')}"}
    assert client.post("/api/challenge", headers=password_only).status_code == 401


def test_the_cookie_is_cleared(client, account):
    response = delete(client, account)

    assert "max-age=0" in response.headers.get("set-cookie", "").lower()


def test_the_address_can_sign_up_again_as_a_new_account(client, account, audit_events, voiceprints, users):
    delete(client, account)

    response = client.post("/api/auth/signup", json={"full_name": "Sam Doe", "email": EMAIL, "password": PASSWORD})

    assert response.status_code in (200, 201)
    new_id = str(users.find_one({"email": EMAIL})["_id"])
    assert new_id != account
    assert voiceprints.find_one({"_id": new_id}) is None
    # The old account's Activity doesn't follow the address.
    assert [e["event"] for e in recent_events(new_id)] == ["signup"]


# --- Refused -----------------------------------------------------------------------


def test_a_wrong_password_deletes_nothing(client, account, users, voiceprints, audit_events):
    response = delete(client, account, password="wrong-horse-battery")

    assert response.status_code == 400
    assert response.json()["detail"] == "The password is incorrect."
    assert users.find_one({"_id": ObjectId(account)}) is not None
    assert voiceprints.count_documents({}) == 1
    # The owner sees it on the Activity screen, like any wrong password.
    (event,) = list(audit_events.find({"event": "login_failed"}))
    assert event["reason"] == "delete_account"
    assert list(audit_events.find({"event": "account_deleted"})) == []


def test_wrong_passwords_count_towards_the_sign_in_lockout(client, account, users, monkeypatch):
    monkeypatch.setattr(config, "LOGIN_MAX_FAILURES", 2)
    assert delete(client, account, password="wrong-1").status_code == 400

    assert delete(client, account, password="wrong-2").status_code == 423
    # Locked: even the right password waits.
    assert delete(client, account).status_code == 423
    assert users.find_one({"_id": ObjectId(account)}) is not None
    sign_in = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=CLIENT)
    assert sign_in.status_code == 423


def test_a_password_only_session_is_refused(client, account, users):
    password_only = {"Authorization": f"Bearer {create_access_token(account, session_id='s1')}"}

    response = delete(client, account, headers=password_only)

    assert response.status_code == 403
    assert users.find_one({"_id": ObjectId(account)}) is not None


def test_no_session_is_refused(client, account, users):
    assert client.request("DELETE", URL, json={"password": PASSWORD}).status_code == 401
    assert users.find_one({"_id": ObjectId(account)}) is not None


def test_a_password_is_required(client, account):
    assert client.request("DELETE", URL, json={}, headers=verified(account)).status_code == 422
    assert client.request("DELETE", URL, json={"password": ""}, headers=verified(account)).status_code == 422


def test_deleting_twice_is_refused_the_second_time(client, account):
    assert delete(client, account).status_code == 200

    assert delete(client, account).status_code == 401


def test_only_your_own_account_is_deleted(client, account, users, voiceprints):
    other = ObjectId()
    users.insert_one(
        {"_id": other, "full_name": "Alex", "email": "alex@example.com", "password_hash": hash_password(PASSWORD)}
    )
    save_voiceprint(voiceprints, str(other), [0.3] * 192)

    delete(client, account)

    assert users.find_one({"_id": other}) is not None
    assert voiceprints.find_one({"_id": str(other)}) is not None


def test_a_database_failure_leaves_the_account_to_try_again(client, account, users, voiceprints, monkeypatch):
    # Fails part-way: the voiceprint is already gone, the account isn't.
    from pymongo.errors import ServerSelectionTimeoutError

    import account_deletion

    real = account_deletion.clear_failures

    def failing(collection, subject):
        raise ServerSelectionTimeoutError("down")

    monkeypatch.setattr(account_deletion, "clear_failures", failing)
    assert delete(client, account).status_code == 503
    assert users.find_one({"_id": ObjectId(account)}) is not None
    assert voiceprints.count_documents({}) == 0

    # The same session tries again, and it goes through.
    monkeypatch.setattr(account_deletion, "clear_failures", real)
    assert delete(client, account).status_code == 200
    assert users.find_one({"_id": ObjectId(account)}) is None


def test_deleting_is_limited_per_client(client, account, monkeypatch):
    monkeypatch.setattr(config, "LOGIN_CLIENT_LIMIT", 1)
    delete(client, account, password="wrong")

    assert delete(client, account).status_code == 429
