import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()

# Verified against when the email is unknown, so a login attempt costs the
# same whether or not the account exists.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        _hasher.verify(password_hash or _DUMMY_HASH, password)
    except (VerificationError, InvalidHashError):
        return False
    return password_hash is not None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Tokens are high-entropy random strings, so a plain fast hash is enough
    to keep a leaked database from yielding usable tokens."""
    return hashlib.sha256(token.encode()).hexdigest()


def email_hash(email: str, key: str) -> str:
    """Stands in for an email in records that must recognise it without
    keeping it. The same email always gives the same hash, and it can't be
    turned back into one. Keyed (EMAIL_HASH_KEY) because emails are guessable:
    without the key, nobody can check whether a given email is on record."""
    return hmac.new(key.encode(), email.lower().encode(), hashlib.sha256).hexdigest()
