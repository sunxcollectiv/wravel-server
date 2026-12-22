"""Every item must fit its trip's dates (app.services.trip_matching): checked
when an item is added or moved, and when the trip's dates change."""

import uuid
from datetime import datetime

import pytest

from app.models import TripItem
from tests.conftest import BEFORE_JAPAN


@pytest.fixture(autouse=True)
def _before_the_trip(clock):
    """These trips are edited as plans, before they've started and locked."""
    clock.now = BEFORE_JAPAN


def _post(client, trip, headers, **fields):
    payload = {"kind": "activity", "title": "x", "starts_at": "2026-04-10T12:00:00", **fields}
    return client.post(f"/trips/{trip['id']}/items", json=payload, headers=headers)


def _add(client, trip, headers, **fields):
    response = _post(client, trip, headers, **fields)
    assert response.status_code == 201, response.text
    return response.json()


def test_adding_an_item_outside_the_dates_is_refused(client, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)  # 04-09 .. 04-15
    assert _post(client, trip, sun, starts_at="2026-04-08T12:00:00").status_code == 422
    stay = {"kind": "lodging", "starts_at": "2026-04-13T15:00:00"}
    assert _post(client, trip, sun, **stay, ends_at="2026-04-16T11:00:00").status_code == 422
    assert _post(client, trip, sun, **stay, ends_at="2026-04-15T11:00:00").status_code == 201
    # A late arrival the evening before, and a red-eye home, are fine.
    flight = {"kind": "transit"}
    late = {"starts_at": "2026-04-08T17:00:00", "ends_at": "2026-04-08T22:00:00"}
    red_eye = {"starts_at": "2026-04-16T01:30:00", "ends_at": "2026-04-16T09:00:00"}
    assert _post(client, trip, sun, **flight, **late).status_code == 201
    assert _post(client, trip, sun, **flight, **red_eye).status_code == 201


def test_a_stay_may_check_in_from_nine_the_evening_before(client, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)  # 04-09 .. 04-15
    stay = {"kind": "lodging", "ends_at": "2026-04-11T11:00:00"}
    assert _post(client, trip, sun, **stay, starts_at="2026-04-08T20:59:00").status_code == 422
    item = _add(client, trip, sun, **stay, starts_at="2026-04-08T21:00:00")
    url = f"/trips/{trip['id']}/items/{item['id']}"
    later = client.patch(url, json={"starts_at": "2026-04-08T23:30:00"}, headers=sun)
    assert later.status_code == 200, later.text
    earlier = client.patch(url, json={"starts_at": "2026-04-08T15:00:00"}, headers=sun)
    assert earlier.status_code == 422
    # Starting the trip a day later would leave it behind.
    moved = client.patch(f"/trips/{trip['id']}", json={"start_date": "2026-04-10"}, headers=sun)
    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"]["item_ids"] == [item["id"]]


def test_moving_an_item_out_is_refused(client, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    item = _add(client, trip, sun)
    url = f"/trips/{trip['id']}/items/{item['id']}"
    moved = client.patch(url, json={"starts_at": "2026-04-16T12:00:00"}, headers=sun)
    assert moved.status_code == 422, moved.text
    # Turning a flight landing the evening before into a dinner then is too.
    flight = _add(
        client, trip, sun, kind="transit",
        starts_at="2026-04-08T17:00:00", ends_at="2026-04-08T22:00:00",
    )
    url = f"/trips/{trip['id']}/items/{flight['id']}"
    assert client.patch(url, json={"kind": "activity"}, headers=sun).status_code == 422


def test_an_item_from_before_the_rule_can_still_be_edited(
    client, session, make_user, make_trip
):
    sun = make_user("sun")
    trip = make_trip(sun)
    item = _add(client, trip, sun)
    # Put outside the dates behind the API's back, as older data may be.
    session.get(TripItem, uuid.UUID(item["id"])).starts_at = datetime(2026, 4, 20, 12)
    session.commit()
    url = f"/trips/{trip['id']}/items/{item['id']}"
    assert client.patch(url, json={"title": "Renamed"}, headers=sun).status_code == 200
    moved = client.patch(url, json={"starts_at": "2026-04-21T12:00:00"}, headers=sun)
    assert moved.status_code == 422
    # Nor does it hold up the trip's dates.
    later = client.patch(f"/trips/{trip['id']}", json={"start_date": "2026-04-10"}, headers=sun)
    assert later.status_code == 200, later.text


def test_new_dates_may_not_leave_items_behind(client, make_user, make_trip):
    sun, sean = make_user("sun"), make_user("sean")
    trip = make_trip(sun, members=[{"email": sean.email}])
    first = _add(client, trip, sun, starts_at="2026-04-09T12:00:00")
    _add(client, trip, sean, starts_at="2026-04-09T18:00:00", visibility="private")
    _add(client, trip, sun, starts_at="2026-04-12T12:00:00")
    url = f"/trips/{trip['id']}"

    later = {"start_date": "2026-04-11", "end_date": "2026-04-17"}
    postponed = client.patch(url, json=later, headers=sun)
    assert postponed.status_code == 409, postponed.text
    # Sun is told about their own, and that one more is somebody else's.
    detail = postponed.json()["detail"]
    assert (detail["item_ids"], detail["hidden_count"]) == ([first["id"]], 1)
    # The price check says the same, so an app learns before asking to confirm.
    quoted = client.post(f"{url}/quote", json=later, headers=sun)
    assert (quoted.status_code, quoted.json()["detail"]) == (409, detail)
    assert client.get(url, headers=sun).json()["start_date"] == "2026-04-09"

    # Widening is always fine; then the items can move, and the dates follow.
    assert client.patch(url, json={"end_date": "2026-04-17"}, headers=sun).status_code == 200
    items = client.get(f"{url}/items", headers=sun).json()
    for item in items:
        if item["starts_at"].startswith("2026-04-09"):
            moved = client.patch(
                f"{url}/items/{item['id']}", json={"starts_at": "2026-04-11T12:00:00"},
                headers=sun,
            )
            assert moved.status_code == 200, moved.text
    still = client.patch(url, json={"start_date": "2026-04-11"}, headers=sun)
    assert still.status_code == 409  # sean's private one is still on the 9th
    assert still.json()["detail"]["hidden_count"] == 1
