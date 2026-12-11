import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import Text, case, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app import api_versions
from app.api.deps import CurrentUser, SessionDep
from app.models import Area, Place
from app.schemas import (
    PlaceCreate,
    PlaceRead,
    PlacesRefreshRequest,
    PlacesRefreshResponse,
    PlaceUpdate,
)
from app.services.google_places import (
    GooglePlaceNotFound,
    GooglePlacesClient,
    GooglePlacesError,
    GooglePlacesNotConfigured,
    apply_area_from_google,
    apply_google_place,
    fetch_native_names,
    get_google_places_client,
    place_needs_refresh,
)
from app.services.place_languages import ENGLISH
from app.services.stay_linking import link_stay, linkable_stays

log = logging.getLogger(__name__)

router = APIRouter(prefix="/places", tags=["places"])
# Management of the shared place catalogue (browse all, edit a shared record,
# force a Google refresh). Mounted under /admin (app/api/admin.py), which applies
# the admin gate, so these resolve at /admin/places. Client-facing create / read
# / itinerary-driven batch refresh stay on `router` at /places.
admin_router = APIRouter(prefix="/places", tags=["admin/places"])

PlacesDep = Annotated[GooglePlacesClient, Depends(get_google_places_client)]
NOT_NULLABLE = ("name",)


def _get_place(session: SessionDep, place_id: uuid.UUID) -> Place:
    place = session.get(Place, place_id)
    if place is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Place not found")
    return place


def _check_area(session: SessionDep, area_id: uuid.UUID | None) -> None:
    if area_id is not None and session.get(Area, area_id) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "area_id does not match a area"
        )


@contextmanager
def google_errors() -> Iterator[None]:
    """Turn a Google Places failure into the HTTP error a client should see:
    503 when no key is set, 404 for an unknown place, 502 for anything else."""
    try:
        yield
    except GooglePlacesNotConfigured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Google Places is not configured"
        ) from None
    except GooglePlaceNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Google place not found") from None
    except GooglePlacesError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None


def _commit_unique_place(session: SessionDep) -> None:
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        detail = (
            "A place with this category and code already exists"
            if constraint == "uq_places_category_code"
            else "A place with this google_place_id already exists"
        )
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from None


def _try_link_stay(session: SessionDep, places: GooglePlacesClient, place: Place) -> Place | None:
    """Best-effort Google link for an imported stay (see stay_linking). Returns
    the place to show for it, which is another one after a merge, or None when
    it's gone. A failure leaves it as it was, to be tried again next time."""
    try:
        linked, result = link_stay(session, places, place)
        session.commit()
    except (GooglePlacesError, IntegrityError) as exc:
        # IntegrityError: another place took the same Google id meanwhile.
        session.rollback()
        log.warning("linking an imported stay failed: %s", exc)
        return place
    log.info("imported stay link: %s (%s)", result.linked, result.reason)
    return linked


def _try_enrich(
    session: SessionDep,
    places: GooglePlacesClient,
    place: Place,
    *,
    session_token: str | None = None,
) -> None:
    """Best-effort enrichment for a freshly created place. A bare stub is an
    acceptable outcome when Google can't answer (unknown id, not configured,
    network), so any failure is swallowed and the place is left to be refreshed
    later rather than failing the create."""
    try:
        details = places.fetch_place(place.google_place_id, session_token=session_token)
    except GooglePlacesError:
        session.rollback()  # nothing applied yet; just drop the empty transaction
        return
    apply_google_place(place, details)
    fetch_native_names(places, place, details)
    apply_area_from_google(session, place, details)
    session.commit()


@router.post("", response_model=PlaceRead, status_code=status.HTTP_201_CREATED)
def create_place(
    payload: PlaceCreate,
    response: Response,
    user: CurrentUser,
    session: SessionDep,
    places: PlacesDep,
) -> Place:
    """Register a Google place and enrich it from Google Place Details in the
    same request. Get-or-create on the unique google_place_id: 200 if we already
    have it (returned as-is, no re-fetch), 201 if new. A new place is enriched
    best-effort — if Google can't answer it is left as a bare stub for a later
    refresh, rather than failing the create.

    When the id was picked from `GET /places/proximity-search/{trip_id}`,
    send that search's `session_token` too. The Place Details call then ends
    the autocomplete session, so Google bills the search as one session."""
    existing = session.scalar(
        select(Place).where(Place.google_place_id == payload.google_place_id)
    )
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return existing

    place = Place(google_place_id=payload.google_place_id, created_by_id=user.id)
    session.add(place)
    _commit_unique_place(session)
    _try_enrich(session, places, place, session_token=payload.session_token)
    return place


@router.post("/refresh", response_model=PlacesRefreshResponse)
def refresh_places(
    payload: PlacesRefreshRequest, _: CurrentUser, session: SessionDep, places: PlacesDep
) -> PlacesRefreshResponse:
    """Batch, TTL-gated refresh for the places the itinerary flagged stale. Only
    places still due a refresh are re-fetched from Google (best-effort — a
    failure leaves the cached data), so two clients opening the same trip don't
    double-fetch. `refresh_after_days` overrides the staleness threshold (0 forces
    every id). Returns the current state of every requested-and-known place,
    keyed by id, for the client to patch its cards by.

    An imported stay with no Google id is looked up here too, once, and linked
    if its name and address certainly match one Google place. When we already
    have that Google place, the stay is merged into it: the entry under the
    requested id is then that other place, with its own `id`."""
    found = session.scalars(select(Place).where(Place.id.in_(payload.place_ids))).all()
    stays = linkable_stays(session, list(found))
    current: dict[uuid.UUID, Place] = {}
    for place_id, place in [(place.id, place) for place in found]:
        if place_id in stays:
            linked = _try_link_stay(session, places, place)
            if linked is not None:
                current[place_id] = linked
            continue
        current[place_id] = place
        if place.google_place_id is not None and place_needs_refresh(
            place, after_days=payload.refresh_after_days
        ):
            _try_enrich(session, places, place)
    return PlacesRefreshResponse(
        places={place_id: PlaceRead.model_validate(place) for place_id, place in current.items()}
    )


