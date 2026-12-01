"""Where place search should look, from what the trip already knows.

Google's `locationBias` (a circle up to 50 km, or a rectangle) makes results
near it rank higher. It is a preference, not a filter: a place the user names
outright is still found wherever it is. Search here only ever biases and never
restricts, so a trip that is about to cross into a second country can still
find places there before anything is booked in it.

A search with no bias at all is not neutral. Google then ranks by where the
request comes from, and that is this server, not the traveller's phone. So any
hint about the trip, however wide, beats sending none.

The resolver works from the most certain evidence down, and gets wider as the
evidence gets weaker:

1. **The day itself.** These are the places of the items on the date being
   planned. Strongest is the stay for that night, then transit (where the last
   leg arrives), then activities and a lodging's check-out (the latest), then
   the day's own place. The bias is a circle around it, 20 km in radius, grown
   to take in the day's other stops within 50 km.
2. **The days either side.** Nothing on the day, but the day before or after
   has something: a 50 km circle there (the day before first, since that's
   where the user starts from). An earlier day lends where it ended (its last
   leg's arrival), a later day where it starts (its first leg's departure).
3. **The trip's areas.** The viewports of the trip's areas, joined into one
   rectangle, however wide. Areas not geocoded yet, or whose coordinates are
   past Google's 30-day limit, are left out.
4. **The nearest booked day.** No usable area: a 50 km circle on the closest
   day of the trip that has a place, however far away.
5. **The device.** Nothing booked at all: a 50 km circle around where the app
   says the phone is, if it says.

Rule 3 is what keeps a trip of Japan then Korea, with only the Japan half
booked, from pinning a search for day 8 to Tokyo. The bias is a box over both
countries, so Seoul ranks as well as Tokyo, and both rank above the server's
own city.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Area,
    Place,
    Trip,
    TripDay,
    TripItem,
    TripItemKind,
    TripItemTransitSegment,
    TripMember,
)
from app.services.airport_linking import distance_km
from app.services.google_places import area_geo_is_current
from app.services.item_visibility import is_redacted, visible_items

DAY_RADIUS_KM = 20.0
# Google's ceiling for a circle bias, and how far a day's stops may be from its
# main one and still widen the circle rather than being ignored.
MAX_RADIUS_KM = 50.0
# Google refuses a rectangle spanning more than this many degrees of longitude.
MAX_RECTANGLE_SPAN_DEGREES = 180.0

# What kind of evidence an anchor is, strongest first.
_STAY, _TRANSIT, _VISIT, _DAY_PLACE = 0, 1, 2, 3


@dataclass(frozen=True)
class LatLng:
    latitude: float
    longitude: float

    def as_google(self) -> dict[str, float]:
        return {"latitude": self.latitude, "longitude": self.longitude}


@dataclass(frozen=True)
class SearchBias:
    """Either a circle (center + radius) or a rectangle (low + high corners).
    `origin` is the point distances are reported from, and `source` names
    which rule produced the bias, for logs and tests."""

    source: str
    origin: LatLng
    radius_m: float | None = None
    low: LatLng | None = None
    high: LatLng | None = None

    def location_bias(self) -> dict[str, Any]:
        if self.radius_m is not None:
            return {"circle": {"center": self.origin.as_google(), "radius": self.radius_m}}
        assert self.low is not None and self.high is not None
        return {"rectangle": {"low": self.low.as_google(), "high": self.high.as_google()}}


@dataclass(frozen=True)
class _Anchor:
    strength: int
    at: datetime
    point: LatLng


def _point(place: Place | None) -> LatLng | None:
    if place is None or place.latitude is None or place.longitude is None:
        return None
    return LatLng(place.latitude, place.longitude)


def _on(moment: datetime | None, day: date) -> bool:
    return moment is not None and moment.date() == day


def _departure(item: TripItem) -> datetime:
    """For putting a day's bookings in order. The stored instant when there is
    one, since separate tickets can leave from different zones."""
    if item.starts_at_utc is not None:
        return item.starts_at_utc.astimezone(UTC).replace(tzinfo=None)
    return item.starts_at


def _day_anchors(items: list[TripItem], day: date, day_place: Place | None) -> list[_Anchor]:
    """The day's places. Transit ones are in travel order: bookings by
    departure, then each booking's legs as they come. Going by wall time would
    get that wrong, since a flight can land "before" it took off."""
    anchors: list[tuple[int, datetime, Place | None]] = []
    noon = datetime.combine(day, datetime.min.time()) + timedelta(hours=12)
    for item in sorted(items, key=_departure):
        if item.kind is TripItemKind.LODGING:
            if item.ends_at is None:  # the API requires a check-out
                continue
            if item.starts_at.date() <= day < item.ends_at.date():
                anchors.append((_STAY, item.starts_at, item.place))
            elif _on(item.ends_at, day):
                anchors.append((_VISIT, item.ends_at, item.place))
        elif item.kind is TripItemKind.TRANSIT:
            legs: list[TripItem | TripItemTransitSegment] = list(item.transit_segments) or [item]
            for leg in legs:
                if _on(leg.starts_at, day):
                    anchors.append((_TRANSIT, leg.starts_at, leg.place))
                if _on(leg.ends_at, day):
                    anchors.append((_TRANSIT, leg.ends_at, leg.end_place))
        else:
            last = (item.ends_at or item.starts_at).date()
            if item.starts_at.date() <= day <= last:
                # An activity running over several days counts on each of them.
                at = item.starts_at if item.starts_at.date() == day else noon
                anchors.append((_VISIT, at, item.place))
    if day_place is not None:
        anchors.append((_DAY_PLACE, noon, day_place))
    return [
        _Anchor(strength, at, point)
        for strength, at, place in anchors
        if (point := _point(place)) is not None
    ]


def _main_anchor(anchors: list[_Anchor]) -> _Anchor | None:
    """Where the day ends: where the user sleeps, else where the last leg
    arrives, else the latest stop, else the day's place."""
    if not anchors:
        return None
    strongest = min(anchor.strength for anchor in anchors)
    candidates = [anchor for anchor in anchors if anchor.strength == strongest]
    if strongest == _TRANSIT:
        return candidates[-1]
    return max(candidates, key=lambda a: a.at)


