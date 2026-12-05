"""The one-off clean-up of plain-hash lockouts and counters after #270."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import clear_address_counters as script

from login_lockout import record_failure
from rate_limit import count_request


def seed(login_failures, rate_limits):
    login_failures.insert_many(
        [
            # From before #270.
            {"_id": "a" * 64, "failures": 3},
            {"_id": "b" * 64, "failures": 1},
            # Made since: an active lockout that must not be reset.
            {"_id": "e" * 64, "failures": 5, "keyed": True},
        ]
    )
    rate_limits.insert_many(
        [
            {"_id": f"email_code:{'c' * 64}:1000", "count": 1},
            {"_id": f"password_reset_email:{'d' * 64}:1000", "count": 2},
            # Kept: per-address counters made since #270, and per-client,
            # everyone-wide and per-account counters.
            {"_id": f"email_code:{'f' * 64}:1000", "count": 3, "keyed": True},
            {"_id": f"password_reset_email:{'9' * 64}:1000", "count": 3, "keyed": True},
            {"_id": "email_code-client:abc:1000", "count": 1},
            {"_id": "password_reset:all:1000", "count": 5},
            {"_id": "verify:64b000000000000000000001:1000", "count": 1},
        ]
    )


def test_without_yes_it_only_counts(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)

    assert script.main([], login_failures=login_failures, rate_limits=rate_limits) == 0

    assert login_failures.count_documents({}) == 3
    assert rate_limits.count_documents({}) == 7
    assert "Would delete 2 old sign-in lockout records and 2 old email-code/reset counters" in capsys.readouterr().out


def test_with_yes_it_deletes_only_the_old_address_keyed_ones(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)

    script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits)

    assert [doc["_id"] for doc in login_failures.find()] == ["e" * 64]
    assert sorted(doc["_id"] for doc in rate_limits.find()) == sorted(
        [
            f"email_code:{'f' * 64}:1000",
            f"password_reset_email:{'9' * 64}:1000",
            "email_code-client:abc:1000",
            "password_reset:all:1000",
            "verify:64b000000000000000000001:1000",
        ]
    )
    assert "Deleted 2 old sign-in lockout records and 2 old email-code/reset counters" in capsys.readouterr().out


def test_running_it_twice_is_harmless(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)
    script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits)

    assert script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits) == 0
    assert "Deleted 0 old sign-in lockout records and 0 old email-code/reset counters" in capsys.readouterr().out
    assert login_failures.count_documents({}) == 1
    assert rate_limits.count_documents({}) == 5


def test_lockouts_and_counters_made_now_survive_it(login_failures, rate_limits):
    # Traffic resumes before the clean-up runs: what the live code writes
    # must carry the mark, or the clean-up would reset an active lockout.
    for _ in range(3):
        record_failure(login_failures, "account:someone@example.com", 3, 900, 900)
    count_request(rate_limits, "email_code", "f" * 64, 5, 3600)

    script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits)

    lockout = login_failures.find_one()
    assert lockout["failures"] == 3 and "locked_until" in lockout
    assert rate_limits.find_one()["count"] == 1
