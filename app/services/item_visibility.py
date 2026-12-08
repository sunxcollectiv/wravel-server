"""Who sees what of a trip item.

Participants always see an item in full. Everyone else on the trip goes by its
visibility: a private item doesn't exist for them, an open one is shown in
full, and a closed one is cut down to its kind, title and times (`redacted`).
Closed transit is the exception: it shows in full to everyone, so whoever
manages a booking for the group can see and fix its legs, times and places.
Every path that returns items to a caller goes through here, the itinerary
included, so a closed item's details never leak through a side door.
"""

import uuid

from sqlalchemy import Select, or_, select

from app.models import (
    Trip,
    TripItem,
    TripItemKind,
    TripItemParticipant,
    TripItemVisibility,
    TripMember,
)
from app.schemas import TripItemRead

# What a non-participant loses on a closed item.
_REDACTED: dict[str, object] = {
    "redacted": True,
    "requirement": None,
    "notes": None,
    "confirmation_number": None,
    "booking_number": None,
    "transit_mode": None,
    "tags": [],
    "image_url": None,
    "place": None,
    "end_place": None,
    "segments": [],
    "lodging": None,
    "rooms": [],
    "created_by": None,
    "edited_by": None,
    "has_source": False,
    "participants": [],
}


def visible_items(trip: Trip, member: TripMember) -> Select[tuple[TripItem]]:
    """Items on the trip that `member` may see at all: anything not private,
    and private items they're a participant on."""
    return visible_items_for([member])


def visible_items_for(members: list[TripMember]) -> Select[tuple[TripItem]]:
    """The same across several trips at once, one member row per trip: items
    on any of their trips that aren't private, and private ones they're on."""
    member_ids = [member.id for member in members]
    theirs = select(TripItemParticipant.item_id).where(
        TripItemParticipant.member_id.in_(member_ids)
    )
    return (
        select(TripItem)
        .where(TripItem.trip_id.in_([member.trip_id for member in members]))
        .where(
            or_(TripItem.visibility != TripItemVisibility.PRIVATE, TripItem.id.in_(theirs))
        )
    )


def hides_details(item: TripItem) -> bool:
    """Whether non-participants get only the outline of `item`: closed items,
    except transit, which everyone on the trip sees in full."""
    return item.visibility is TripItemVisibility.CLOSED and item.kind is not TripItemKind.TRANSIT


def is_redacted(item: TripItem, member_id: uuid.UUID) -> bool:
    return hides_details(item) and not any(
        row.member_id == member_id for row in item.participants
    )


def present_item(item: TripItem, member_id: uuid.UUID) -> TripItemRead:
    """The item as `member_id` gets to see it."""
    read = TripItemRead.model_validate(item)
    if not is_redacted(item, member_id):
        return read
    # Its place is hidden, so it can't go by the place's name either.
    return read.model_copy(update={**_REDACTED, "display_title": item.redacted_title})
