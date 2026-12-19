import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import api_versions, app_releases
from app.db import get_session
from app.models import AccessToken, AppPlatform, ServiceToken, Trip, TripMember, TripRole, User
from app.schemas import AppStatus
from app.security import hash_token
from app.services.trip_lock import NOW_KEY


def get_now() -> datetime:
    """The clock, as a dependency so tests can set it."""
    return datetime.now(UTC)


Now = Annotated[datetime, Depends(get_now)]


def get_request_session(
    session: Annotated[Session, Depends(get_session)], now: Now
) -> Session:
    """The request's session, told the request's time, so what runs on its
    flushes (a trip's lock staying put once it has passed, see
    app.services.trip_lock) reads the same clock the handler does."""
    session.info[NOW_KEY] = now
    return session


SessionDep = Annotated[Session, Depends(get_request_session)]

# auto_error=False so get_access_token decides what a missing header returns.
bearer_scheme = HTTPBearer(auto_error=False)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


def get_access_token(
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> AccessToken:
    if credentials is None:
        raise _unauthorized("Not authenticated")
    access_token = session.scalar(
        select(AccessToken).where(
            AccessToken.token_hash == hash_token(credentials.credentials),
            AccessToken.expires_at > datetime.now(UTC),
        )
    )
    if access_token is None:
        raise _unauthorized("Invalid or expired token")
    return access_token


CurrentAccessToken = Annotated[AccessToken, Depends(get_access_token)]


def get_current_user(access_token: CurrentAccessToken) -> User:
    return access_token.user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_api_version(
    version: Annotated[
        str | None,
        Header(alias="X-Wravel-API-Version", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    ] = None,
) -> date:
    """The dated response contract the app was built against, from
    `X-Wravel-API-Version` (see app.api_versions). Apps released before the
    header existed don't send it, and get the original contract."""
    if version is None:
        return api_versions.ORIGINAL
    try:
        return date.fromisoformat(version)
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "X-Wravel-API-Version must be a date, YYYY-MM-DD",
        ) from None


ApiVersion = Annotated[date, Depends(get_api_version)]


async def bind_api_version(version: ApiVersion) -> None:
    """Makes the request's API version readable by response schemas
    (`api_versions.current()`). On every route (see app/main.py). Async on
    purpose: it runs in the request's own context, which the endpoint and the
    response serialization then inherit. A sync dependency would set it in a
    worker thread's copy, and lose it."""
    api_versions.set_current(version)


def get_app_status(
    session: SessionDep,
    # Named apart from any route's own parameters: this runs on every route,
    # and a route's {platform} would otherwise be taken for this header.
    app_platform: Annotated[AppPlatform | None, Header(alias="X-Wravel-Platform")] = None,
    app_version: Annotated[str | None, Header(alias="X-Wravel-App-Version", max_length=40)] = None,
    user_agent: Annotated[str | None, Header()] = None,
) -> AppStatus | None:
    """Where the calling app stands against its store releases, from
    `X-Wravel-Platform` and `X-Wravel-App-Version` (see app.app_releases).
    An app that sends no version is taken to be 1.0, and one that names no
    platform is recognised by its User-Agent. None when the caller is neither:
    not an app."""
    if app_platform is None:
        app_platform = app_releases.platform_of(user_agent)
    if app_platform is None:
        if app_version is None:
            return None
        # It claims to be an app, and nothing says which. A mistake in the
        # app, refused so it's caught while building it.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "X-Wravel-App-Version needs X-Wravel-Platform",
        )
    try:
        return app_releases.status_for(
            session, app_platform, app_version or app_releases.UNVERSIONED
        )
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "X-Wravel-App-Version must be numbers separated by dots, like 1.4",
        ) from None


CallingAppStatus = Annotated[AppStatus | None, Depends(get_app_status)]

# Answered for every app, retired or not: how an app finds out where it stands.
APP_STATUS_PATH = "/app/status"

