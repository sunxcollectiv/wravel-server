import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import CurrentAccessToken, Now, SessionDep
from app.config import get_settings
from app.models import AccessToken, User
from app.schemas import (
    Credentials,
    EmailVerificationRequest,
    ForgotPasswordRequest,
    PasswordResetRequest,
    ResendCodeRequest,
    TokenRead,
    UserCreate,
    VerificationSent,
)
from app.security import hash_password, hash_token, new_token, verify_password
from app.services import email_verification, mail_templates, password_reset
from app.services.email_limits import TooManyTries
from app.services.mailer import Mailer, MailNotSent, get_mailer

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)


def _issue_token(session: Session, user: User) -> TokenRead:
    token = new_token()
    access_token = AccessToken(
        user=user,
        token_hash=hash_token(token),
        expires_at=datetime.now(UTC) + timedelta(days=get_settings().access_token_ttl_days),
    )
    session.add(access_token)
    session.commit()
    return TokenRead(token=token, expires_at=access_token.expires_at, user=user)


MailerDep = Annotated[Mailer, Depends(get_mailer)]


def _too_many(exc: TooManyTries, now: datetime) -> HTTPException:
    """429 with a sentence the apps can show as it is, and Retry-After."""
    seconds = max(1, math.ceil((exc.retry_at - now).total_seconds()))
    hours = math.ceil(seconds / 3600)
    wait = "an hour" if hours == 1 else f"{hours} hours"
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"{exc}. Try again in {wait}.",
        headers={"Retry-After": str(seconds)},
    )


def _send_code(session: Session, user: User, mailer: Mailer, now: datetime) -> VerificationSent:
    try:
        pending = email_verification.send_code(session, user, mailer, now)
    except MailNotSent:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Couldn't send the verification email"
        ) from None
    except TooManyTries as exc:
        raise _too_many(exc, now) from None
    return VerificationSent(email=user.email, expires_at=pending.expires_at)


@router.post("/register", response_model=VerificationSent, status_code=status.HTTP_202_ACCEPTED)
def register(
    payload: UserCreate, session: SessionDep, mailer: MailerDep, now: Now
) -> VerificationSent:
    """Creates the account and emails a 6-digit code to the address; no token
    yet. POST /auth/verify-email with the code to finish and get one. 409 if a
    verified account has the email. An unverified one is taken over: its
    password and details are replaced, since whoever registered it hadn't
    shown the address was theirs. A code goes out at most once a minute
    (`expires_at` is that of the code already sent, if one just went), and
    at most 10 a day: then it's a 429 with Retry-After, and the details are
    still saved. 503 if the email couldn't be sent; registering again
    retries."""
    fields = payload.model_dump(exclude={"password"})
    user = email_verification.unverified_user(session, payload.email)
    if user is None:
        user = User(**fields, password_hash=hash_password(payload.password))
        session.add(user)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "Email is already registered") from None
    else:
        for name, value in fields.items():
            setattr(user, name, value)
        user.password_hash = hash_password(payload.password)
        # Whoever registers now is the one creating the account, agreeing to
        # the terms in force now (app/services/terms.py), as a new one would.
        user.created_at = func.now()
    return _send_code(session, user, mailer, now)


@router.post("/verify-email", response_model=TokenRead)
def verify_email(payload: EmailVerificationRequest, session: SessionDep, now: Now) -> TokenRead:
    """Finishes registering with the code that was emailed and the password
    they registered with, and logs in. The password has to match: registering
    again replaces it, so the code alone can't hand the account to whoever
    registered the address last. Verifying puts their welcome credits on
    their balance (once per inbox, even if an earlier account with it was
    deleted) and links the account to any trips they were added to by email.
    A code works for 15 minutes and for 5 failed tries; one 400 covers every
    reason it didn't work (send a new one with POST /auth/resend-code, or
    register again). After 20 failed tries in a day, across codes, it's a
    429 with Retry-After until the day is up."""
    try:
        user = email_verification.verify(
            session, payload.email, payload.code, payload.password, now
        )
    except TooManyTries as exc:
        raise _too_many(exc, now) from None
    if user is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "That code is wrong or has expired, or the password doesn't match",
        )
    return _issue_token(session, user)


@router.post("/resend-code", status_code=status.HTTP_204_NO_CONTENT)
def resend_code(payload: ResendCodeRequest, session: SessionDep, mailer: MailerDep, now: Now) -> None:
    """Emails a new code to an account that hasn't verified its email (at
    most once a minute, and 10 times a day). 204 whether or not there is one
    or a code went out, so this doesn't reveal which emails have accounts."""
    user = email_verification.unverified_user(session, payload.email)
    if user is not None:
        try:
            email_verification.send_code(session, user, mailer, now)
        except TooManyTries:
            pass
        except MailNotSent:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Couldn't send the verification email"
            ) from None


@router.post("/login", response_model=TokenRead)
def login(payload: Credentials, session: SessionDep, mailer: MailerDep, now: Now) -> TokenRead:
    """Log in with email and password and get a fresh bearer token (good for
    `access_token_ttl_days`). A wrong password and an unknown email return the
    same 401, so the response never reveals whether an account exists. With
    the right password but an email not yet verified it's a 403 with
    `{"detail": {"message", "reason": "email_unverified", "email",
    "expires_at"}}`, and a new code is sent (at most once a minute): go on
    to POST /auth/verify-email. Past the day's 10 codes it's a 429 instead."""
    user = session.scalar(select(User).where(User.email == payload.email))
    if not verify_password(payload.password, user.password_hash if user else None):
        # Same answer for an unknown email and a wrong password.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect email or password")
    if not user.is_verified:
        sent = _send_code(session, user, mailer, now)
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            {
                "message": "Confirm your email to log in",
                "reason": "email_unverified",
                **sent.model_dump(mode="json"),
            },
        )
    return _issue_token(session, user)


@router.post("/forgot-password", status_code=status.HTTP_204_NO_CONTENT)
def forgot_password(
    payload: ForgotPasswordRequest, session: SessionDep, mailer: MailerDep, now: Now
) -> None:
    """Emails a link that opens the app to choose a new password (POST
    /auth/reset-password with the token from it). 204 whether or not the
    email has an account, so this doesn't reveal which do; an account that
    hasn't verified its email gets nothing (registering again replaces its
    password). At most one link a minute and 10 a day; past that, nothing is
    sent and it's still a 204. 503 if the email couldn't be sent."""
    try:
        password_reset.send_link(session, payload.email, mailer, now)
    except TooManyTries:
        pass
    except MailNotSent:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Couldn't send the reset email"
        ) from None


@router.post("/reset-password", response_model=TokenRead)
def reset_password(
    payload: PasswordResetRequest, session: SessionDep, mailer: MailerDep, now: Now
) -> TokenRead:
    """Sets a new password with the token from a reset link, and logs in.
    The link works once, for 30 minutes, and only the latest one sent works.
    Every other device is signed out and stops getting pushes (register this
    one again), and the account is emailed that its password changed. 400 if the link is used up, expired or unknown."""
    user = password_reset.reset(session, payload.token, payload.password, now)
    if user is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This reset link has expired or was already used. Ask for a new one.",
        )
    try:
        mailer.send(mail_templates.password_changed(user.email))
    except MailNotSent:
        logger.warning("Couldn't tell user %s their password was changed", user.id)
    return _issue_token(session, user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(access_token: CurrentAccessToken, session: SessionDep) -> None:
    """Revoke the bearer token used for this call, ending just this session.
    Tokens from other devices keep working."""
    session.delete(access_token)
    session.commit()
