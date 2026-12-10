"""Deleting an account, and what that does to everything it touches.

Deletion is immediate and final. Before it can happen, every trip the
account owns that someone else with an account is on has to be dealt with by
hand: handed off to one of them (POST /trips/{id}/owner), emptied of them, or
deleted. Nobody with an account loses a trip as a side effect of someone else
leaving Wravel. `preview` lists those trips and why each is blocking;
`delete_account` refuses while any remain.

Then, in one transaction (the caller commits):

- Trips they're on but don't own: they stay on as a guest without an
  account, the way the organizer added them (the email and any name the
  organizer gave; nothing from the account), so the group can keep planning
  around them and what they shared on the trip stays in place. Their RSVPs
  and room spots stay. The headcount doesn't change, so nothing is refunded.
  Private items only they could see (no other participant with an account)
  can't be seen by anyone now, so those go; anything else they added stays,
  its creator shown as nobody. They stop owning items: one left with no
  owner passes to a participant with an account, else to the organizers
  (see app.services.item_ownership). The organizers are told. Registering again
  with that email links them back up, as for any guest.
- Trips they own with nobody else on them, or only guests without an
  account, are deleted, as DELETE /trips/{id} would. The preview names those
  guests, so the person deleting knows who loses the plan.
- Their credit balance is forfeited. Ledger rows stay, with no user, so the
  trips' payment history holds and the welcome credits stay once per email.
- The user row goes, and with it, by cascade: every login (all devices are
  signed out), push devices, notification preferences, their inbox, and the
  booking emails and screenshots they sent in (items imported from those
  stay). Links
  to them elsewhere (who added or edited an item, who caused someone else's
  notification) go null.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Trip,
    TripItem,
    TripItemParticipant,
    TripItemVisibility,
    TripMember,
    TripRole,
    User,
)
from app.services import item_ownership
from app.services import credits
from app.services.notifications import and_list
from app.services.trip_notifications import notify_member_became_guest

logger = logging.getLogger(__name__)


@dataclass
class OwnedTrip:
    """An owned trip and what deleting the account means for it. Reads as the
    trip's id, title and dates, so it validates straight into the schemas."""

    trip: Trip

    @property
    def id(self) -> uuid.UUID:
        return self.trip.id

    @property
    def title(self) -> str:
        return self.trip.title

    @property
    def start_date(self) -> date:
        return self.trip.start_date

    @property
    def end_date(self) -> date:
        return self.trip.end_date


@dataclass
class OwnedTripBlocking(OwnedTrip):
    # The others on it with an account: why it blocks, and who it can be
    # handed to. Organizers first, then in roster order.
    registered_members: list[TripMember]
    # Why, as a code: the only reason so far. Not a field.
    reason = "registered_members"

    @property
    def message(self) -> str:
        names = [m.display_name or m.email for m in self.registered_members]
        if len(names) > 3:
            names = [*names[:2], f"{len(names) - 2} others"]
        one = len(self.registered_members) == 1
        has = "has a Wravel account and is" if one else "have Wravel accounts and are"
        return (
            f"{and_list(names)} {has} on this trip. "
            "Make one of them the owner, take them off the trip, or delete it."
        )


@dataclass
class OwnedTripDeleted(OwnedTrip):
    # Others on it without an account, who lose the plan with it.
    guests: list[TripMember]


@dataclass
class DeletionPlan:
    """What deleting an account would do; named as AccountDeletionEligibility."""

    credits_balance_cents: int
    blocking_trips: list[OwnedTripBlocking]
    trips_to_delete: list[OwnedTripDeleted]
    # Trips they're on but don't own, where they stay on as a guest.
    trips_as_guest: list[Trip]

    @property
    def can_delete(self) -> bool:
        return not self.blocking_trips


class AccountDeletionBlocked(Exception):
    def __init__(self, plan: DeletionPlan) -> None:
        super().__init__("Hand off or delete the trips you own first")
        self.plan = plan


def preview(session: Session, user: User) -> DeletionPlan:
    """What deleting `user` would do. Reads only."""
    trips = session.scalars(
        select(Trip)
        .join(TripMember, TripMember.trip_id == Trip.id)
        .where(TripMember.user_id == user.id)
        .options(selectinload(Trip.members).selectinload(TripMember.user))
        .order_by(Trip.start_date, Trip.created_at)
    ).all()
    plan = DeletionPlan(
        credits_balance_cents=credits.balance(session, user.id),
        blocking_trips=[],
        trips_to_delete=[],
        trips_as_guest=[],
    )
    for trip in trips:
        if trip.owner_id != user.id:
            plan.trips_as_guest.append(trip)
            continue
        # Roster order already; sorting is stable, so this just lifts organizers.
        others = sorted(
            (m for m in trip.members if m.user_id != user.id),
            key=lambda m: m.role is not TripRole.ORGANIZER,
        )
        registered = [m for m in others if m.user_id is not None]
        if registered:
            plan.blocking_trips.append(OwnedTripBlocking(trip, registered))
        else:
            plan.trips_to_delete.append(OwnedTripDeleted(trip, others))
    return plan


def delete_account(session: Session, user: User, *, now: datetime) -> None:
    """Delete `user` and deal with everything they're part of (see the module
    docstring). Raises AccountDeletionBlocked, having changed nothing, while
    they own a trip someone else with an account is on. Doesn't commit."""
    plan = preview(session, user)
    if not plan.can_delete:
        raise AccountDeletionBlocked(plan)

    for trip in plan.trips_as_guest:
        _become_guest(session, trip, user)

    for deleted in plan.trips_to_delete:
        credits.refund_all(session, deleted.trip, now=now)
        session.delete(deleted.trip)

    # The last balance, after any refunds above, for support to look up.
    logger.info(
        "Deleting account %s; forfeiting %d cents of credits",
        user.id,
        credits.balance(session, user.id),
    )
    session.delete(user)
    session.flush()


def _become_guest(session: Session, trip: Trip, user: User) -> None:
    """Unlink their member row, keeping what the organizer entered."""
    member = next(m for m in trip.members if m.user_id == user.id)
    member.user = None

    # Private items they were on that nobody with an account is on now: nobody
    # can see them. Autoflush writes the unlink first; the FKs take the rest.
    session.execute(
        delete(TripItem).where(
            TripItem.trip_id == trip.id,
            TripItem.visibility == TripItemVisibility.PRIVATE,
            TripItem.participants.any(TripItemParticipant.member_id == member.id),
            ~TripItem.participants.any(
                TripItemParticipant.member.has(TripMember.user_id.is_not(None))
            ),
        )
    )

    # What they owned needs an owner who can still act on it.
    kept = session.scalars(item_ownership.items_of(trip, [member.id]))
    item_ownership.settle(session, trip, kept, unlinked=[member.id])

    notify_member_became_guest(session, trip, user)
