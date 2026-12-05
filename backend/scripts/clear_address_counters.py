"""One-off, right after deploying #270: delete the sign-in lockouts and the
per-address email-code and reset-request counters.

Before #270 these were kept under a plain SHA-256 of the email address,
which a copy of the database could match against a list of addresses. New
ones are keyed with the server's secret, but the old rows stay until they
expire (a lockout within about 45 minutes, a counter at the end of its
window). Deploying already restarts every one of these counts, because the
keys change, so deleting them all costs nothing more: any made in the
minute or two since the deploy restart too.

Not touched: per-client counters (the address is keyed by #254, not here),
everyone-wide caps, failed voice checks, and everything else.

Usage, from backend/ with the virtual environment active, once the deploy is
live:
    python scripts/clear_address_counters.py          # says what it would delete
    python scripts/clear_address_counters.py --yes    # deletes

Uses MONGO_URI from the .env, so it changes whichever database that points
at (production for the team's .env). Never prints the database address.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymongo.collection import Collection

import config
from db import get_login_failures_collection, get_rate_limits_collection

# The per-address counters: "<action>:<address key>:<window>". The anchored
# colon keeps per-client ones ("email_code-client:...") out.
ADDRESS_COUNTERS = {"_id": {"$regex": "^(email_code|password_reset_email):"}}


def main(
    argv: list[str] | None = None,
    login_failures: Collection | None = None,
    rate_limits: Collection | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Delete address-keyed lockouts and counters once, after #270.")
    parser.add_argument("--yes", action="store_true", help="delete them (without it, only counts)")
    args = parser.parse_args(argv)

    login_failures = login_failures if login_failures is not None else get_login_failures_collection()
    rate_limits = rate_limits if rate_limits is not None else get_rate_limits_collection()
    lockouts = login_failures.count_documents({})
    counters = rate_limits.count_documents(ADDRESS_COUNTERS)
    if not args.yes:
        print(f"Would delete {lockouts} sign-in lockout records and {counters} email-code/reset counters.")
        print("Run again with --yes to delete them.")
        return 0
    lockouts = login_failures.delete_many({}).deleted_count
    counters = rate_limits.delete_many(ADDRESS_COUNTERS).deleted_count
    print(f"Deleted {lockouts} sign-in lockout records and {counters} email-code/reset counters.")
    return 0


if __name__ == "__main__":
    from pymongo.errors import PyMongoError

    try:
        sys.exit(main())
    except config.NotConfigured as exc:
        sys.exit(f"Can't reach the database: {exc}")
    except PyMongoError as exc:
        sys.exit(f"Can't reach the database ({type(exc).__name__}). Check your connection and MONGO_URI.")
