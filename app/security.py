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


# Mailboxes that ignore dots in the local part, and the domain each one
# delivers as: j.ane@googlemail.com and jane@gmail.com are one inbox.
_DOTLESS_DOMAINS = {"gmail.com": "gmail.com", "googlemail.com": "gmail.com"}


def canonical_email(email: str) -> str:
    """The inbox an address delivers to, for telling when two addresses are
    one person: lowercased, without a +tag (jane+wravel@ is jane@, on any
    domain, since most providers treat + that way), and for Gmail without
    dots and under one domain. Only for comparing: an account keeps the
    address it registered with."""
    email = email.strip().lower()
    local, at, domain = email.rpartition("@")
    if not at or not local:
        return email
    local = local.split("+", 1)[0] or local
    if domain in _DOTLESS_DOMAINS:
        domain = _DOTLESS_DOMAINS[domain]
        local = local.replace(".", "") or local
    return f"{local}@{domain}"


def email_hash(email: str, key: str) -> str:
    """Stands in for an email in records that must recognise it without
    keeping it. The same email always gives the same hash, and it can't be
    turned back into one. Keyed (EMAIL_HASH_KEY) because emails are guessable:
    without the key, nobody can check whether a given email is on record."""
    return hmac.new(key.encode(), email.lower().encode(), hashlib.sha256).hexdigest()
