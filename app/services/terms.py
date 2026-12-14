"""Which version of the terms and conditions applies when.

A version is in force from its `effective_at` until the next one's, so the
terms someone agreed to are the version in force when they created their
account (`users.created_at`)."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import TermsVersion, User


def in_force(session: Session, at: datetime) -> TermsVersion | None:
    """The version in force at `at`; None before the first one."""
    return session.scalar(
        select(TermsVersion)
        .where(TermsVersion.effective_at <= at)
        .order_by(TermsVersion.effective_at.desc())
        .limit(1)
    )


def agreed_by(session: Session, user: User) -> TermsVersion | None:
    """The version `user` agreed to by creating their account; None if they
    signed up before there were any."""
    return in_force(session, user.created_at)
