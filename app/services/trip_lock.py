"""When a trip locks, and when it is over.

A trip locks 24 hours into its first day and is over when its last day ends,
each read on the wall clock of where the trip is on that day, not where
whoever asks happens to be: every member sees the same moments, and nothing
the device reports can move them.

The zone a day is read in comes from the day itself, first found of:

1. its first zone (TripDay.timezones, seeded when the trip is made),
2. the zone of its place,
3. UTC-12, the last zone on Earth to reach any date, so a trip we know
   nothing about never locks or ends early anywhere. Against the real zone it
   is at most 26 hours late (UTC+14) and never early.

Items don't count, zoned or not. The lock is a deadline members plan around
("last chance to change"), so it moves only when an organizer edits the
trip's dates or its end days, never because a booking was added or removed.
An empty trip is read like any other.

The lock instant is kept on the trip as Trip.locks_at, recomputed on every
flush that touches the trip, its days, or the zone of a place one of its end
days points at (see the listener below), so it can be queried and shown.
Once it has passed it stays put: the trip is locked for good, and no later
edit (day 1's zone, its place, the place's zone) can move the lock back into
the future and reopen what it closed, such as refunds. Callers judge a lock
by the stored value (is_locked), which is the one that holds still.
What a lock forbids is decided by its callers; this only says when.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import event, inspect, or_, select
from sqlalchemy.orm import Session, object_session

from app.models import Place, Trip, TripDay
from app.services.timekeeping import to_utc

LOCK_AFTER_START = timedelta(hours=24)

# The last zone to reach any date. IANA's sign is inverted: Etc/GMT+12 is UTC-12.
LATEST_ZONE = "Etc/GMT+12"

# Where a session keeps the time its flushes judge "already locked" by: the
# request's clock (app.api.deps), else the real one.
NOW_KEY = "trip_lock.now"


class TripStage(StrEnum):
    OPEN = "open"  # before the lock: anything goes
    LOCKED = "locked"  # 24h into day 1 until the last day ends
    ENDED = "ended"  # the last day is over where it was spent


@dataclass(frozen=True)
class TripLock:
    starts_at: datetime  # UTC: the moment day 1 begins
    locks_at: datetime  # UTC
    ends_at: datetime  # UTC
    start_timezone: str  # the zone day 1 was read in
    end_timezone: str  # the zone the last day was read in

    def stage(self, now: datetime) -> TripStage:
        if now >= self.ends_at:
            return TripStage.ENDED
        if now >= self.locks_at:
            return TripStage.LOCKED
        return TripStage.OPEN


def trip_lock(trip: Trip) -> TripLock:
    """The trip's lock as its dates and days stand now (in memory, not as
    stored)."""
    start_zone = _day_zone(_day(trip, trip.start_date))
    end_zone = _day_zone(_day(trip, trip.end_date))
    starts_at = to_utc(datetime.combine(trip.start_date, time.min), start_zone)
    ends_at = to_utc(datetime.combine(trip.end_date + timedelta(days=1), time.min), end_zone)
    return TripLock(
        starts_at=starts_at,
        # A short trip across the date line could otherwise lock after it ends.
        locks_at=min(starts_at + LOCK_AFTER_START, ends_at),
        ends_at=ends_at,
        start_timezone=start_zone,
        end_timezone=end_zone,
    )


def is_locked(trip: Trip, now: datetime) -> bool:
    """Whether the trip has locked, by its stored lock, which stops moving
    once it has passed. A trip not yet flushed has none and isn't locked."""
    return trip.locks_at is not None and trip.locks_at <= now


def _day(trip: Trip, on: date) -> TripDay | None:
    return next((day for day in trip.days if day.date == on), None)


def _day_zone(day: TripDay | None) -> str:
    if day is not None:
        if day.timezones:
            return day.timezones[0]
        place = _place(day)
        if place is not None and place.timezone:
            return place.timezone
    return LATEST_ZONE


def _place(day: TripDay) -> Place | None:
    """The day's place by its id: an edit sets place_id, and `day.place` still
    holds the old one until the row is reloaded."""
    if day.place_id is None:
        return None
    if day.place is not None and day.place.id == day.place_id:
        return day.place
    session = object_session(day)
    return session.get(Place, day.place_id) if session is not None else None


# --- keeping Trip.locks_at in step ---


@event.listens_for(Session, "before_flush")
def _refresh_locks(session: Session, flush_context: Any, instances: Any) -> None:
    trips: set[Trip] = set()
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, Trip):
            trips.add(obj)
        elif isinstance(obj, TripDay) and obj.trip is not None:
            trips.add(obj.trip)
        elif isinstance(obj, Place) and _timezone_changed(obj):
            trips.update(_trips_ending_at(session, obj))
    now = session.info.get(NOW_KEY) or datetime.now(UTC)
    for trip in trips:
        if trip in session.deleted or is_locked(trip, now):
            continue
        locks_at = trip_lock(trip).locks_at
        if trip.locks_at != locks_at:
            trip.locks_at = locks_at


def _timezone_changed(place: Place) -> bool:
    state = inspect(place)
    return not state.pending and state.attrs.timezone.history.has_changes()


def _trips_ending_at(session: Session, place: Place) -> list[Trip]:
    """Trips whose first or last day points at the place (whether or not the
    day has a zone of its own; checking is cheaper than filtering)."""
    with session.no_autoflush:
        return list(
            session.scalars(
                select(Trip)
                .join(TripDay, TripDay.trip_id == Trip.id)
                .where(
                    TripDay.place_id == place.id,
                    or_(TripDay.date == Trip.start_date, TripDay.date == Trip.end_date),
                )
                .distinct()
            )
        )