@admin_router.get("", response_model=list[PlaceRead], summary="[admin] List places")
def list_places(
    session: SessionDep,
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Place]:
    """List saved places alphabetically by name. Optional `q` filters by name,
    in any language we have it in (case-insensitive substring); paged with
    `limit`/`offset`."""
    query = (
        select(Place)
        .options(selectinload(Place.area))
        .order_by(Place.name, Place.id)
        .limit(limit)
        .offset(offset)
    )
    if q:
        query = query.where(
            or_(
                Place.name.icontains(q, autoescape=True),
                cast(Place.names, Text).icontains(q, autoescape=True),
            )
        )
    return list(session.scalars(query))


@router.get("/airports", response_model=list[PlaceRead])
def search_airports(
    _: CurrentUser,
    session: SessionDep,
    q: Annotated[str, Query(min_length=1, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[Place]:
    """Airports whose IATA code or name matches `q` (case-insensitive), for
    picking the ends of a manually entered flight. Best matches first: the exact
    code, then codes starting with `q`, names starting with it, names with a
    word starting with it, and finally names containing it anywhere."""
    term = q.strip()
    if not term:
        return []
    code = Place.code
    # Matched and ranked by the English name, which is what an airport's code
    # and most queries go with; the native name is matched too.
    name = case(
        (or_(Place.name_language.is_(None), Place.name_language == "en"), Place.name),
        else_=func.coalesce(Place.names["en"].astext, Place.name),
    )
    rank = case(
        (func.upper(code) == term.upper(), 0),
        (code.istartswith(term, autoescape=True), 1),
        (name.istartswith(term, autoescape=True), 2),
        (name.icontains(f" {term}", autoescape=True), 3),
        else_=4,
    )
    query = (
        select(Place)
        .options(selectinload(Place.area))
        .where(
            Place.category == "airport",
            or_(
                code.istartswith(term, autoescape=True),
                name.icontains(term, autoescape=True),
                Place.name.icontains(term, autoescape=True),
            ),
        )
        .order_by(rank, name, Place.id)
        .limit(limit)
    )
    return list(session.scalars(query))


@router.get("/{place_id}", response_model=PlaceRead)
def read_place(place_id: uuid.UUID, _: CurrentUser, session: SessionDep) -> Place:
    """One saved place by id, with its cached Google details."""
    return _get_place(session, place_id)


@admin_router.patch("/{place_id}", response_model=PlaceRead, summary="[admin] Update place")
def update_place(
    place_id: uuid.UUID, payload: PlaceUpdate, session: SessionDep
) -> Place:
    """Edit a place. Changing `google_place_id` clears the cached Google data,
    since the cache belonged to the old link."""
    place = _get_place(session, place_id)
    changes = payload.model_dump(exclude_unset=True)
    for field in NOT_NULLABLE:
        if field in changes and changes[field] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{field} cannot be null")
    if "area_id" in changes:
        _check_area(session, changes["area_id"])
    # A name or address sent back as the caller was shown it isn't a retyping:
    # an older caller, shown the English one, mustn't replace the native one
    # by saving a form it didn't touch.
    older = api_versions.current() < api_versions.NATIVE_PLACE_NAMES
    for field in ("name", "address"):
        if field not in changes:
            continue
        shown = {getattr(place, field)}
        if older:
            shown.add(getattr(place, f"{field}_in")(ENGLISH))
        if changes[field] in shown:
            del changes[field]
        else:
            # Retyped: in whatever language the caller says, or in none we know of.
            changes.setdefault(f"{field}_language", None)
    if "google_place_id" in changes and changes["google_place_id"] != place.google_place_id:
        # The cache belongs to the old place. Unlinking on purpose counts as
        # looked up, so an imported stay isn't linked straight back.
        place.google_data = None
        place.google_fetched_at = datetime.now(UTC) if changes["google_place_id"] is None else None
        # So do the names and addresses Google gave us for it. The place keeps
        # its English ones as its own, as a place we never asked Google about.
        place.name, place.address = place.name_in(ENGLISH), place.address_in(ENGLISH)
        place.name_language = place.address_language = None
        place.names = place.addresses = None
    elif place.google_place_id is None and changes.keys() & {"name", "address"}:
        place.google_fetched_at = None  # a corrected stay may match now
    for field, value in changes.items():
        setattr(place, field, value)
    _commit_unique_place(session)
    return place


@admin_router.post(
    "/{place_id}/refresh-google",
    response_model=PlaceRead,
    summary="[admin] Refresh place from Google",
)
def refresh_place_from_google(
    place_id: uuid.UUID, session: SessionDep, places: PlacesDep
) -> Place:
    """Re-fetch this place's details from Google now, ignoring the refresh TTL.
    409 if the place isn't linked to a Google place."""
    place = _get_place(session, place_id)
    if place.google_place_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Place is not linked to a Google place")
    with google_errors():
        details = places.fetch_place(place.google_place_id)
    apply_google_place(place, details)
    fetch_native_names(places, place, details)
    apply_area_from_google(session, place, details)
    session.commit()
    return place
