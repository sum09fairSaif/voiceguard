"""The one-off clean-up of address-keyed lockouts and counters after #270."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import clear_address_counters as script


def seed(login_failures, rate_limits):
    login_failures.insert_many([{"_id": "a" * 64, "failures": 3}, {"_id": "b" * 64, "failures": 1}])
    rate_limits.insert_many(
        [
            {"_id": f"email_code:{'c' * 64}:1000", "count": 1},
            {"_id": f"password_reset_email:{'d' * 64}:1000", "count": 2},
            # Kept: per-client, everyone-wide and per-account counters.
            {"_id": "email_code-client:abc:1000", "count": 1},
            {"_id": "password_reset:all:1000", "count": 5},
            {"_id": "verify:64b000000000000000000001:1000", "count": 1},
        ]
    )


def test_without_yes_it_only_counts(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)

    assert script.main([], login_failures=login_failures, rate_limits=rate_limits) == 0

    assert login_failures.count_documents({}) == 2
    assert rate_limits.count_documents({}) == 5
    assert "Would delete 2 sign-in lockout records and 2 email-code/reset counters" in capsys.readouterr().out


def test_with_yes_it_deletes_only_the_address_keyed_ones(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)

    script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits)

    assert login_failures.count_documents({}) == 0
    assert sorted(doc["_id"] for doc in rate_limits.find()) == [
        "email_code-client:abc:1000",
        "password_reset:all:1000",
        "verify:64b000000000000000000001:1000",
    ]
    assert "Deleted 2 sign-in lockout records and 2 email-code/reset counters" in capsys.readouterr().out


def test_running_it_twice_is_harmless(login_failures, rate_limits, capsys):
    seed(login_failures, rate_limits)
    script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits)

    assert script.main(["--yes"], login_failures=login_failures, rate_limits=rate_limits) == 0
    assert "Deleted 0 sign-in lockout records and 0 email-code/reset counters" in capsys.readouterr().out
