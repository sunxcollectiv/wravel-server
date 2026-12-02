"""Deleting an account, and what that does to everything it touches.

Deletion is immediate and final. Before it can happen, every trip the
account owns that someone else with an account is on has to be dealt with by
hand: handed off to one of them (POST /trips/{id}/owner), emptied of them, or
deleted. Nobody with an account loses a trip as a side effect of someone else
leaving Wravel. `preview` lists those trips and why each is blocking;
`delete_account` refuses while any remain.

Then, in one transaction (the caller commits):

- Trips they're on but don't own: they come off the roster, their RSVPs and
  room spots with them. Private items left with no participant can't be seen
  by anyone, so those go too; anything else they added stays, its creator
  shown as nobody. The trip is settled for the smaller headcount, which
  refunds its owner while the refund window is open, and its organizers are
  told they left.
- Trips they own with nobody else on them, or only guests without an
  account, are deleted, as DELETE /trips/{id} would. The preview names those
  guests, so the person deleting knows who loses the plan.
- Booking emails they forwarded are deleted (their screenshots go with the
  account by cascade); items imported from them stay.
- Their credit balance is forfeited. Ledger rows stay, with no user, so the
  trips' payment history holds and the welcome credits stay once per email.
- The user row goes, and with it, by cascade: every login (all devices are
  signed out), push devices, notification preferences and their inbox. Links
  to them elsewhere (who added or edited an item, who caused someone else's
  notification) go null.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    EmailReceipt,
    Trip,
    TripItem,
    TripItemParticipant,
    TripItemVisibility,
    TripMember,
    TripRole,
    User,
)
from app.services import credits
from app.services.pricing import trip_days
from app.services.trip_members import remove_member
from app.services.trip_notifications import notify_member_left

logger = logging.getLogger(__name__)


# Why a trip blocks deletion. One reason today; a code so clients can branch.
REGISTERED_MEMBERS = "registered_members"


@dataclass
class BlockingTrip:
    trip: Trip
    # The others on it with an account: why it blocks, and who it can be
    # handed to. Organizers first, then by how long they've been on it.
    registered_members: list[TripMember]
    reason: str = REGISTERED_MEMBERS

    @property
    def message(self) -> str:
        names = [m.display_name or m.email for m in self.registered_members]
        if len(names) > 3:
            names = [*names[:2], f"{len(names) - 2} others"]
        who = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
        one = len(self.registered_members) == 1
        has = "has a Wravel account and is" if one else "have Wravel accounts and are"
        return (
            f"{who} {has} on this trip. "
            "Make one of them the owner, take them off the trip, or delete it."
        )


@dataclass
class DeletedTrip:
    trip: Trip
    # Others on it without an account, who lose the plan with it.
    guests: list[TripMember]


@dataclass
class DeletionPlan:
    balance_cents: int
    blocking: list[BlockingTrip]
    to_delete: list[DeletedTrip]
    to_leave: list[Trip]

    @property
    def can_delete(self) -> bool:
        return not self.blocking


class AccountDeletionBlocked(Exception):
    def __init__(self, plan: DeletionPlan) -> None:
        super().__init__("Hand off or delete the trips you own first")
        self.plan = plan


def _seniority(member: TripMember) -> tuple:
    return (member.role is not TripRole.ORGANIZER, member.created_at, member.id)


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
        balance_cents=credits.balance(session, user.id), blocking=[], to_delete=[], to_leave=[]
    )
    for trip in trips:
        if trip.owner_id != user.id:
            plan.to_leave.append(trip)
            continue
        others = sorted((m for m in trip.members if m.user_id != user.id), key=_seniority)
        registered = [m for m in others if m.user_id is not None]
        if registered:
            plan.blocking.append(BlockingTrip(trip, registered))
        else:
            plan.to_delete.append(DeletedTrip(trip, others))
    return plan


def delete_account(session: Session, user: User, *, now: datetime) -> None:
    """Delete `user` and deal with everything they're part of (see the module
    docstring). Raises AccountDeletionBlocked, having changed nothing, while
    they own a trip someone else with an account is on. Doesn't commit."""
    plan = preview(session, user)
    if not plan.can_delete:
        raise AccountDeletionBlocked(plan)

    for trip in plan.to_leave:
        _leave(session, trip, user, now)

    for trip in (d.trip for d in plan.to_delete):
        credits.refund_all(session, trip, now=now)
        session.delete(trip)

    session.execute(delete(EmailReceipt).where(EmailReceipt.user_id == user.id))

    # The last balance, after any refunds above, for support to look up.
    logger.info(
        "Deleting account %s; forfeiting %d cents of credits",
        user.id,
        credits.balance(session, user.id),
    )
    session.delete(user)
    session.flush()


def _leave(session: Session, trip: Trip, user: User, now: datetime) -> None:
    member = next(m for m in trip.members if m.user_id == user.id)
    # Their private items, before their participation goes with them.
    private = select(TripItemParticipant.item_id).join(TripItem).where(
        TripItemParticipant.member_id == member.id,
        TripItem.visibility == TripItemVisibility.PRIVATE,
    )
    private_ids = list(session.scalars(private))

    remove_member(session, trip, member)
    session.flush()

    if private_ids:
        orphans = session.scalars(
            select(TripItem).where(
                TripItem.id.in_(private_ids),
                ~TripItem.participants.any(),
            )
        )
        for item in orphans:
            session.delete(item)

    # A smaller roster only ever costs less, so this refunds the owner (while
    # the window is open) or does nothing. If the trip were somehow underpaid
    # it would charge, and the person leaving shouldn't pay that: leave it
    # for the next edit to settle.
    outcome = credits.settlement_for(
        session,
        trip,
        days=trip_days(trip.start_date, trip.end_date),
        members=len(trip.members),
        now=now,
    )
    if outcome.price_cents == 0:
        credits.settle(session, trip, user, now=now)

    notify_member_left(session, trip, user)
