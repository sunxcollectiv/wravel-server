"""Resetting a forgotten password with an emailed link that opens the app.

The link is https://<PUBLIC_URL>/reset-password#token=<token>. The apps
claim that path (Universal Links on iOS, App Links on Android; the files are
served by app/api/app_links.py), so tapping it opens the app's new-password
screen, which posts the token and a new password to POST
/auth/reset-password. The token is after the #, so a browser that opens the
link instead never sends it to the server or its logs. No code to type."""

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AccessToken, PasswordReset, PushDevice, User
from app.security import hash_password
from app.services import mail_templates
from app.services.email_limits import RESEND_AFTER, TooManyTries, restart_day, retry_at
from app.services.mailer import Mailer, MailNotSent

RESET_TTL = timedelta(minutes=30)
MAX_LINKS_PER_DAY = 10


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def reset_link(token: str) -> str:
    return f"{get_settings().public_url.rstrip('/')}/reset-password#token={token}"


def send_link(session: Session, email: str, mailer: Mailer, now: datetime) -> None:
    """Emails a reset link to the verified account with `email`, replacing
    any earlier link; nothing if there's no such account (an unverified one
    registers again instead), or if a link went out in the last
    RESEND_AFTER. Commits. Raises TooManyTries past MAX_LINKS_PER_DAY, and
    MailNotSent if the email couldn't be sent, leaving no working link and
    not counting it."""
    user = session.scalar(
        select(User).where(User.email == email.lower(), User.email_verified_at.is_not(None))
    )
    if user is None:
        return
    current = session.get(PasswordReset, user.id)
    if current is not None and now - current.sent_at < RESEND_AFTER:
        return
    if current is None:
        current = PasswordReset(user_id=user.id, window_started_at=now, links_sent=0)
        session.add(current)
    else:
        restart_day(current, now, "links_sent")
    if current.links_sent >= MAX_LINKS_PER_DAY:
        session.commit()
        raise TooManyTries("Too many reset emails have been sent today", retry_at(current))
    token = secrets.token_urlsafe(32)
    current.token_hash = _token_hash(token)
    current.sent_at = now
    current.expires_at = now + RESET_TTL
    current.links_sent += 1
    session.commit()
    minutes = int(RESET_TTL.total_seconds() // 60)
    try:
        mailer.send(mail_templates.password_reset(user.email, reset_link(token), minutes))
    except MailNotSent:
        # Kept, for its daily count, with a link that no longer works.
        current.expires_at = now
        current.sent_at = now - RESEND_AFTER
        current.links_sent -= 1
        session.commit()
        raise


def reset(session: Session, token: str, password: str, now: datetime) -> User | None:
    """Sets the account's new password if `token` is from its latest link
    and hasn't expired; None otherwise. The link is used up, in the same
    statement that finds it, so two requests with one link can't both
    succeed. Every device is signed out and stops getting pushes (the caller
    logs this one in, and the app registers for pushes again). Commits."""
    user_id = session.scalar(
        delete(PasswordReset)
        .where(PasswordReset.token_hash == _token_hash(token), PasswordReset.expires_at > now)
        .returning(PasswordReset.user_id)
    )
    if user_id is None:
        return None
    user = session.get(User, user_id)
    user.password_hash = hash_password(password)
    session.execute(delete(AccessToken).where(AccessToken.user_id == user.id))
    session.execute(delete(PushDevice).where(PushDevice.user_id == user.id))
    session.commit()
    return user
