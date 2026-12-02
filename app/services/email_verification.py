"""Proving an account's email is theirs: a 6-digit code, emailed at
registration (and again on request), entered in the app. Until then the
account can't log in, holds none of the trip invitations sent to that
address, and has no welcome credits."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EmailVerification, TripMember, User
from app.services import credits
from app.services.mailer import Mail, Mailer, MailNotSent

CODE_TTL = timedelta(minutes=15)
# A new code is only sent this long after the last, so registering or asking
# again can't be used to flood someone's inbox.
RESEND_AFTER = timedelta(seconds=60)
# Wrong guesses before a code stops working (a new one has to be sent).
MAX_ATTEMPTS = 5


def _code_hash(user: User, code: str) -> str:
    return hashlib.sha256(f"{user.id}:{code}".encode()).hexdigest()


def unverified_user(session: Session, email: str) -> User | None:
    return session.scalar(
        select(User).where(User.email == email.lower(), User.email_verified_at.is_(None))
    )


def send_code(session: Session, user: User, mailer: Mailer, now: datetime) -> EmailVerification:
    """Emails the account a new code, replacing any earlier one, unless one
    went out in the last RESEND_AFTER (then that one stands, unsent again).
    Commits. Raises MailNotSent if the email couldn't be sent, leaving no
    code, so asking again sends one straight away."""
    current = session.get(EmailVerification, user.id)
    if current is not None and now - current.sent_at < RESEND_AFTER:
        return current
    code = f"{secrets.randbelow(10**6):06d}"
    if current is None:
        current = EmailVerification(user_id=user.id)
        session.add(current)
    current.code_hash = _code_hash(user, code)
    current.sent_at = now
    current.expires_at = now + CODE_TTL
    current.attempts = 0
    session.commit()
    minutes = int(CODE_TTL.total_seconds() // 60)
    mail = Mail(
        to=user.email,
        subject=f"{code} is your Wravel code",
        text=(
            f"Hi {user.display_name},\n\n"
            f"Enter {code} in Wravel to confirm your email address. "
            f"It works for {minutes} minutes.\n\n"
            "If you didn't sign up for Wravel, you can ignore this email.\n"
        ),
    )
    try:
        mailer.send(mail)
    except MailNotSent:
        session.delete(current)
        session.commit()
        raise
    return current


def verify(session: Session, email: str, code: str, now: datetime) -> User | None:
    """The account, now verified, if `code` is the one last sent to `email`
    and still good; None otherwise (unknown email, already verified, no code,
    expired, too many wrong guesses, or wrong). Verifying links the account
    to trips it was invited to by email and grants its welcome credits.
    Commits either way: a wrong guess counts against the code."""
    user = unverified_user(session, email)
    pending = session.get(EmailVerification, user.id) if user else None
    if user is None or pending is None:
        return None
    if now >= pending.expires_at or pending.attempts >= MAX_ATTEMPTS:
        return None
    if not hmac.compare_digest(pending.code_hash, _code_hash(user, code.strip())):
        pending.attempts += 1
        session.commit()
        return None

    user.email_verified_at = now
    session.delete(pending)
    waiting = select(TripMember).where(TripMember.email == user.email, TripMember.user_id.is_(None))
    for member in session.scalars(waiting):
        member.user = user
    credits.grant_welcome(session, user)
    session.commit()
    return user
