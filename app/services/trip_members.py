"""Taking people off a trip, shared by the roster endpoints and account
deletion."""

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Trip, TripItemParticipant, TripMember


def remove_member(session: Session, trip: Trip, member: TripMember) -> None:
    """They come off every item they were a participant on. Items they added
    stay. The FK would cascade the rows, but removing them through each item
    keeps any item already loaded in the session in step. Settling the trip's
    price is the caller's job."""
    answers = select(TripItemParticipant).where(TripItemParticipant.member_id == member.id)
    for row in session.scalars(answers.options(selectinload(TripItemParticipant.item))):
        row.item.participants.remove(row)  # delete-orphan
    trip.members.remove(member)  # delete-orphan
