import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import Text, case, cast, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload, undefer

from app import api_versions
from app.api.deps import CurrentUser, Now, SessionDep
from app.models import Area, Place, PlacePhoto, PlacePhotoSource, User
from app.schemas import (
    AdminPlaceRead,
    PlaceCoverPhotoSet,
    PlaceCreate,
    PlacePhotoRead,
    PlacePhotoUpdate,
    PlaceRead,
    PlacesRefreshRequest,
    PlacesRefreshResponse,
    PlaceUpdate,
    PlaceUsage,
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
from app.services.place_usage import place_usage
from app.services.place_photos import (
    MAX_UPLOAD_BYTES,
    STORED_CONTENT_TYPE,
    PhotoNotAnImage,
    PhotoRejected,
    PhotoTooLarge,
    check_source,
    process_upload,
)
from app.services.stay_linking import link_stay, linkable_stays

log = logging.getLogger(__name__)

router = APIRouter(prefix="/places", tags=["places"])
# Management of the shared place catalogue (browse all, edit a shared record,
# force a Google refresh). Mounted under /admin (app/api/admin.py), which applies
# the admin gate, so these resolve at /admin/places. Client-facing create / read
# / itinerary-driven batch refresh stay on `router` at /places.
admin_router = APIRouter(prefix="/places", tags=["admin/places"])
# Our own photos of places, served to anyone: the apps load a cover's URL
# without a token, as they do Google's. Managing them is on `admin_router`.
photo_router = APIRouter(prefix="/place-photos", tags=["places"])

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


@admin_router.get("", response_model=list[AdminPlaceRead], summary="[admin] List places")
def list_places(
    session: SessionDep,
    now: Now,
    response: Response,
    q: str | None = None,
    category: Annotated[str | None, Query(max_length=60)] = None,
    area_id: uuid.UUID | None = None,
    has_area: bool | None = None,
    cover: Literal["wravel", "google", "none"] | None = None,
    google_linked: bool | None = None,
    sort: Literal["name", "usage"] = "name",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Place]:
    """List saved places, each with its `usage`: the trips it is on and the
    people on them. Paged with `limit`/`offset`; the `X-Total-Count` header is
    how many places match in all, whatever the page.

    Filters, all optional, all of which a place must pass:
    - `q`: its name contains this, in any language we have it in
      (case-insensitive).
    - `category`: its category is exactly this (see GET /admin/places/categories).
    - `area_id`: it sits in this area. An unknown area matches nothing.
    - `has_area`: whether it is linked to an area at all.
    - `google_linked`: whether it has a Google place id.
    - `cover`: whose photo it shows, as `cover_photo.source` says: `wravel` (a
      cover of ours is picked), `google` (none of ours, and Google gave it a
      photo: the billed one, so these are the places a photo of our own saves
      on) or `none`. This goes by the data we hold, not by whether a Google
      key is configured on this server.

    `sort` is `name` (alphabetical, the default) or `usage`: most people on
    trips that haven't ended first, then most people on any trip."""
    conditions = []
    if q:
        conditions.append(
            or_(
                Place.name.icontains(q, autoescape=True),
                cast(Place.names, Text).icontains(q, autoescape=True),
            )
        )
    if category is not None:
        conditions.append(Place.category == category)
    if area_id is not None:
        conditions.append(Place.area_id == area_id)
    if has_area is not None:
        conditions.append(Place.area_id.is_not(None) if has_area else Place.area_id.is_(None))
    if google_linked is not None:
        linked = Place.google_place_id.is_not(None)
        conditions.append(linked if google_linked else ~linked)
    if cover is not None:
        ours = exists().where(PlacePhoto.place_id == Place.id, PlacePhoto.is_cover)
        googles = func.coalesce(
            func.jsonb_path_exists(Place.google_data, cast("$.photos[0].name", JSONPATH)), False
        )
        conditions.append(
            {"wravel": ours, "google": ~ours & googles, "none": ~ours & ~googles}[cover]
        )

    total = session.scalar(select(func.count()).select_from(Place).where(*conditions))
    response.headers["X-Total-Count"] = str(total)

    usage = place_usage(now.date())
    counts = [func.coalesce(usage.c[name], 0).label(name) for name in PlaceUsage.model_fields]
    query = (
        select(Place, *counts)
        .outerjoin(usage, usage.c.place_id == Place.id)
        .where(*conditions)
        .options(selectinload(Place.area))
        .limit(limit)
        .offset(offset)
    )
    if sort == "usage":
        query = query.order_by(
            counts[3].desc(), counts[1].desc(), counts[0].desc(), Place.name, Place.id
        )
    else:
        query = query.order_by(Place.name, Place.id)
    places = []
    for place, *values in session.execute(query):
        place.usage = PlaceUsage(**dict(zip(PlaceUsage.model_fields, values, strict=True)))
        places.append(place)
    return places


@admin_router.get(
    "/categories", response_model=list[str], summary="[admin] Categories places have"
)
def list_place_categories(session: SessionDep) -> list[str]:
    """Every category a saved place has, sorted, for filtering the list by."""
    return list(
        session.scalars(
            select(Place.category).where(Place.category.is_not(None)).distinct().order_by(Place.category)
        )
    )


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


# --- our own photos of a place (see app/services/place_photos.py) ---


def _get_photo(session: SessionDep, place_id: uuid.UUID, photo_id: uuid.UUID) -> PlacePhoto:
    photo = session.get(PlacePhoto, photo_id)
    if photo is None or photo.place_id != place_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Photo not found")
    return photo


def _place_photos(session: SessionDep, place_id: uuid.UUID) -> list[PlacePhoto]:
    """The place's photos, the cover first, then the newest."""
    return list(
        session.scalars(
            select(PlacePhoto)
            .where(PlacePhoto.place_id == place_id)
            .order_by(PlacePhoto.is_cover.desc(), PlacePhoto.created_at.desc(), PlacePhoto.id)
        )
    )


def _blank_is_none(value: str | None) -> str | None:
    """A form sends a field left empty as "", which means no value."""
    return (value.strip() or None) if value is not None else None


def _check_photo_source(
    session: SessionDep,
    source_type: PlacePhotoSource,
    source_url: str | None,
    uploaded_by_id: uuid.UUID | None,
) -> None:
    try:
        check_source(source_type, source_url, uploaded_by_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    if uploaded_by_id is not None and session.get(User, uploaded_by_id) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "uploaded_by_id does not match a user"
        )


@admin_router.get(
    "/{place_id}/photos",
    response_model=list[PlacePhotoRead],
    summary="[admin] List place photos",
)
def list_place_photos(place_id: uuid.UUID, session: SessionDep) -> list[PlacePhoto]:
    """Our own photos of a place, the cover first, then the newest. Each has
    the `url` its image loads from."""
    _get_place(session, place_id)
    return _place_photos(session, place_id)


@admin_router.post(
    "/{place_id}/photos",
    response_model=PlacePhotoRead,
    status_code=status.HTTP_201_CREATED,
    summary="[admin] Add place photo",
)
def add_place_photo(
    place_id: uuid.UUID,
    session: SessionDep,
    source_type: Annotated[PlacePhotoSource, Form()],
    file: UploadFile = File(...),
    source_url: Annotated[str | None, Form(max_length=2048)] = None,
    uploaded_by_id: Annotated[uuid.UUID | None, Form()] = None,
    attribution: Annotated[str | None, Form(max_length=500)] = None,
    note: Annotated[str | None, Form()] = None,
) -> PlacePhoto:
    """Add one of our own photos to a place: a JPEG, PNG or WebP up to 10 MB.
    It is stored as a JPEG no larger than 1600 px a side, with its metadata
    (a phone photo's location included) removed.

    `source_type` says where it is from: "external" (somewhere else, and then
    `source_url` is required: the page it was taken from), "internal" (our own,
    taken by staff) or "user_upload" (optionally with `uploaded_by_id`).
    `attribution` is the credit to show with it; `note` is for staff.

    Adding a photo doesn't make it the cover: pick that with
    `PUT /admin/places/{place_id}/cover-photo`. 409 if the place already has
    this exact file."""
    _get_place(session, place_id)
    source_url, attribution, note = map(_blank_is_none, (source_url, attribution, note))
    _check_photo_source(session, source_type, source_url, uploaded_by_id)
    try:
        # One byte past the cap is enough to know it is over it.
        processed = process_upload(file.file.read(MAX_UPLOAD_BYTES + 1))
    except PhotoTooLarge as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from None
    except PhotoNotAnImage as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from None
    except PhotoRejected as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    already = session.scalar(
        select(PlacePhoto.id).where(
            PlacePhoto.place_id == place_id, PlacePhoto.sha256 == processed.sha256
        )
    )
    if already is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This place already has this photo")

    photo = PlacePhoto(
        place_id=place_id,
        data=processed.data,
        content_type=STORED_CONTENT_TYPE,
        byte_size=processed.byte_size,
        width=processed.width,
        height=processed.height,
        sha256=processed.sha256,
        source_type=source_type,
        source_url=source_url,
        uploaded_by_id=uploaded_by_id,
        attribution=attribution,
        note=note,
    )
    session.add(photo)
    try:
        session.commit()
    except IntegrityError:
        # The same file, added by someone else at the same moment.
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This place already has this photo"
        ) from None
    return photo


