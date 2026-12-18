"""API keys: generation, hashing and verification.

A key looks like ``sk-sy-<key_id>.<secret>``. The key id is public and used for lookup;
the secret is 32 random bytes and is shown once, at creation. Only a salted SHA-256 of
the secret is stored. A slow hash buys nothing here because the secret is random, not
a password a person chose.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from .records import KeyRecord

PREFIX = "sk-sy-"


def _hash(salt: str, secret: str) -> str:
    return hashlib.sha256(bytes.fromhex(salt) + secret.encode()).hexdigest()


def new_key(
    *,
    name: str,
    team: str,
    allowed_models: list[str] | None = None,
    rpm: int = 600,
    daily_budget_usd: float | None = None,
    sensitive: bool = False,
    redact: bool = False,
) -> tuple[KeyRecord, str]:
    """Make a key record and its plaintext key. The plaintext is never stored."""
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    record = KeyRecord(
        key_id=key_id,
        name=name,
        team=team,
        salt=salt,
        secret_hash=_hash(salt, secret),
        allowed_models=allowed_models or ["*"],
        rpm=rpm,
        daily_budget_usd=daily_budget_usd,
        sensitive=sensitive,
        redact=redact,
    )
    return record, f"{PREFIX}{key_id}.{secret}"


def parse(api_key: str) -> tuple[str, str] | None:
    """Split a presented key into (key_id, secret), or None if it is malformed."""
    if not api_key.startswith(PREFIX):
        return None
    body = api_key[len(PREFIX) :]
    key_id, sep, secret = body.partition(".")
    if not sep or not key_id or not secret or len(key_id) > 32 or len(secret) > 128:
        return None
    return key_id, secret


def verify(record: KeyRecord, secret: str) -> bool:
    return hmac.compare_digest(record.secret_hash, _hash(record.salt, secret))


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()
