"""The terms and conditions, for the app and the website (no sign-in), and
their management under /admin/terms. See app/models/terms_version.py for
how versions work."""

import uuid
from datetime import datetime
from typing import Annotated

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import Now, SessionDep
from app.models import TermsVersion
from app.schemas import (
    TermsVersionAdminRead,
    TermsVersionCreate,
    TermsVersionRead,
    TermsVersionSummary,
    TermsVersionUpdate,
)
from app.services import terms

router = APIRouter(prefix="/terms", tags=["terms"])

# Browsers may read the public terms from any site (the website included):
# they're public, and these routes never look at a sign-in, so there is
# nothing for another origin to borrow. Only /terms: everything else stays
# same-origin. Errors carry the header too, so a page can read a 404.
CORS_PREFIX = "/terms"
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "X-Wravel-API-Version",
    "Access-Control-Max-Age": "86400",
}


def _public_terms_path(path: str) -> bool:
    return path == CORS_PREFIX or path.startswith(CORS_PREFIX + "/")


async def terms_cors(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """HTTP middleware (app/main.py) adding CORS to /terms, and answering
    its preflights."""
    if not _public_terms_path(request.url.path):
        return await call_next(request)
    if request.method == "OPTIONS" and "access-control-request-method" in request.headers:
        return Response(status_code=status.HTTP_204_NO_CONTENT, headers=CORS_HEADERS)
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


# Mounted under /admin, which applies the admin gate (see app/api/admin.py).
admin_router = APIRouter(prefix="/terms", tags=["admin/terms"])


@router.get("", response_model=TermsVersionRead)
def read_terms(
    session: SessionDep,
    now: Now,
    at: Annotated[
        AwareDatetime | None,
        Query(description="the version in force at this time (with its zone); now when omitted"),
    ] = None,
) -> TermsVersion:
    """The terms and conditions in force now, or at `at`: what someone who
    created their account then agreed to. 404 if none were in force yet. No
    sign-in needed."""
    version = terms.in_force(session, at or now)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No terms were in force then")
    return version


@router.get("/versions", response_model=list[TermsVersionSummary])
def list_terms_versions(session: SessionDep, now: Now) -> list[TermsVersion]:
    """Every version that has taken effect, newest first, without the text
    (GET /terms?at=<effective_at> or /terms/versions/{id} has it). Versions
    scheduled for later aren't shown. No sign-in needed."""
    return list(
        session.scalars(
            select(TermsVersion)
            .where(TermsVersion.effective_at <= now)
            .order_by(TermsVersion.effective_at.desc())
        )
    )


@router.get("/versions/{version_id}", response_model=TermsVersionRead)
def read_terms_version(version_id: uuid.UUID, session: SessionDep, now: Now) -> TermsVersion:
    """One version that has taken effect. No sign-in needed."""
    version = session.get(TermsVersion, version_id)
    if version is None or version.effective_at > now:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Terms version not found")
    return version


# --- admin ---


def _get_version(session: SessionDep, version_id: uuid.UUID) -> TermsVersion:
    version = session.get(TermsVersion, version_id)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Terms version not found")
    return version


def _commit(session: SessionDep, version: TermsVersion) -> TermsVersion:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "A version already takes effect at that time"
        ) from None
    session.refresh(version)
    return version


def _not_in_the_past(effective_at: datetime, now: datetime) -> None:
    if effective_at < now:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "effective_at can't be in the past: people have signed up since",
        )


def _still_scheduled(version: TermsVersion, now: datetime) -> None:
    if version.effective_at <= now:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This version has taken effect and people have agreed to it; publish a new one",
        )


@admin_router.post(
    "",
    response_model=TermsVersionAdminRead,
    status_code=status.HTTP_201_CREATED,
    summary="[admin] Publish terms version",
)
def create_terms_version(
    payload: TermsVersionCreate, session: SessionDep, now: Now
) -> TermsVersion:
    """A new version of the terms, in force from `effective_at` (now when
    omitted, or a time to come). 409 if another version takes effect at the
    same moment."""
    effective_at = payload.effective_at or now
    _not_in_the_past(effective_at, now)
    version = TermsVersion(effective_at=effective_at, title=payload.title, body=payload.body)
    session.add(version)
    return _commit(session, version)


@admin_router.get(
    "", response_model=list[TermsVersionAdminRead], summary="[admin] List terms versions"
)
def list_all_terms_versions(session: SessionDep) -> list[TermsVersion]:
    """Every version, scheduled ones included, latest `effective_at` first."""
    return list(session.scalars(select(TermsVersion).order_by(TermsVersion.effective_at.desc())))


@admin_router.patch(
    "/{version_id}",
    response_model=TermsVersionAdminRead,
    summary="[admin] Update scheduled terms version",
)
def update_terms_version(
    version_id: uuid.UUID, payload: TermsVersionUpdate, session: SessionDep, now: Now
) -> TermsVersion:
    """Edit a version that hasn't taken effect yet; 409 once it has."""
    version = _get_version(session, version_id)
    _still_scheduled(version, now)
    changes = payload.model_dump(exclude_unset=True)
    for field in ("effective_at", "title", "body"):
        if field in changes and changes[field] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{field} cannot be null")
    if "effective_at" in changes:
        _not_in_the_past(changes["effective_at"], now)
    for field, value in changes.items():
        setattr(version, field, value)
    return _commit(session, version)


@admin_router.delete(
    "/{version_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="[admin] Delete scheduled terms version",
)
def delete_terms_version(version_id: uuid.UUID, session: SessionDep, now: Now) -> None:
    """Withdraw a version that hasn't taken effect yet; 409 once it has."""
    version = _get_version(session, version_id)
    _still_scheduled(version, now)
    session.delete(version)
    session.commit()
