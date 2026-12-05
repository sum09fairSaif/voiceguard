"""Keyed hashes for values that must be matched but never read back (#270).

A plain hash of an email address, an IP address or an id can be reversed by
anyone with a copy of the database and a list to try (a breach list, every
IPv4 address, ids made in order). An HMAC with a server key can't, without
the key. Each use has its own label, so hashes made for one purpose can't be
compared with another's. The key comes from JWT_SECRET, so no setting is
needed; rotating JWT_SECRET restarts whatever is keyed this way.
"""

import hashlib
import hmac

import config

# One label per purpose. Never reuse one for a different kind of value.
LOCKOUT = b"voiceguard-lockout"
EMAIL_ADDRESS = b"voiceguard-email-address"


def keyed_hash(label: bytes, value: str) -> str:
    """A stable, keyed SHA-256 of `value` (64 hex characters): the same value
    and label always give the same result, and nothing leads back to the
    value without the server's secret."""
    key = hmac.new(config.JWT_SECRET.encode("utf-8"), label, hashlib.sha256).digest()
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def address_key(email: str) -> str:
    """What a per-address counter is kept under: never the address itself.
    Not case-sensitive, like the accounts' own addresses."""
    return keyed_hash(EMAIL_ADDRESS, email.lower())
