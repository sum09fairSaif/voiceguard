import math
from datetime import UTC, datetime

from fastapi import Request
from pymongo import ReturnDocument
from pymongo.collection import Collection

import config
from client_address import client_key


class RateLimited(Exception):
    """The user has made too many requests of this kind for now.

    `action` names the limit that was hit (e.g. "login", "verify-day") and
    `account` is the account's id when the limit counts by account, else None.
    `first_hit` is True only for the first request refused in this window.
    main.py records the first hit as a `rate_limited` security event (#251)."""

    def __init__(
        self,
        retry_after: int,
        action: str | None = None,
        account: str | None = None,
        first_hit: bool = False,
    ):
        super().__init__(f"Rate limited, retry in {retry_after}s.")
        self.retry_after = retry_after
        self.action = action
        self.account = account
        self.first_hit = first_hit


def count_request(
    rate_limits: Collection,
    action: str,
    user_id: str,
    limit: int,
    window_seconds: int,
    now: datetime | None = None,
    account: str | None = None,
    reason: str | None = None,
) -> None:
    """Count one request and raise RateLimited if the user is over `limit`
    for the current window. Windows are fixed blocks of time (e.g. each
    clock hour), so a user can make up to 2 x limit requests either side
    of a window edge; that's fine for capping cost.

    Pass `account` only when `user_id` is an account's id (never an address,
    a hash of one, a client key or "all"): it is what a hit is recorded
    under. `reason` overrides the action word recorded for a hit."""
    now = now or datetime.now(UTC)
    window_start = math.floor(now.timestamp() / window_seconds) * window_seconds
    window_end = datetime.fromtimestamp(window_start + window_seconds, UTC)
    # Add one and read the new count in a single step, so requests arriving
    # at the same moment can't all slip under the limit.
    counter = rate_limits.find_one_and_update(
        {"_id": f"{action}:{user_id}:{window_start}"},
        # "keyed" marks a counter made since #270, so the one-off clean-up
        # of plain-hash ones (scripts/clear_address_counters.py) keeps it.
        {"$inc": {"count": 1}, "$setOnInsert": {"expires_at": window_end, "keyed": True}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    if counter["count"] > limit:
        raise RateLimited(
            retry_after=max(1, math.ceil((window_end - now).total_seconds())),
            action=reason or action,
            account=account,
            # The count goes up by exactly one per request, so only one
            # request in a window sees limit + 1.
            first_hit=counter["count"] == limit + 1,
        )


def count_client_request(rate_limits: Collection, action: str, request: Request, limit: int) -> None:
    """Count one request of this kind from this client (its address, hashed)
    and raise RateLimited if it's over `limit` for the current window. Skipped
    when the client can't be told (see client_address.py): the per-account
    limits and the all-users backstops still apply."""
    key = client_key(request)
    if key is None:
        return
    # Recorded under the plain action word: the client key is a hashed
    # address, so it never reaches the security events.
    count_request(rate_limits, f"{action}-client", key, limit, config.RATE_LIMIT_WINDOW_SECONDS, reason=action)
