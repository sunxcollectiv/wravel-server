"""How much each place is used: the trips it is on and the people on them.

A place's Google photo is loaded by every member of a trip each time they open
it, so these counts say where a photo of our own would save the most. Nothing
is recorded for this; it is counted from the trips as they stand."""

from datetime import date

from sqlalchemy import Subquery, func, select, union

from app.models import Trip, TripDay, TripItem, TripItemTransitSegment, TripMember


def place_usage(today: date) -> Subquery:
    """One row per place that is on a trip: `place_id`, `trip_count`,
    `member_count` (people across those trips; someone on two of them counts
    twice, as they load the photo for both), and the same two for trips that
    haven't ended yet (`active_trip_count`, `active_member_count`).

    A place is on a trip when one of the trip's items, a leg of one, or one of
    its days points at it."""
    on_trip = union(
        select(TripItem.trip_id, TripItem.place_id.label("place_id")),
        select(TripItem.trip_id, TripItem.end_place_id),
        select(TripItem.trip_id, TripItemTransitSegment.place_id).join(
            TripItem, TripItem.id == TripItemTransitSegment.trip_item_id
        ),
        select(TripItem.trip_id, TripItemTransitSegment.end_place_id).join(
            TripItem, TripItem.id == TripItemTransitSegment.trip_item_id
        ),
        select(TripDay.trip_id, TripDay.place_id),
    ).subquery("on_trip")
    members = (
        select(TripMember.trip_id, func.count().label("members"))
        .group_by(TripMember.trip_id)
        .subquery("trip_headcount")
    )
    headcount = func.coalesce(members.c.members, 0)
    active = Trip.end_date >= today
    return (
        select(
            on_trip.c.place_id,
            func.count().label("trip_count"),
            func.coalesce(func.sum(headcount), 0).label("member_count"),
            func.count().filter(active).label("active_trip_count"),
            func.coalesce(func.sum(headcount).filter(active), 0).label("active_member_count"),
        )
        .join(Trip, Trip.id == on_trip.c.trip_id)
        .outerjoin(members, members.c.trip_id == Trip.id)
        .where(on_trip.c.place_id.is_not(None))
        .group_by(on_trip.c.place_id)
        .subquery("place_usage")
    )
