"""Who sees what of a trip item, and what they may do to it.

An item's own people are its participants and its owners (who may not be on
it: someone who added a parent's flight owns it). They always see it in full.
Everyone else on the trip goes by its visibility: a private item doesn't exist
for them, an open one is shown in full, and a closed one is cut down to an
outline (`redacted`): what it's called, when it is, and who's on it (but not
what they answered or which room they're in). Two kinds say a little more:

- a stay: also the property, so the trip knows where its people are;
- a transit: also the areas it leaves from and arrives in, but not the
  stations, legs or references.

Every path that returns items to a caller goes through here, the itinerary
included, so a closed item's details never leak through a side door.

What a member may do (see `privileges`): anyone on the trip edits an open
item; a closed or private one is edited by its own people. Only owners delete
an item or change its visibility, except that an organizer may delete an open
one. Organizers get nothing else: a closed or private item is its people's
own arrangement.
"""

import uuid
from typing import Any

from sqlalchemy import Select, or_, select

from app.models import (
    Trip,
    TripItem,
    TripItemKind,
    TripItemOwner,
    TripItemParticipant,
    TripItemVisibility,
    TripMember,
    TripRole,
)
from app.schemas import TripItemRead

# What someone who isn't one of a closed item's people loses, whatever its kind.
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
    "owners": [],
}
# What each kind's outline keeps of the above.
_OUTLINE_KEEPS: dict[TripItemKind, tuple[str, ...]] = {
    TripItemKind.ACTIVITY: (),
    TripItemKind.LODGING: ("place",),
    TripItemKind.TRANSIT: (),
}


def visible_items(trip: Trip, member: TripMember) -> Select[tuple[TripItem]]:
    """Items on the trip that `member` may see at all: anything not private,
    and private items they're on or own."""
    return visible_items_for([member])


def visible_items_for(members: list[TripMember]) -> Select[tuple[TripItem]]:
    """The same across several trips at once, one member row per trip: items
    on any of their trips that aren't private, and private ones that are theirs."""
    member_ids = [member.id for member in members]
    on = select(TripItemParticipant.item_id).where(TripItemParticipant.member_id.in_(member_ids))
    own = select(TripItemOwner.item_id).where(TripItemOwner.member_id.in_(member_ids))
    return (
        select(TripItem)
        .where(TripItem.trip_id.in_([member.trip_id for member in members]))
        .where(
            or_(
                TripItem.visibility != TripItemVisibility.PRIVATE,
                TripItem.id.in_(on),
                TripItem.id.in_(own),
            )
        )
    )


def is_participant(item: TripItem, member_id: uuid.UUID) -> bool:
    return any(row.member_id == member_id for row in item.participants)


def is_owner(item: TripItem, member_id: uuid.UUID) -> bool:
    return any(row.member_id == member_id for row in item.owners)


def is_theirs(item: TripItem, member_id: uuid.UUID) -> bool:
    """Whether the member is one of the item's own people: on it, or an owner."""
    return is_participant(item, member_id) or is_owner(item, member_id)


def own_people(item: TripItem) -> frozenset[uuid.UUID]:
    """The member ids of the item's participants and owners."""
    return frozenset(
        [row.member_id for row in item.participants] + [row.member_id for row in item.owners]
    )


def hides_details(item: TripItem) -> bool:
    """Whether people who aren't the item's own get only its outline."""
    return item.visibility is TripItemVisibility.CLOSED


def outline_shows_place(item: TripItem) -> bool:
    """Whether the outline of `item` still names its place (a stay's property)."""
    return "place" in _OUTLINE_KEEPS[item.kind]


def is_redacted(item: TripItem, member_id: uuid.UUID) -> bool:
    return hides_details(item) and not is_theirs(item, member_id)


def can_edit(item: TripItem, member: TripMember) -> bool:
    """Anyone on the trip edits an open item; otherwise the item's own people."""
    return item.visibility is TripItemVisibility.OPEN or is_theirs(item, member.id)


def can_delete(item: TripItem, member: TripMember) -> bool:
    """Its owners, and for an open item the trip's organizers."""
    return is_owner(item, member.id) or (
        item.visibility is TripItemVisibility.OPEN and member.role is TripRole.ORGANIZER
    )


def can_change_visibility(item: TripItem, member: TripMember) -> bool:
    return is_owner(item, member.id)


def privileges(item: TripItem, member: TripMember) -> dict[str, bool]:
    """What `member` may do to `item`, as TripItemRead reports it."""
    return {
        "can_edit": can_edit(item, member),
        "can_delete": can_delete(item, member),
        "can_change_visibility": can_change_visibility(item, member),
    }


def present_item(item: TripItem, member: TripMember) -> TripItemRead:
    """The item as `member` gets to see it, with what they may do to it."""
    read = TripItemRead.model_validate(item)
    if not is_redacted(item, member.id):
        return read.model_copy(update=privileges(item, member))
    blanked: dict[str, Any] = {
        field: value
        for field, value in _REDACTED.items()
        if field not in _OUTLINE_KEEPS[item.kind]
    }
    # Who's on it, but not what they answered or which room they're in.
    blanked["participants"] = [
        row.model_copy(update={"status": None, "room_id": None}) for row in read.participants
    ]
    if not outline_shows_place(item):
        # Its place is hidden, so it can't go by the place's name either.
        blanked["display_title"] = item.redacted_title
    return read.model_copy(update=blanked)