@admin_router.patch(
    "/{place_id}/photos/{photo_id}",
    response_model=PlacePhotoRead,
    summary="[admin] Update place photo",
)
def update_place_photo(
    place_id: uuid.UUID, photo_id: uuid.UUID, payload: PlacePhotoUpdate, session: SessionDep
) -> PlacePhoto:
    """Correct where a photo is said to come from (only the fields sent are
    changed; the image itself can't be). The same rules as when adding one.
    Changing `source_type` drops what only the old type has, unless it is sent
    too: the link of an external photo, the user of a user's upload."""
    photo = _get_photo(session, place_id, photo_id)
    changes = payload.model_dump(exclude_unset=True)
    if "source_type" in changes and changes["source_type"] is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "source_type cannot be null")
    for field in ("source_url", "attribution", "note"):
        if field in changes:
            changes[field] = _blank_is_none(changes[field])
    source_type = changes.get("source_type", photo.source_type)
    if source_type is not PlacePhotoSource.EXTERNAL:
        changes.setdefault("source_url", None)
    if source_type is not PlacePhotoSource.USER_UPLOAD:
        changes.setdefault("uploaded_by_id", None)
    _check_photo_source(
        session,
        source_type,
        changes.get("source_url", photo.source_url),
        changes.get("uploaded_by_id", photo.uploaded_by_id),
    )
    for field, value in changes.items():
        setattr(photo, field, value)
    session.commit()
    # The cover's credit goes out with the place.
    session.expire(_get_place(session, place_id), ["own_cover"])
    return photo


