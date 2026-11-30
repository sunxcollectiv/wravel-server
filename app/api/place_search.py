"""Place search in the context of a trip.

The app searches through here rather than calling Google itself, so the server
can bias results toward where the traveller will be (app/services/search_bias.py)
and, later, mix in places of our own.
"""

import logging
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import CurrentUser, Now, SessionDep, ViewableTrip
from app.api.places import PlacesDep, google_errors
from app.api.trip_items import viewer
from app.models import TripItem
from app.schemas import PlacePrediction
from app.services.item_visibility import visible_items
from app.services.search_bias import LatLng, resolve_search_bias

# Two path segments, so it never collides with GET /places/{place_id}.
router = APIRouter(prefix="/places", tags=["places"])
log = logging.getLogger(__name__)


def _prediction(found: dict) -> PlacePrediction:
    structured = found.get("structuredFormat") or {}
    name = (structured.get("mainText") or {}).get("text") or (found.get("text") or {}).get("text")
    distance = found.get("distanceMeters")
    return PlacePrediction(
        google_place_id=found["placeId"],
        name=name or "",
        secondary_text=(structured.get("secondaryText") or {}).get("text"),
        types=found.get("types") or [],
        distance_m=int(distance) if distance is not None else None,
    )


@router.get("/proximity-search/{trip_id}", response_model=list[PlacePrediction])
def search_places(
    trip: ViewableTrip,
    user: CurrentUser,
    session: SessionDep,
    places: PlacesDep,
    now: Now,
    q: Annotated[str, Query(min_length=1, max_length=100)],
    session_token: Annotated[
        str,
        Query(
            min_length=1,
            max_length=100,
            description="One value per search, made by the app (a UUID), sent with "
            "every keystroke and then with the pick to POST /places",
        ),
    ],
    on_date: Annotated[
        date | None,
        Query(alias="date", description="the day being planned"),
    ] = None,
    item_id: Annotated[
        uuid.UUID | None,
        Query(description="the item being edited, if any; stands in for `date`"),
    ] = None,
    types: Annotated[
        list[str] | None,
        Query(max_length=5, description="prefer these Google primary types (up to 5)"),
    ] = None,
    lat: Annotated[
        float | None,
        Query(ge=-90, le=90, description="the device's latitude, used only as a last resort"),
    ] = None,
    lng: Annotated[
        float | None,
        Query(ge=-180, le=180, description="the device's longitude, sent with `lat`"),
    ] = None,
) -> list[PlacePrediction]:
    """Place suggestions for what the user has typed, preferring places near
    where they'll be on the trip.

    Send the `date` being planned, or the `item_id` being edited, so the server
    can tell where the user is that day. Otherwise it falls back to a box over
    the trip's areas, then to the closest booked day, then to the device's
    `lat`/`lng` if sent. Send those whenever the app has them. With no hint at all, Google ranks by where the
    request comes from, which is this server, not the phone. Results are only
    ever *preferred* by location, never filtered, so a place the user names is
    found wherever it is."""
    if (lat is None) != (lng is None):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "send lat and lng together"
        )
    member = viewer(session, trip, user)
    editing = None
    if item_id is not None:
        editing = session.scalar(
            visible_items(trip, member).where(TripItem.id == item_id)
        )
        if editing is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")

    device = LatLng(lat, lng) if lat is not None and lng is not None else None
    bias = resolve_search_bias(
        session, trip, member, on_date=on_date, editing=editing, device=device, now=now
    )
    log.debug("place autocomplete bias for trip %s: %s", trip.id, bias)
    with google_errors():
        found = places.autocomplete(
            q,
            location_bias=bias.location_bias() if bias else None,
            origin=bias.origin.as_google() if bias else None,
            session_token=session_token,
            included_primary_types=types,
        )
    return [_prediction(prediction) for prediction in found if prediction.get("placeId")]