# Never version-checked: how an app finds out where it stands, and what lets
# reset links open the app (app/api/app_links.py). The link files are fetched
# by the phone itself (iOS in developer mode, Android verifying App Links)
# with the same networking stack as the app, so they'd be taken for a retired
# app; the reset page is for browsers. None of them read or change anything.
# Listed by path, not by router, so a route added beside them is checked.
UNCHECKED_PATHS = frozenset({
    APP_STATUS_PATH,
    "/.well-known/apple-app-site-association",
    "/.well-known/assetlinks.json",
    "/reset-password",
})


class UpgradeRequired(Exception):
    """The calling app's version is no longer served. Answered as 426 with
    the app's status (app/main.py)."""

    def __init__(self, app_status: AppStatus) -> None:
        self.app_status = app_status


def require_supported_app(request: Request, app_status: CallingAppStatus) -> None:
    """Turns away apps older than their platform's cutoff, or on a blocked
    version. On every route (see app/main.py) but UNCHECKED_PATHS."""
    if (
        app_status is not None
        and app_status.status == "update_required"
        and request.url.path not in UNCHECKED_PATHS
    ):
        raise UpgradeRequired(app_status)


def get_admin_principal(
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> ServiceToken:
    """Gate for the /admin APIs. Admin access is machine-to-machine only: the
    caller must present a valid admin service token (see ServiceToken,
    scripts/issue_service_token.py). There are no human admins. 401 when the
    token is missing/unknown/expired, 403 when it's a valid token but not an
    admin service token (e.g. an ordinary user's bearer token)."""
    if credentials is None:
        raise _unauthorized("Not authenticated")
    token_hash = hash_token(credentials.credentials)
    now = datetime.now(UTC)

    service = session.scalar(
        select(ServiceToken).where(
            ServiceToken.token_hash == token_hash,
            (ServiceToken.expires_at.is_(None)) | (ServiceToken.expires_at > now),
        )
    )
    if service is not None:
        if not service.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
        return service

    # A valid user token is authenticated but never an admin, so it's a 403;
    # anything else is an unknown/expired token.
    user_token = session.scalar(
        select(AccessToken).where(
            AccessToken.token_hash == token_hash, AccessToken.expires_at > now
        )
    )
    if user_token is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
    raise _unauthorized("Invalid or expired token")


def _trip_role(session: Session, trip: Trip, user: User) -> TripRole | None:
    return session.scalar(
        select(TripMember.role).where(
            TripMember.trip_id == trip.id, TripMember.user_id == user.id
        )
    )


def member_for(session: Session, trip: Trip, user_id: uuid.UUID) -> TripMember | None:
    """The member row linked to this account on this trip, if any."""
    return session.scalar(
        select(TripMember).where(TripMember.trip_id == trip.id, TripMember.user_id == user_id)
    )


def is_organizer(session: Session, trip: Trip, user: User) -> bool:
    """Roles live on trip_members for everyone, the owner included."""
    return _trip_role(session, trip, user) is TripRole.ORGANIZER


def _load_trip(session: Session, trip_id: uuid.UUID, user: User) -> tuple[Trip, bool, bool]:
    """Returns (trip, is_owner, is_organizer). 404s if the user can't see the
    trip, so trip ids don't leak to people who aren't on them."""
    trip = session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    role = _trip_role(session, trip, user)
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    return trip, trip.owner_id == user.id, role is TripRole.ORGANIZER


def get_viewable_trip(trip_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> Trip:
    """Any trip the caller has a membership row on."""
    trip, _, _ = _load_trip(session, trip_id, user)
    return trip


def get_organizer_trip(trip_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> Trip:
    trip, _, organizer = _load_trip(session, trip_id, user)
    if not organizer:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only organizers can do this")
    return trip


def get_owned_trip(trip_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> Trip:
    trip, is_owner, _ = _load_trip(session, trip_id, user)
    if not is_owner:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the trip owner can do this")
    return trip


ViewableTrip = Annotated[Trip, Depends(get_viewable_trip)]
OrganizerTrip = Annotated[Trip, Depends(get_organizer_trip)]
OwnedTrip = Annotated[Trip, Depends(get_owned_trip)]