@admin_router.put(
    "/{place_id}/cover-photo",
    response_model=list[PlacePhotoRead],
    summary="[admin] Pick place cover photo",
)
def set_place_cover_photo(
    place_id: uuid.UUID, payload: PlaceCoverPhotoSet, session: SessionDep
) -> list[PlacePhoto]:
    """Pick which of the place's own photos the apps show for it, in place of
    Google's. `photo_id: null` picks none, and the place shows Google's photo
    again. Returns the place's photos as `GET .../photos` does."""
    place = _get_place(session, place_id)
    chosen = _get_photo(session, place_id, payload.photo_id) if payload.photo_id else None
    for photo in _place_photos(session, place_id):
        if photo.is_cover and photo is not chosen:
            photo.is_cover = False
    # The old cover has to be cleared first: a place has one at most.
    session.flush()
    if chosen is not None:
        chosen.is_cover = True
    session.commit()
    session.expire(place, ["own_cover"])
    return _place_photos(session, place_id)


@admin_router.delete(
    "/{place_id}/photos/{photo_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="[admin] Delete place photo",
)
def delete_place_photo(place_id: uuid.UUID, photo_id: uuid.UUID, session: SessionDep) -> None:
    """Remove a photo for good, image included; its URL stops working. If it
    was the cover, the place shows Google's photo again."""
    place = _get_place(session, place_id)
    session.delete(_get_photo(session, place_id, photo_id))
    session.commit()
    session.expire(place, ["own_cover"])


@photo_router.get(
    "/{photo_id}/content",
    response_class=Response,
    responses={200: {"content": {STORED_CONTENT_TYPE: {}}}},
)
def read_place_photo_content(photo_id: uuid.UUID, session: SessionDep) -> Response:
    """The image of one of our own place photos (a JPEG). Needs no token. An
    id always serves the same image, so it may be cached for good."""
    photo = session.scalar(
        select(PlacePhoto).options(undefer(PlacePhoto.data)).where(PlacePhoto.id == photo_id)
    )
    if photo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Photo not found")
    return Response(
        content=photo.data,
        media_type=photo.content_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )
