"""Email addresses in limits and lockouts are keyed hashes (#270)."""

import hashlib
from datetime import UTC, datetime

import pytest

import audit
import config
import keyed_hash
from keyed_hash import EMAIL_CODE, LOCKOUT, RESET_REQUEST, address_key
from keyed_hash import keyed_hash as kh
from login_lockout import _key, login_subjects

EMAIL = "sam@example.com"


def plain(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- The helper --------------------------------------------------------------------


def test_the_same_value_gives_the_same_key():
    assert kh(LOCKOUT, EMAIL) == kh(LOCKOUT, EMAIL)
    assert kh(LOCKOUT, EMAIL) != kh(LOCKOUT, "alex@example.com")


def test_the_key_isnt_the_plain_hash_anyone_could_compute():
    assert kh(EMAIL_CODE, EMAIL) != plain(EMAIL)
    assert EMAIL not in kh(EMAIL_CODE, EMAIL)
    assert len(kh(EMAIL_CODE, EMAIL)) == 64


def test_the_key_changes_with_the_server_secret(monkeypatch):
    monkeypatch.setattr(config, "JWT_SECRET", "secret-one")
    first = kh(EMAIL_CODE, EMAIL)

    monkeypatch.setattr(config, "JWT_SECRET", "secret-two")

    assert kh(EMAIL_CODE, EMAIL) != first


def test_each_purpose_has_its_own_label():
    # Hashes made for one purpose can't be matched against another's.
    assert kh(LOCKOUT, EMAIL) != kh(EMAIL_CODE, EMAIL)
    assert kh(EMAIL_CODE, EMAIL)[:16] != audit.hashed(EMAIL)
    assert len({LOCKOUT, EMAIL_CODE, RESET_REQUEST}) == 3


def test_each_email_action_has_its_own_key():
    # An address's email-code requests can't be linked to its reset requests.
    assert address_key(EMAIL_CODE, EMAIL) != address_key(RESET_REQUEST, EMAIL)


def test_an_empty_secret_is_refused(monkeypatch):
    # A key made from an empty secret is one anyone can make.
    monkeypatch.setattr(config, "JWT_SECRET", "")

    with pytest.raises(config.NotConfigured):
        kh(LOCKOUT, EMAIL)
    with pytest.raises(config.NotConfigured):
        address_key(EMAIL_CODE, EMAIL)


def test_a_reset_without_a_secret_uses_up_no_allowance(client, rate_limits, monkeypatch):
    # Refused before anything is counted, so the shared reset cap isn't
    # spent on requests that can't succeed and resets work once it's fixed.
    from email_sender import get_email_sender
    from main import app

    # A sender, so the route itself runs (not a 503 for missing email settings).
    app.dependency_overrides[get_email_sender] = lambda: lambda *args, **kwargs: None
    monkeypatch.setattr(config, "JWT_SECRET", "")

    for _ in range(3):
        assert client.post("/api/auth/password-reset", json={"email": EMAIL}).status_code == 503

    assert rate_limits.count_documents({}) == 0


def test_a_sign_in_without_a_secret_is_a_503_that_names_nothing(client, monkeypatch):
    monkeypatch.setattr(config, "JWT_SECRET", "")

    response = client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-horse-battery"})

    assert response.status_code == 503
    assert "JWT_SECRET" not in response.text


def test_address_keys_ignore_case():
    assert address_key(EMAIL_CODE, "Sam@Example.com") == address_key(EMAIL_CODE, EMAIL)


# --- Where it's used ---------------------------------------------------------------


def test_lockout_records_are_keyed():
    this_client, everyone = login_subjects("abc", EMAIL)

    assert _key(everyone) == kh(LOCKOUT, everyone)
    assert _key(everyone) != plain(everyone)
    assert _key(this_client) != plain(this_client)


def test_a_wrong_password_stores_no_plain_hash_of_the_address(client, login_failures):
    client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-horse-battery"})

    stored = [record["_id"] for record in login_failures.find()]
    assert stored
    for key in stored:
        # Neither the subject's plain hash nor the bare address's.
        assert key not in (plain(f"account:{EMAIL}"), plain(EMAIL))
        assert EMAIL not in key


def test_the_lockout_still_locks(client, users, monkeypatch):
    from security import hash_password

    monkeypatch.setattr(config, "LOGIN_MAX_FAILURES", 2)
    users.insert_one({"full_name": "Sam Doe", "email": EMAIL, "password_hash": hash_password("correct-horse-battery")})

    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-1"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-2"}).status_code == 423
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "correct-horse-battery"}).status_code == 423


def test_a_right_password_before_the_limit_clears_the_count(client, users, monkeypatch):
    # Found under the keyed key, so it's cleared: the next wrong password
    # starts a fresh count instead of locking.
    from security import hash_password

    monkeypatch.setattr(config, "LOGIN_MAX_FAILURES", 2)
    users.insert_one(
        {
            "full_name": "Sam Doe",
            "email": EMAIL,
            "password_hash": hash_password("correct-horse-battery"),
            "created_at": datetime.now(UTC),
        }
    )

    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-1"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "correct-horse-battery"}).status_code == 200

    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong-2"}).status_code == 401


def test_the_reset_counter_is_keyed_and_still_limits(client, rate_limits, monkeypatch):
    monkeypatch.setattr(config, "PASSWORD_RESET_EMAIL_LIMIT", 1)
    from email_sender import get_email_sender
    from main import app

    app.dependency_overrides[get_email_sender] = lambda: lambda *args, **kwargs: None

    assert client.post("/api/auth/password-reset", json={"email": EMAIL}).status_code == 202
    assert client.post("/api/auth/password-reset", json={"email": EMAIL}).status_code == 429

    ids = [record["_id"] for record in rate_limits.find()]
    assert any(address_key(RESET_REQUEST, EMAIL) in i for i in ids)
    assert not any(plain(EMAIL) in i or EMAIL in i for i in ids)


@pytest.mark.parametrize("name", ["LOCKOUT", "EMAIL_CODE", "RESET_REQUEST"])
def test_labels_differ_from_the_older_ones(name):
    # audit.py and client_address.py derive their keys under other labels.
    assert getattr(keyed_hash, name) not in (b"voiceguard-audit-user-id", b"voiceguard-client-address")