def _borrowed_anchor(anchors: list[_Anchor], *, lender: date, on_date: date) -> _Anchor | None:
    """What an empty day takes from another one. An earlier day lends where it
    ended. A later day lends where it starts: where its first leg departs from
    (the day before a flight home the user is still at the departure end), else
    its earliest stop. A day's own place only counts when nothing is booked."""
    if lender < on_date:
        return _main_anchor(anchors)
    transit = [anchor for anchor in anchors if anchor.strength == _TRANSIT]
    if transit:
        return transit[0]
    booked = [anchor for anchor in anchors if anchor.strength != _DAY_PLACE]
    return min(booked or anchors, key=lambda a: a.at, default=None)


def _day_bias(anchors: list[_Anchor]) -> SearchBias | None:
    main = _main_anchor(anchors)
    if main is None:
        return None
    radius_km = DAY_RADIUS_KM
    for anchor in anchors:
        apart = distance_km(
            main.point.latitude, main.point.longitude,
            anchor.point.latitude, anchor.point.longitude,
        )
        if apart <= MAX_RADIUS_KM:
            radius_km = max(radius_km, apart)
    source = "stay" if main.strength == _STAY else "day_place" if main.strength == _DAY_PLACE else "day"
    return SearchBias(source=source, origin=main.point, radius_m=radius_km * 1000)


def _nearest_day_bias(
    items: list[TripItem],
    days: dict[date, Place | None],
    on_date: date,
    anchors: Callable[[date], list[_Anchor]],
) -> SearchBias | None:
    """A 50 km circle on the closest day of the trip that has a place, however
    far from `on_date`. Ties go to the earlier day, where the user comes from."""
    candidates: set[date] = set(days)
    for item in items:
        candidates.add(item.starts_at.date())
        if item.ends_at is not None:
            candidates.add(item.ends_at.date())
        for leg in item.transit_segments:
            candidates.add(leg.starts_at.date())
            if leg.ends_at is not None:
                candidates.add(leg.ends_at.date())
    for day in sorted(candidates, key=lambda d: (abs((d - on_date).days), d)):
        main = _borrowed_anchor(anchors(day), lender=day, on_date=on_date)
        if main is not None:
            return SearchBias(
                source="nearest_day", origin=main.point, radius_m=MAX_RADIUS_KM * 1000
            )
    return None


