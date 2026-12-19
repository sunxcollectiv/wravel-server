"""When a trip locks (24h into day 1) and ends (when its last day does), read
in the trip's own zones, whatever they are known from."""

import uuid
from datetime import UTC, datetime

import pytest

from app.models import Trip
from app.services.trip_lock import LATEST_ZONE, TripStage, trip_lock
from tests.conftest import BEFORE_JAPAN

# JAPAN_TRIP runs 2026-04-09 to 2026-04-15.


@pytest.fixture(autouse=True)
def _before_the_trip(clock):
    """These trips are edited as plans, before they've started and locked."""
    clock.now = BEFORE_JAPAN


def _lock(session, trip):
    """The lock worked out afresh, after checking the stored copy agrees."""
    session.expire_all()
    row = session.get(Trip, uuid.UUID(trip["id"]))
    lock = trip_lock(row)
    assert row.locks_at == lock.locks_at
    return lock


def _locks_at(client, trip, headers):
    response = client.get(f"/trips/{trip['id']}", headers=headers)
    assert response.status_code == 200, response.text
    return datetime.fromisoformat(response.json()["locks_at"])


def _add_item(client, trip, headers, **fields):
    payload = {"kind": "activity", "title": "x", "starts_at": "2026-04-10T09:00:00", **fields}
    response = client.post(f"/trips/{trip['id']}/items", json=payload, headers=headers)
    assert response.status_code == 201, response.text


def test_read_in_the_zone_the_trip_starts_in(client, session, make_user, make_trip):
    sun = make_user("sun")
    lock = _lock(session, make_trip(sun, timezone="Asia/Tokyo"))
    # Midnight 2026-04-09 in Tokyo is 15:00 UTC the day before.
    assert lock.locks_at == datetime(2026, 4, 9, 15, tzinfo=UTC)
    # The last day ends at midnight Tokyo going into the 16th.
    assert lock.ends_at == datetime(2026, 4, 15, 15, tzinfo=UTC)
    assert (lock.start_timezone, lock.end_timezone) == ("Asia/Tokyo", "Asia/Tokyo")


def test_each_end_reads_its_own_day(client, make_user, session, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun, timezone="America/Los_Angeles")
    url = f"/trips/{trip['id']}/days"
    # Flies home from Tokyo; the first zone is the one that counts, not the rest.
    zones = {"timezones": ["Asia/Tokyo", "America/Los_Angeles"]}
    assert client.patch(f"{url}/2026-04-15", json=zones, headers=sun).status_code == 200
    lock = _lock(session, trip)
    assert lock.locks_at == datetime(2026, 4, 10, 7, tzinfo=UTC)  # PDT is UTC-7
    assert lock.ends_at == datetime(2026, 4, 15, 15, tzinfo=UTC)
    assert lock.end_timezone == "Asia/Tokyo"


def test_stages(client, session, make_user, make_trip):
    sun = make_user("sun")
    lock = _lock(session, make_trip(sun, timezone="Asia/Tokyo"))
    assert lock.stage(datetime(2026, 4, 9, 14, 59, tzinfo=UTC)) == TripStage.OPEN
    assert lock.stage(datetime(2026, 4, 9, 15, tzinfo=UTC)) == TripStage.LOCKED
    assert lock.stage(datetime(2026, 4, 15, 14, 59, tzinfo=UTC)) == TripStage.LOCKED
    assert lock.stage(datetime(2026, 4, 15, 15, tzinfo=UTC)) == TripStage.ENDED


def test_an_empty_trip_with_no_zone_waits_for_the_last_zone_on_earth(
    client, session, make_user, make_trip
):
    sun = make_user("sun")
    lock = _lock(session, make_trip(sun))
    # Day 1 is over everywhere at noon UTC the next day.
    assert lock.locks_at == datetime(2026, 4, 10, 12, tzinfo=UTC)
    assert lock.ends_at == datetime(2026, 4, 16, 12, tzinfo=UTC)
    assert (lock.start_timezone, lock.end_timezone) == (LATEST_ZONE, LATEST_ZONE)


