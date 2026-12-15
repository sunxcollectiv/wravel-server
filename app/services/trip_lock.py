"""When a trip locks, and when it is over.

A trip locks 24 hours into its first day and is over when its last day ends,
each read on the wall clock of where the trip is on that day, not where
whoever asks happens to be: every member sees the same moments, and nothing
the device reports can move them.

The zone a day is read in comes from the trip itself, first found of:

1. the day's first zone (TripDay.timezones, seeded when the trip is made),
2. the zone of the day's place,
3. the first zoned item on the trip (the last one, for its end),
4. UTC-12, the last zone on Earth to reach any date, so a trip we know
   nothing about never locks or ends early anywhere. Against the real zone it
   is at most 26 hours late (UTC+14) and never early.

Items without a zone ("dinner at 7") say nothing about where the trip is and
are skipped. An empty trip falls through to 2 or 4, like any other.

What a lock forbids is decided by its callers; this only says when.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from app.models import Trip, TripDay, TripItem
from app.services.timekeeping import to_utc

LOCK_AFTER_START = timedelta(hours=24)

# The last zone to reach any date. IANA's sign is inverted: Etc/GMT+12 is UTC-12.
LATEST_ZONE = "Etc/GMT+12"


class TripStage(StrEnum):
    OPEN = "open"  # before the lock: anything goes
    LOCKED = "locked"  # 24h into day 1 until the last day ends
    ENDED = "ended"  # the last day is over everywhere it was spent


@dataclass(frozen=True)
class TripLock:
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
    """The trip's lock as it stands. Reads its days and, only when neither end
    day says where it is, its items."""
    start_zone = _start_zone(trip)
    end_zone = _end_zone(trip)
    day_one_starts = to_utc(datetime.combine(trip.start_date, time.min), start_zone)
    last_day_ends = to_utc(
        datetime.combine(trip.end_date + timedelta(days=1), time.min), end_zone
    )
    # A short trip read in two zones could otherwise lock after it ends.
    locks_at = min(day_one_starts + LOCK_AFTER_START, last_day_ends)
    return TripLock(
        locks_at=locks_at,
        ends_at=last_day_ends,
        start_timezone=start_zone,
        end_timezone=end_zone,
    )


def _start_zone(trip: Trip) -> str:
    return (
        _day_zone(_day(trip, trip.start_date))
        or _item_zone(trip, first=True)
        or LATEST_ZONE
    )


def _end_zone(trip: Trip) -> str:
    return (
        _day_zone(_day(trip, trip.end_date))
        or _item_zone(trip, first=False)
        or LATEST_ZONE
    )


def _day(trip: Trip, on: date) -> TripDay | None:
    return next((day for day in trip.days if day.date == on), None)


def _day_zone(day: TripDay | None) -> str | None:
    if day is None:
        return None
    if day.timezones:
        return day.timezones[0]
    if day.place is not None and day.place.timezone:
        return day.place.timezone
    return None


def _item_zone(trip: Trip, *, first: bool) -> str | None:
    """The zone the trip's first zoned item starts in, or its last one ends in."""
    zoned = [item for item in trip.items if item.starts_at_utc is not None]
    if not zoned:
        return None
    if first:
        return min(zoned, key=_starts).start_timezone
    last = max(zoned, key=_ends)
    return last.end_timezone or last.start_timezone


def _starts(item: TripItem) -> datetime:
    assert item.starts_at_utc is not None
    return item.starts_at_utc


def _ends(item: TripItem) -> datetime:
    return item.ends_at_utc or _starts(item)
