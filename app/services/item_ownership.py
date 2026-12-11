"""What becomes of items when their people go: someone is removed from a
trip, leaves it, or deletes their account.

Organizers have no say over a closed or private item, so an item must never
be left with no owner who can act on it. When an item loses its last owner
with an account:

- it passes to its longest-standing participant who has one;
- with none, but still someone on it (people without accounts) or open for
  the whole trip anyway, it goes to the trip's organizers;
- with nobody left at all, it's deleted.

Someone removed from a trip is gone from its items altogether. Someone who
deletes their account stays on the roster, and on their items, as a guest:
they stop owning, and count from then on as a person without an account.

`plan` only works it out, for the warning shown before a removal;
`settle` carries it out.
"""

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from app.models import (
    Trip,
    TripItem,
    TripItemOwner,
    TripItemParticipant,
    TripItemVisibility,
    TripMember,
    TripRole,
)


@dataclass
class OwnershipPlan:
    """What a departure does to the items it touches."""

    # Nobody is left on them: they go.
    deleted: list[TripItem] = field(default_factory=list)
    # They lose their last owner and pass to these members.
    reassigned: list[tuple[TripItem, list[TripMember]]] = field(default_factory=list)


def items_of(trip: Trip, member_ids: Collection[uuid.UUID]) -> Select[tuple[TripItem]]:
    """The trip's items any of these members are on or own."""
    on = select(TripItemParticipant.item_id).where(TripItemParticipant.member_id.in_(member_ids))
    own = select(TripItemOwner.item_id).where(TripItemOwner.member_id.in_(member_ids))
    return (
        select(TripItem)
        .where(TripItem.trip_id == trip.id)
        .where(or_(TripItem.id.in_(on), TripItem.id.in_(own)))
        .order_by(TripItem.starts_at, TripItem.id)
    )


def plan(
    trip: Trip,
    items: Iterable[TripItem],
    *,
    gone: Collection[uuid.UUID] = (),
    unlinked: Collection[uuid.UUID] = (),
) -> OwnershipPlan:
    """What happens to `items` once the members in `gone` are off the trip and
    those in `unlinked` have no account. Changes nothing."""
    gone, unlinked = frozenset(gone), frozenset(unlinked)

    def can_act(member: TripMember) -> bool:
        return (
            member.user_id is not None and member.id not in gone and member.id not in unlinked
        )

    organizers = [m for m in trip.members if m.role is TripRole.ORGANIZER and can_act(m)]
    result = OwnershipPlan()
    for item in items:
        if any(can_act(row.member) for row in item.owners):
            continue
        staying = [row.member for row in item.participants if row.member_id not in gone]
        heirs = [member for member in staying if can_act(member)][:1]
        if not heirs and (staying or item.visibility is TripItemVisibility.OPEN):
            heirs = organizers
        if heirs:
            result.reassigned.append((item, heirs))
        elif not staying:
            result.deleted.append(item)
    return result


def settle(
    session: Session,
    trip: Trip,
    items: Iterable[TripItem],
    *,
    gone: Collection[uuid.UUID] = (),
    unlinked: Collection[uuid.UUID] = (),
) -> OwnershipPlan:
    """Carry out `plan`, and take the departing members off the items: those
    in `gone` as participants and owners, those in `unlinked` as owners only.
    Doesn't commit."""
    items = list(items)
    result = plan(trip, items, gone=gone, unlinked=unlinked)
    doomed = {item.id for item in result.deleted}
    no_longer_owning = frozenset(gone) | frozenset(unlinked)
    for item in items:
        if item.id in doomed:
            continue
        # Through the relationships (delete-orphan), so a loaded item stays in step.
        for row in [row for row in item.participants if row.member_id in gone]:
            item.participants.remove(row)
        for owner in [row for row in item.owners if row.member_id in no_longer_owning]:
            item.owners.remove(owner)
    for item, heirs in result.reassigned:
        owning = {row.member_id for row in item.owners}
        item.owners.extend(
            TripItemOwner(member_id=heir.id) for heir in heirs if heir.id not in owning
        )
    for item in result.deleted:
        session.delete(item)
    return result