def test_items_never_move_the_lock(client, session, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    _add_item(client, trip, sun)
    _add_item(
        client,
        trip,
        sun,
        kind="transit",
        starts_at="2026-04-09T10:00:00",
        start_timezone="Asia/Tokyo",
        ends_at="2026-04-15T22:00:00",
        end_timezone="Pacific/Honolulu",
    )
    lock = _lock(session, trip)
    assert (lock.start_timezone, lock.end_timezone) == (LATEST_ZONE, LATEST_ZONE)


def test_the_day_place_stands_in_for_a_missing_zone(
    client, session, make_user, admin, make_trip
):
    sun = make_user("sun")
    trip = make_trip(sun)
    place = client.post("/places", json={"google_place_id": "g-paris"}, headers=sun).json()
    patched = client.patch(
        f"/admin/places/{place['id']}", json={"timezone": "Europe/Paris"}, headers=admin
    )
    assert patched.status_code == 200, patched.text
    day = client.patch(
        f"/trips/{trip['id']}/days/2026-04-09", json={"place_id": place["id"]}, headers=sun
    )
    assert day.status_code == 200, day.text
    lock = _lock(session, trip)
    assert lock.start_timezone == "Europe/Paris"
    assert lock.locks_at == datetime(2026, 4, 9, 22, tzinfo=UTC)  # CEST is UTC+2
    assert lock.end_timezone == LATEST_ZONE  # the last day has no place


def test_a_new_zone_on_the_place_moves_the_lock(
    client, session, make_user, admin, make_trip
):
    sun = make_user("sun")
    trip = make_trip(sun)
    place = client.post("/places", json={"google_place_id": "g-paris"}, headers=sun).json()
    url = f"/trips/{trip['id']}/days/2026-04-09"
    assert client.patch(url, json={"place_id": place["id"]}, headers=sun).status_code == 200
    assert _lock(session, trip).start_timezone == LATEST_ZONE

    patched = client.patch(
        f"/admin/places/{place['id']}", json={"timezone": "Europe/Paris"}, headers=admin
    )
    assert patched.status_code == 200, patched.text
    assert _locks_at(client, trip, sun) == datetime(2026, 4, 9, 22, tzinfo=UTC)
    assert _lock(session, trip).start_timezone == "Europe/Paris"


def test_locks_at_follows_the_dates_and_day_one(client, session, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun, timezone="Asia/Tokyo")
    url = f"/trips/{trip['id']}"
    assert datetime.fromisoformat(trip["locks_at"]) == datetime(2026, 4, 9, 15, tzinfo=UTC)

    moved = client.patch(url, json={"start_date": "2026-04-11"}, headers=sun)
    assert moved.status_code == 200, moved.text
    assert datetime.fromisoformat(moved.json()["locks_at"]) == datetime(
        2026, 4, 11, 15, tzinfo=UTC
    )

    zones = {"timezones": ["Europe/London"]}
    assert client.patch(f"{url}/days/2026-04-11", json=zones, headers=sun).status_code == 200
    assert _locks_at(client, trip, sun) == datetime(2026, 4, 11, 23, tzinfo=UTC)  # BST
    # A day in the middle doesn't count.
    zones = {"timezones": ["America/New_York"]}
    assert client.patch(f"{url}/days/2026-04-12", json=zones, headers=sun).status_code == 200
    assert _locks_at(client, trip, sun) == datetime(2026, 4, 11, 23, tzinfo=UTC)
    _lock(session, trip)


def test_a_short_trip_never_locks_after_it_ends(client, session, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun, start_date="2026-04-09", end_date="2026-04-10", timezone="Etc/GMT+12")
    url = f"/trips/{trip['id']}/days/2026-04-10"
    # Across the date line: day 2 in UTC+14 is over before day 1 in UTC-12 is.
    zones = {"timezones": ["Pacific/Kiritimati"]}
    assert client.patch(url, json=zones, headers=sun).status_code == 200
    lock = _lock(session, trip)
    assert lock.ends_at == datetime(2026, 4, 10, 10, tzinfo=UTC)
    assert lock.locks_at == lock.ends_at


# --- what a lock holds still ---


def test_once_locked_the_start_date_stays(client, make_user, make_trip, clock):
    sun = make_user("sun")
    trip = make_trip(sun, timezone="Asia/Tokyo")
    url = f"/trips/{trip['id']}"

    clock.now = datetime(2026, 4, 9, 14, 59, tzinfo=UTC)  # a minute before it locks
    assert client.patch(url, json={"start_date": "2026-04-10"}, headers=sun).status_code == 200
    assert client.patch(url, json={"start_date": "2026-04-09"}, headers=sun).status_code == 200

    clock.now = datetime(2026, 4, 9, 15, tzinfo=UTC)
    for path in (url, f"{url}/quote"):
        call = client.patch if path == url else client.post
        moved = call(path, json={"start_date": "2026-04-10"}, headers=sun)
        assert moved.status_code == 409, moved.text
    # Its end still moves either way, and resending the same start is no change.
    for end in ("2026-04-17", "2026-04-12"):
        edit = {"start_date": "2026-04-09", "end_date": end}
        assert client.patch(url, json=edit, headers=sun).status_code == 200
    assert client.get(url, headers=sun).json()["start_date"] == "2026-04-09"


def test_once_passed_the_lock_stays_put(client, session, make_user, make_trip, clock):
    sun = make_user("sun")
    trip = make_trip(sun, timezone="Asia/Tokyo")
    day_one = f"/trips/{trip['id']}/days/2026-04-09"
    latest = {"timezones": [LATEST_ZONE]}

    clock.now = datetime(2026, 4, 9, 16, tzinfo=UTC)  # an hour after it locked
    assert client.patch(day_one, json=latest, headers=sun).status_code == 200
    # Read in UTC-12 the trip would lock 21 hours later, after now; it doesn't.
    assert trip_lock(session.get(Trip, uuid.UUID(trip["id"]))).locks_at > clock.now
    assert _locks_at(client, trip, sun) == datetime(2026, 4, 9, 15, tzinfo=UTC)


def test_a_start_moved_into_the_past_locks_the_trip(client, make_user, make_trip, clock):
    sun = make_user("sun")
    trip = make_trip(sun, timezone="Asia/Tokyo")
    url = f"/trips/{trip['id']}"

    clock.now = datetime(2026, 4, 9, 14, 59, tzinfo=UTC)
    assert client.patch(url, json={"start_date": "2026-04-08"}, headers=sun).status_code == 200
    assert _locks_at(client, trip, sun) == datetime(2026, 4, 8, 15, tzinfo=UTC)
    # A day already 24 hours under way: no taking it back.
    assert client.patch(url, json={"start_date": "2026-04-09"}, headers=sun).status_code == 409