def _viewport_corners(viewport: dict[str, Any] | None) -> tuple[LatLng, LatLng] | None:
    try:
        low, high = viewport["low"], viewport["high"]  # type: ignore[index]
        return (
            LatLng(float(low["latitude"]), float(low["longitude"])),
            LatLng(float(high["latitude"]), float(high["longitude"])),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _wrap(longitude: float) -> float:
    return (longitude + 180) % 360 - 180


def _longitude_cover(spans: list[tuple[float, float]]) -> tuple[float, float] | None:
    """The narrowest arc of longitude, as (west edge, east edge), that covers
    every (low, high) span. The east edge may be past 180 when the arc crosses
    the antimeridian. A span with low > high crosses it too, as Google writes
    it. That's why this isn't a plain min/max: Fiji and Samoa joined by min/max
    would make a box around the far side of the world. None when the spans
    wrap the whole globe."""
    arcs = sorted((low, high if high >= low else high + 360) for low, high in spans)
    merged: list[list[float]] = []  # [west, east], east may pass 180
    for west, east in arcs:
        if merged and west <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], east)
        else:
            merged.append([west, east])
    if merged[-1][1] - merged[0][0] >= 360:
        return None
    # The cover is everything but the widest gap between neighbouring arcs,
    # counting the one from the last arc round to the first.
    gaps = [
        (merged[i + 1][0] - merged[i][1], merged[i + 1][0], merged[i][1] + 360)
        for i in range(len(merged) - 1)
    ]
    gaps.append((merged[0][0] + 360 - merged[-1][1], merged[0][0], merged[-1][1]))
    gap, west, east = max(gaps)
    if gap <= 0:
        return None
    return (west - 360, east - 360) if west >= 180 else (west, east)


def _area_bias(areas: list[Area], now: datetime | None) -> SearchBias | None:
    corners = [
        found
        for area in areas
        if area_geo_is_current(area, now=now)
        and (found := _viewport_corners(area.viewport)) is not None
    ]
    if not corners:
        return None
    cover = _longitude_cover([(low.longitude, high.longitude) for low, high in corners])
    if cover is None or cover[1] - cover[0] > MAX_RECTANGLE_SPAN_DEGREES:
        return None
    west, east = cover
    south = min(low.latitude for low, _ in corners)
    north = max(high.latitude for _, high in corners)
    return SearchBias(
        source="areas",
        origin=LatLng((south + north) / 2, _wrap((west + east) / 2)),
        low=LatLng(south, west),
        # Not _wrap: an east edge of exactly 180 must stay 180, not become -180.
        high=LatLng(north, east - 360 if east > 180 else east),
    )


def resolve_search_bias(
    session: Session,
    trip: Trip,
    member: TripMember,
    *,
    on_date: date | None = None,
    editing: TripItem | None = None,
    device: LatLng | None = None,
    now: datetime | None = None,
) -> SearchBias | None:
    """Where to bias a place search made by `member` on `trip`, or None when
    nothing at all is known. `on_date` is the day being planned. `editing` is
    the item being edited: its own date is used when `on_date` isn't given, and
    it never counts as evidence, so search isn't drawn to the place it's
    replacing. `device` is where the phone is, the last resort. Only items whose
    place the member can see count (see app.services.item_visibility)."""
    if on_date is None and editing is not None:
        on_date = editing.starts_at.date()

    nearest: SearchBias | None = None
    if on_date is not None:
        items = list(
            session.scalars(
                visible_items(trip, member).options(
                    selectinload(TripItem.participants),
                    selectinload(TripItem.place),
                    selectinload(TripItem.end_place),
                    selectinload(TripItem.transit_segments).selectinload(TripItemTransitSegment.place),
                    selectinload(TripItem.transit_segments).selectinload(TripItemTransitSegment.end_place),
                )
            )
        )
        # A closed item the member isn't on is listed without its place, and the
        # distances in the results would give that place away.
        items = [item for item in items if not is_redacted(item, member.id)]
        if editing is not None:
            items = [item for item in items if item.id != editing.id]
        days = {
            day.date: day.place
            for day in session.scalars(
                select(TripDay).options(selectinload(TripDay.place)).where(TripDay.trip_id == trip.id)
            )
        }

        def anchors(day: date) -> list[_Anchor]:
            return _day_anchors(items, day, days.get(day))

        bias = _day_bias(anchors(on_date))
        if bias is not None:
            return bias
        for neighbour in (on_date - timedelta(days=1), on_date + timedelta(days=1)):
            main = _borrowed_anchor(anchors(neighbour), lender=neighbour, on_date=on_date)
            if main is not None:
                return SearchBias(
                    source="nearby_day", origin=main.point, radius_m=MAX_RADIUS_KM * 1000
                )
        nearest = _nearest_day_bias(items, days, on_date, anchors)

    area_ids: list[uuid.UUID] = list(trip.area_ids or [])
    by_id = {area.id: area for area in session.scalars(select(Area).where(Area.id.in_(area_ids)))}
    bias = _area_bias([by_id[i] for i in area_ids if i in by_id], now)
    if bias is None:
        bias = nearest
    if bias is None and device is not None:
        bias = SearchBias(source="device", origin=device, radius_m=MAX_RADIUS_KM * 1000)
    return bias
