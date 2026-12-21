"""Which trips an item may be on, by its dates, and which trip a booking
belongs to: shared by the item API (every item must fit its trip), receipt
import (across all of a person's trips) and adding a transit item by hand
(across the trips in the group it was added to).

An item fits a trip when it runs within the trip's dates, by local wall time:
from midnight starting the first day to midnight ending the last, both ends
included (so something can be "ended" at 12am). A trip that took a lunch
before it started could be dated anywhere and never lock, so nothing is
allowed outside the dates but transit and, at the start only, a stay.

Transit has a grace window at each end and is judged by the end that matters
there:

- at the start, by its arrival: on or after the first day, or the evening
  before from 21:00 (a late arrival). When it left doesn't matter;
- at the end, by its departure: on or before the last day, or in the small
  hours of the day after until 03:00 (a red-eye home). When it lands doesn't
  matter.

A car rental is transit but has no arrival to speak of: both its pickup and
its drop-off must fall in the dates, with the same two grace windows (picked
up off a late flight, dropped off for a red-eye).

A stay may check in the evening before from 21:00 too (the bed after that late
arrival). It gets no grace at the end: a checkout the morning after the last
day is outside the dates.

Among several trips a booking fits, those it fits without grace win (the
extension a flight actually flies into beats the trip it leaves at 01:00),
then the oldest (the first created).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.models import TransitMode, Trip, TripItem, TripItemKind

# A transit landing, or a stay checking in, at or after this on the day before a
# trip starts fits it.
ARRIVAL_GRACE_FROM = time(21, 0)
# A transit leaving at or before this on the day after a trip ends fits it.
DEPARTURE_GRACE_UNTIL = time(3, 0)


@dataclass(frozen=True)
class Stretch:
    """One item as the matcher sees it: when it starts and ends (local wall
    times; a one-ended item ends when it starts), and whether it is transit
    (and of that a car rental) or lodging, which get grace windows. For
    transit, `starts_at` is the departure (or pickup) and `ends_at` the arrival
    (or drop-off); for lodging, the check-in and check-out."""

    starts_at: datetime
    ends_at: datetime | None = None
    transit: bool = False
    rental: bool = False
    lodging: bool = False

    @property
    def last(self) -> datetime:
        return self.ends_at or self.starts_at

    @property
    def _opening(self) -> datetime:
        """The moment held to the trip's start."""
        return self.last if self.transit and not self.rental else self.starts_at

    @property
    def _closing(self) -> datetime:
        """The moment held to the trip's end."""
        return self.starts_at if self.transit and not self.rental else self.last


def item_stretch(item: TripItem) -> Stretch:
    return stretch_of(item.kind, item.transit_mode, item.starts_at, item.ends_at)


def stretch_of(
    kind: TripItemKind | str,
    transit_mode: TransitMode | str | None,
    starts_at: datetime,
    ends_at: datetime | None,
) -> Stretch:
    transit = kind == TripItemKind.TRANSIT
    return Stretch(
        starts_at=starts_at,
        ends_at=ends_at,
        transit=transit,
        rental=transit and transit_mode == TransitMode.CAR_RENTAL,
        lodging=kind == TripItemKind.LODGING,
    )


def fits_dates(start: date, end: date, stretch: Stretch, *, grace: bool = True) -> bool:
    """Whether the item may be on a trip running `start` to `end` (see the
    module doc). Without `grace`, only within the dates themselves."""
    opens = datetime.combine(start, time.min)
    closes = datetime.combine(end + timedelta(days=1), time.min)
    if grace and (stretch.transit or stretch.lodging):
        opens = datetime.combine(start - timedelta(days=1), ARRIVAL_GRACE_FROM)
    if grace and stretch.transit:
        closes = datetime.combine(end + timedelta(days=1), DEPARTURE_GRACE_UNTIL)
    return stretch._opening >= opens and stretch._closing <= closes


def fits(trip: Trip, stretch: Stretch, *, grace: bool = True) -> bool:
    return fits_dates(trip.start_date, trip.end_date, stretch, grace=grace)


def _oldest_first(trips: Iterable[Trip]) -> list[Trip]:
    return sorted(trips, key=lambda trip: (trip.created_at, str(trip.id)))


def matching_trips(trips: Iterable[Trip], stretches: Sequence[Stretch]) -> list[Trip]:
    """The trips of `trips` every item of the booking fits, best first: those
    it fits without grace, then the rest, oldest first within each (see the
    module doc). Empty when none fits or the booking has no times at all."""
    if not stretches:
        return []
    fitting = [t for t in trips if all(fits(t, s) for s in stretches)]
    return _oldest_first(
        t for t in fitting if all(fits(t, s, grace=False) for s in stretches)
    ) or _oldest_first(fitting)


def match_trip(trips: Iterable[Trip], stretches: Sequence[Stretch]) -> Trip | None:
    """The trip of `trips` the booking belongs to (see the module doc), or None
    when none fits or the booking has no times at all."""
    return next(iter(matching_trips(trips, stretches)), None)


def search_window(stretches: Sequence[Stretch]) -> tuple[date, date]:
    """The trip dates worth loading for these stretches: a trip ending before
    the first or starting after the last can't match, even by grace."""
    days = [moment.date() for s in stretches for moment in (s.starts_at, s.last)]
    return min(days) - timedelta(days=1), max(days) + timedelta(days=1)
