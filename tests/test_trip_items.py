import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import (
    Place,
    TripItem,
    TripItemLodging,
    TripItemParticipant,
    TripItemTransitSegment,
)

V2 = {"X-Wravel-API-Version": "2026-12-07"}  # per-leg departures and segment_id


def _place(client, headers, admin, **fields):
    """Register a stub from a Google id (as the user), then fill in the given
    fields (name, timezone, ...) via the admin endpoint the way the later
    enrichment/review step would."""
    stub = client.post(
        "/places", json={"google_place_id": f"g-{fields['name']}"}, headers=headers
    )
    assert stub.status_code == 201, stub.text
    enriched = client.patch(f"/admin/places/{stub.json()['id']}", json=fields, headers=admin)
    assert enriched.status_code == 200, enriched.text
    return enriched.json()


def test_itinerary_flags_stale_places_for_followup_refresh(client, make_user, admin, make_trip, session):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"

    spot = _place(client, sun, admin, name="Blue Bottle", timezone="America/Los_Angeles")
    created = client.post(
        url,
        json={
            "kind": "activity",
            "title": "Coffee",
            "starts_at": "2026-04-10T09:00:00",
            "start_timezone": "America/Los_Angeles",
            "place_id": spot["id"],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text

    # The stub was never Google-enriched, so the itinerary flags it for a
    # follow-up POST /places/refresh.
    itinerary_url = f"/trips/{trip['id']}/itinerary"
    itinerary = client.get(itinerary_url, headers=sun).json()
    assert spot["id"] in itinerary["stale_place_ids"]

    # Once its cache is fresh, it drops out of the flag list.
    place = session.get(Place, uuid.UUID(spot["id"]))
    place.google_data = {"photos": []}
    place.google_fetched_at = datetime.now(UTC)
    session.commit()
    itinerary = client.get(itinerary_url, headers=sun).json()
    assert itinerary["stale_place_ids"] == []


def test_item_round_trip_with_places(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    kyoto = _place(client, sun, admin, name="Kyoto Station", timezone="Asia/Tokyo")
    osaka = _place(client, sun, admin, name="Shin-Osaka Station", timezone="Asia/Tokyo")

    # Wall times only; both zones come from the places.
    created = client.post(
        url,
        json={
            "kind": "transit",
            "title": "Train to Osaka",
            "tags": ["Transit", "JR"],
            "starts_at": "2026-04-14T09:00:00",
            "ends_at": "2026-04-14T09:30:00",
            "place_id": kyoto["id"],
            "end_place_id": osaka["id"],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["place"]["name"] == "Kyoto Station"
    assert item["end_place"]["name"] == "Shin-Osaka Station"
    assert item["starts_at"] == "2026-04-14T09:00:00"
    assert item["start_timezone"] == "Asia/Tokyo"
    assert item["ends_at"] == "2026-04-14T09:30:00"
    assert item["end_timezone"] == "Asia/Tokyo"
    assert item["starts_at_utc"] == "2026-04-14T00:00:00Z"
    assert item["ends_at_utc"] == "2026-04-14T00:30:00Z"
    assert item["tags"] == ["Transit", "JR"]
    assert item["requirement"] is None
    assert item["visibility"] == "closed"  # a transit's default; only activities are open
    assert item["redacted"] is False
    assert item["created_by"]["email"] == "sun@example.com"
    # With no participants given, it's just for whoever added it.
    assert [(p["member"]["email"], p["status"]) for p in item["participants"]] == [
        ("sun@example.com", None)
    ]
    # A plain hop is kept as its single leg, mirroring the item's own ends.
    assert len(item["segments"]) == 1
    leg = item["segments"][0]
    assert leg["position"] == 0
    assert (leg["place"]["name"], leg["end_place"]["name"]) == ("Kyoto Station", "Shin-Osaka Station")
    assert (leg["starts_at"], leg["ends_at"]) == ("2026-04-14T09:00:00", "2026-04-14T09:30:00")

    # Changing the place id is reflected in the embedded place.
    patched = client.patch(
        f"{url}/{item['id']}", json={"place_id": osaka["id"], "notes": "Car 5"}, headers=sun
    )
    assert patched.status_code == 200
    assert patched.json()["place"]["name"] == "Shin-Osaka Station"
    assert patched.json()["notes"] == "Car 5"

    assert client.delete(f"{url}/{item['id']}", headers=sun).status_code == 204
    assert client.get(f"{url}/{item['id']}", headers=sun).status_code == 404


def test_item_validation(client, make_user, admin, make_trip):
    sun, stranger = make_user("sun"), make_user("stranger")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    base = {
        "kind": "activity",
        "title": "Dinner",
        "starts_at": "2026-04-09T18:30:00",
        "start_timezone": "Asia/Tokyo",
    }

    # An offset with no zone to read it in can't be stored faithfully.
    offset_no_zone = {**base, "starts_at": "2026-04-09T18:30:00+09:00"}
    del offset_no_zone["start_timezone"]
    assert client.post(url, json=offset_no_zone, headers=sun).status_code == 422

    ends_first = {**base, "ends_at": "2026-04-09T17:00:00"}
    assert client.post(url, json=ends_first, headers=sun).status_code == 422

    missing_place = {**base, "place_id": str(uuid.uuid4())}
    assert client.post(url, json=missing_place, headers=sun).status_code == 422

    bad_timezone = {**base, "start_timezone": "Asia/Tokio"}
    assert client.post(url, json=bad_timezone, headers=sun).status_code == 422

    end_zone_without_end = {**base, "end_timezone": "Asia/Tokyo"}
    assert client.post(url, json=end_zone_without_end, headers=sun).status_code == 422
    end_zone_on_floating = {
        **base, "ends_at": "2026-04-09T20:00:00", "end_timezone": "Asia/Tokyo"
    }
    del end_zone_on_floating["start_timezone"]
    assert client.post(url, json=end_zone_on_floating, headers=sun).status_code == 422

    # The old group/personal scope and `shared` visibility are gone.
    assert client.post(url, json={**base, "visibility": "shared"}, headers=sun).status_code == 422

    assert client.post(url, json=base, headers=stranger).status_code == 404

    item = client.post(url, json=base, headers=sun).json()
    item_url = f"{url}/{item['id']}"
    moved_before_start = {"ends_at": "2026-04-09T10:00:00"}
    assert client.patch(item_url, json=moved_before_start, headers=sun).status_code == 422
    # The old single-zone field is gone, not silently ignored.
    assert client.patch(item_url, json={"timezone": "Asia/Tokyo"}, headers=sun).status_code == 422

    assert client.patch(item_url, json={"scope": "group"}, headers=sun).status_code == 422
    assert client.patch(item_url, json={"visibility": None}, headers=sun).status_code == 422
    assert client.patch(item_url, json={"colour": "red"}, headers=sun).status_code == 422
    # requirement is an optional label on any item.
    changed = client.patch(item_url, json={"requirement": "mandatory"}, headers=sun)
    assert changed.status_code == 200
    assert changed.json()["requirement"] == "mandatory"
    cleared = client.patch(item_url, json={"requirement": None}, headers=sun)
    assert cleared.json()["requirement"] is None


def test_items_without_a_zone_float(client, make_user, admin, make_trip):
    """'Dinner at my place at 7 on the 17th' needs no zone: it's kept as
    written, with no instant, and the client reads it in whatever zone fits."""
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    created = client.post(
        url,
        json={
            "kind": "activity",
            "title": "Dinner at my place",
            "starts_at": "2026-04-17T19:00:00",
            "ends_at": "2026-04-17T22:00:00",
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["starts_at"] == "2026-04-17T19:00:00"
    assert item["start_timezone"] is None
    assert item["starts_at_utc"] is None
    assert item["ends_at"] == "2026-04-17T22:00:00"
    assert item["end_timezone"] is None
    assert item["ends_at_utc"] is None
    item_url = f"{url}/{item['id']}"

    # Floating ends are ordered as wall times.
    assert client.patch(item_url, json={"ends_at": "2026-04-17T18:00:00"}, headers=sun).status_code == 422

    # Giving it a zone pins it; the end takes the same zone.
    pinned = client.patch(item_url, json={"start_timezone": "Asia/Tokyo"}, headers=sun)
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["starts_at"] == "2026-04-17T19:00:00"
    assert pinned.json()["starts_at_utc"] == "2026-04-17T10:00:00Z"
    assert pinned.json()["end_timezone"] == "Asia/Tokyo"
    assert pinned.json()["ends_at_utc"] == "2026-04-17T13:00:00Z"

    # And it can be set adrift again.
    floating = client.patch(item_url, json={"start_timezone": None}, headers=sun)
    assert floating.status_code == 200, floating.text
    assert floating.json()["start_timezone"] is None
    assert floating.json()["starts_at_utc"] is None
    assert floating.json()["end_timezone"] is None
    assert floating.json()["ends_at_utc"] is None

    # A floating item that gets a located place takes the place's zone.
    hnd = _place(client, sun, admin, name="HND", timezone="Asia/Tokyo")
    located = client.patch(item_url, json={"place_id": hnd["id"]}, headers=sun)
    assert located.json()["start_timezone"] == "Asia/Tokyo"


def test_aware_times_are_converted_into_the_resolved_zone(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    created = client.post(
        f"/trips/{trip['id']}/items",
        json={
            "kind": "activity",
            "title": "Call from the office",
            "starts_at": "2026-04-14T09:00:00+09:00",
            "start_timezone": "America/Los_Angeles",
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    assert created.json()["starts_at"] == "2026-04-13T17:00:00"
    assert created.json()["start_timezone"] == "America/Los_Angeles"
    assert created.json()["starts_at_utc"] == "2026-04-14T00:00:00Z"


def test_patching_only_the_timezone_keeps_the_wall_time(client, make_user, admin, make_trip):
    """The 'right time, wrong zone' fix: 09:00 stays 09:00, the instant moves."""
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    item = client.post(
        url,
        json={
            "kind": "activity",
            "title": "Standup",
            "starts_at": "2026-04-14T09:00:00",
            "start_timezone": "Asia/Tokyo",
        },
        headers=sun,
    ).json()
    assert item["starts_at_utc"] == "2026-04-14T00:00:00Z"

    moved = client.patch(
        f"{url}/{item['id']}", json={"start_timezone": "Europe/London"}, headers=sun
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["starts_at"] == "2026-04-14T09:00:00"
    assert moved.json()["start_timezone"] == "Europe/London"
    assert moved.json()["starts_at_utc"] == "2026-04-14T08:00:00Z"

    # A naive time alone is read in the stored zone; an aware one is converted into it.
    later = client.patch(f"{url}/{item['id']}", json={"starts_at": "2026-04-14T10:00:00"}, headers=sun)
    assert later.json()["starts_at_utc"] == "2026-04-14T09:00:00Z"
    aware = client.patch(
        f"{url}/{item['id']}", json={"starts_at": "2026-04-14T12:00:00Z"}, headers=sun
    )
    assert aware.json()["starts_at"] == "2026-04-14T13:00:00"
    assert aware.json()["start_timezone"] == "Europe/London"


def test_clearing_ends_at_clears_its_timezone(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    item = client.post(
        url,
        json={
            "kind": "activity",
            "title": "Retreat",
            "starts_at": "2026-04-09T15:00:00",
            "start_timezone": "Asia/Tokyo",
            "ends_at": "2026-04-11T11:00:00",
            "end_timezone": "Asia/Tokyo",
        },
        headers=sun,
    ).json()
    item_url = f"{url}/{item['id']}"
    assert item["ends_at_utc"] == "2026-04-11T02:00:00Z"

    # The end zone can't be sent without an end time; nulling it just re-resolves.
    cleared = client.patch(item_url, json={"ends_at": None}, headers=sun)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["ends_at"] is None
    assert cleared.json()["end_timezone"] is None
    assert cleared.json()["ends_at_utc"] is None
    assert client.patch(item_url, json={"end_timezone": "Asia/Tokyo"}, headers=sun).status_code == 422

    # Setting an end again with no zone falls back to the start's.
    restored = client.patch(item_url, json={"ends_at": "2026-04-12T11:00:00"}, headers=sun)
    assert restored.status_code == 200, restored.text
    assert restored.json()["end_timezone"] == "Asia/Tokyo"
    assert restored.json()["ends_at_utc"] == "2026-04-12T02:00:00Z"


def test_cross_zone_transit_may_arrive_at_an_earlier_wall_time(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    flight = {
        "kind": "transit",
        "title": "Fly home",
        "starts_at": "2026-04-14T17:00:00",
        "start_timezone": "Asia/Tokyo",
        "ends_at": "2026-04-14T10:00:00",
        "end_timezone": "America/Los_Angeles",
    }
    # 17:00 JST is 08:00Z; 10:00 PDT the same day is 17:00Z. Later, despite the clock.
    created = client.post(url, json=flight, headers=sun)
    assert created.status_code == 201, created.text
    assert created.json()["starts_at_utc"] == "2026-04-14T08:00:00Z"
    assert created.json()["ends_at_utc"] == "2026-04-14T17:00:00Z"

    # Landing before take-off as instants is still an error.
    backwards = {**flight, "ends_at": "2026-04-13T10:00:00"}
    assert client.post(url, json=backwards, headers=sun).status_code == 422


def test_sync_instants():
    item = TripItem(starts_at=datetime(2026, 4, 14, 9), ends_at=datetime(2026, 4, 14, 10))
    item.sync_instants()
    assert item.starts_at_utc is None and item.ends_at_utc is None  # floating

    item.start_timezone, item.ends_at = "Asia/Tokyo", None
    item.sync_instants()
    assert item.starts_at_utc == datetime(2026, 4, 14, 0, tzinfo=UTC)
    assert item.ends_at_utc is None

    item.ends_at, item.end_timezone = datetime(2026, 4, 14, 10), "America/Los_Angeles"
    item.sync_instants()
    assert item.ends_at_utc == datetime(2026, 4, 14, 17, tzinfo=UTC)

    item.starts_at = datetime(2026, 4, 14, 9, tzinfo=timezone(timedelta(hours=9)))
    with pytest.raises(ValueError):
        item.sync_instants()


def test_items_are_scoped_to_their_trip(client, make_user, admin, make_trip):
    sun = make_user("sun")
    japan, other = make_trip(sun), make_trip(sun, title="Other")
    item = client.post(
        f"/trips/{japan['id']}/items",
        json={
            "kind": "activity",
            "title": "Dinner",
            "starts_at": "2026-04-09T18:30:00",
            "start_timezone": "Asia/Tokyo",
        },
        headers=sun,
    ).json()

    assert client.get(f"/trips/{other['id']}/items/{item['id']}", headers=sun).status_code == 404
    assert client.get(f"/trips/{other['id']}/items", headers=sun).json() == []


def test_itinerary_groups_items_into_local_days(client, make_user, admin, make_trip, add_member):
    """Day 1 of the design: land, check in, Sean arrives, dinner."""
    sun, sean = make_user("sun"), make_user("sean")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}"
    add_member(trip["id"], sun, sean)

    def add(headers=sun, start_timezone="Asia/Tokyo", **item):
        payload = {"start_timezone": start_timezone, **item}
        response = client.post(f"{url}/items", json=payload, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    # Inserted out of order on purpose.
    add(kind="activity", title="Omoide Yokocho dinner", starts_at="2026-04-09T18:30:00")
    # Only the landing time is known: departure and arrival are the same instant.
    add(
        kind="transit",
        title="Land at HND",
        starts_at="2026-04-09T11:00:00",
        ends_at="2026-04-09T11:00:00",
    )
    add(
        kind="lodging",
        title="Hotel Kanade Shinjuku",
        starts_at="2026-04-09T12:00:00",
        ends_at="2026-04-11T11:00:00",
    )
    # Sean posts his own flight; closed like any transit, but the group still
    # sees who lands and when.
    add(
        headers=sean,
        kind="transit",
        title="Sean Salim arrives",
        starts_at="2026-04-09T15:00:00",
    )
    # An instant is fine too: 15:30Z is 00:30 on the 10th in Tokyo.
    golden_gai = add(kind="activity", title="Golden Gai", starts_at="2026-04-09T15:30:00Z")
    assert golden_gai["starts_at"] == "2026-04-10T00:30:00"
    # A floating time sits on the date it names.
    nap = add(kind="activity", title="Jet-lag nap", starts_at="2026-04-10T14:30:00", start_timezone=None)
    assert nap["start_timezone"] is None

    response = client.get(f"{url}/itinerary", headers=sun)
    assert response.status_code == 200
    days = response.json()["days"]

    assert [day["date"] for day in days] == [f"2026-04-{d:02d}" for d in range(9, 16)]
    assert [day["day_number"] for day in days] == [1, 2, 3, 4, 5, 6, 7]

    assert [entry["item"]["title"] for entry in days[0]["items"]] == [
        "Land at HND",
        "Hotel Kanade Shinjuku",
        "Sean Salim arrives",
        "Omoide Yokocho dinner",
    ]
    # The transit items have no distinct arrival (same instant, or none at all)
    # so they stay unphased; the hotel splits, so day 1 carries its check-in.
    assert [entry["phase"] for entry in days[0]["items"]] == [None, "check_in", None, None]
    arrival = days[0]["items"][2]["item"]
    assert arrival["redacted"] is True and arrival["created_by"] is None
    assert arrival["visibility"] == "closed"
    assert [(p["member"]["email"], p["status"]) for p in arrival["participants"]] == [
        ("sean@example.com", None)
    ]
    assert [entry["item"]["title"] for entry in days[1]["items"]] == ["Golden Gai", "Jet-lag nap"]

    phases = [[stay["phase"] for stay in day["lodging"]] for day in days]
    assert phases == [["check_in"], ["staying"], ["check_out"], [], [], [], []]
    # The hotel's 11:00 check-out lands on day 3 as its own timeline entry.
    assert [(e["item"]["title"], e["phase"]) for e in days[2]["items"]] == [
        ("Hotel Kanade Shinjuku", "check_out")
    ]
    assert days[0]["items"][0]["item"]["start_timezone"] == "Asia/Tokyo"


def test_itinerary_days_are_ordered_by_wall_time_regardless_of_zone(client, make_user, admin, make_trip):
    """A day reads like a diary page: by the clock, whatever zone each entry is in."""
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}"

    def add(title, starts_at, start_timezone=None, **item):
        payload = {
            "kind": "activity",
            "title": title,
            "starts_at": starts_at,
            "start_timezone": start_timezone,
            **item,
        }
        assert client.post(f"{url}/items", json=payload, headers=sun).status_code == 201

    # As instants these run LA 10:00 (17:00Z) last, Tokyo 09:00 (00:00Z) first.
    add("Call from LA", "2026-04-10T10:00:00", "America/Los_Angeles")
    add("Tokyo breakfast", "2026-04-10T09:00:00", "Asia/Tokyo")
    add("Packing", "2026-04-10T08:00:00")
    add("Lunch", "2026-04-10T12:30:00")
    # A flight is listed by its departure clock on one day and its arrival clock on the next.
    add(
        "Overnight to Tokyo",
        "2026-04-10T13:00:00",
        "America/Los_Angeles",
        kind="transit",
        ends_at="2026-04-11T16:00:00",
        end_timezone="Asia/Tokyo",
    )
    add("Check in", "2026-04-11T15:00:00", "Asia/Tokyo")

    days = client.get(f"{url}/itinerary", headers=sun).json()["days"]
    assert [(e["item"]["title"], e["phase"]) for e in days[1]["items"]] == [
        ("Packing", None),
        ("Tokyo breakfast", None),
        ("Call from LA", None),
        ("Lunch", None),
        # The flight leaves on day 2, sorted by its 13:00 departure clock.
        ("Overnight to Tokyo", "departure"),
    ]
    # ...and lands on day 3, sorted by its 16:00 arrival clock, after check-in.
    assert [(e["item"]["title"], e["phase"]) for e in days[2]["items"]] == [
        ("Check in", None),
        ("Overnight to Tokyo", "arrival"),
    ]


def test_a_check_out_comes_first_among_entries_at_the_same_time(client, make_user, make_trip):
    """You leave the hotel before whatever else is at that time."""
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}"

    def add(**payload):
        assert client.post(f"{url}/items", json=payload, headers=sun).status_code == 201

    # Made before the stay, and several of them, so item ids can't be what
    # puts the check-out first.
    for title in ("Taxi to the station", "Luggage forwarding", "Coffee"):
        add(kind="activity", title=title, starts_at="2026-04-12T11:00:00")
    add(
        kind="transit", title="Train to Kyoto", starts_at="2026-04-12T11:00:00",
        start_timezone="Asia/Tokyo", ends_at="2026-04-12T13:15:00", end_timezone="Asia/Tokyo",
    )
    add(
        kind="lodging", title="Hotel Tokyo", starts_at="2026-04-10T15:00:00",
        start_timezone="Asia/Tokyo", ends_at="2026-04-12T11:00:00", end_timezone="Asia/Tokyo",
    )

    days = {d["date"]: d for d in client.get(f"{url}/itinerary", headers=sun).json()["days"]}
    entries = [(e["item"]["title"], e["phase"]) for e in days["2026-04-12"]["items"]]
    assert entries[0] == ("Hotel Tokyo", "check_out")
    assert len(entries) == 6  # the rest follow, still all at 11:00 (and the 13:15 arrival)


def test_itinerary_uses_place_timezones_and_keeps_out_of_range_items(
    client, make_user, admin, make_trip
):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}"
    lax = _place(client, sun, admin, name="LAX", timezone="America/Los_Angeles")
    hnd = _place(client, sun, admin, name="HND", timezone="Asia/Tokyo")

    # Sent as instants with no zones: each end takes its airport's. Leaves LA
    # on the afternoon of the 8th; lands at 22:00 UTC on the 9th, which is
    # already 07:00 on the 10th in Tokyo.
    flight = client.post(
        f"{url}/items",
        json={
            "kind": "transit",
            "title": "Flight to Tokyo",
            "starts_at": "2026-04-08T23:00:00Z",
            "ends_at": "2026-04-09T22:00:00Z",
            "place_id": lax["id"],
            "end_place_id": hnd["id"],
        },
        headers=sun,
    ).json()
    assert flight["starts_at"] == "2026-04-08T16:00:00"
    assert flight["start_timezone"] == "America/Los_Angeles"
    assert flight["ends_at"] == "2026-04-10T07:00:00"
    assert flight["end_timezone"] == "Asia/Tokyo"
    assert flight["ends_at_utc"] == "2026-04-09T22:00:00Z"
    client.post(
        f"{url}/items",
        json={
            "kind": "activity",
            "title": "Breakfast",
            "starts_at": "2026-04-10T06:00:00",
            "start_timezone": "Asia/Tokyo",
        },
        headers=sun,
    )

    days = client.get(f"{url}/itinerary", headers=sun).json()["days"]
    assert days[0]["date"] == "2026-04-08"
    assert days[0]["day_number"] == 0
    assert [(e["item"]["title"], e["phase"]) for e in days[0]["items"]] == [
        ("Flight to Tokyo", "departure")
    ]
    # The same item shows again on its arrival day as a separate arrival entry,
    # in the destination's zone, sorted by when it lands rather than when it took off.
    assert days[1]["items"] == []
    assert [(e["item"]["title"], e["phase"]) for e in days[2]["items"]] == [
        ("Breakfast", None),
        ("Flight to Tokyo", "arrival"),
    ]
    assert days[2]["items"][1]["item"]["id"] == flight["id"]
    assert len(days) == 8


def test_multi_leg_transit_shows_layovers(client, make_user, admin, make_trip):
    """A flight with a stop is one booking of ordered legs; the itinerary shows
    a departure, a server-made layover at the airport in between, and an arrival."""
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}"
    lax = _place(client, sun, admin, name="LAX", timezone="America/Los_Angeles")
    hnd = _place(client, sun, admin, name="HND", timezone="Asia/Tokyo")
    itm = _place(client, sun, admin, name="ITM", timezone="Asia/Tokyo")

    created = client.post(
        f"{url}/items",
        json={
            "kind": "transit",
            "title": "Home to Osaka",
            "segments": [
                {
                    "starts_at": "2026-04-08T23:00:00",
                    "place_id": lax["id"],
                    "ends_at": "2026-04-10T05:00:00",
                    "end_place_id": hnd["id"],
                    "carrier": "ANA",
                    "flight_number": "NH105",
                },
                {
                    "starts_at": "2026-04-10T09:00:00",
                    "place_id": hnd["id"],
                    "ends_at": "2026-04-10T10:30:00",
                    "end_place_id": itm["id"],
                },
            ],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    flight = created.json()

    # Top-level fields can't be set alongside segments.
    assert created.json()["segments"][0]["carrier"] == "ANA"
    # The booking's own span is the first leg's departure and the last leg's arrival.
    assert (flight["starts_at"], flight["start_timezone"]) == ("2026-04-08T23:00:00", "America/Los_Angeles")
    assert (flight["ends_at"], flight["end_timezone"]) == ("2026-04-10T10:30:00", "Asia/Tokyo")
    assert flight["place"]["name"] == "LAX"
    assert flight["end_place"]["name"] == "ITM"
    assert [leg["position"] for leg in flight["segments"]] == [0, 1]

    days = {day["date"]: day for day in client.get(f"{url}/itinerary", headers={**sun, **V2}).json()["days"]}
    assert [(e["phase"], e.get("layover_place")) for e in days["2026-04-08"]["items"]] == [
        ("departure", None)
    ]
    # Lands at HND 05:00, leaves 09:00: a 4-hour layover, then the second leg
    # departs and arrives at 10:30.
    layover, second_departure, arrival = days["2026-04-10"]["items"]
    assert layover["phase"] == "layover"
    assert second_departure["phase"] == "departure"
    # Each transit entry names its leg: the departing leg, the inbound leg at the
    # stop, the last leg on arrival.
    first_leg, second_leg = (leg["id"] for leg in flight["segments"])
    assert days["2026-04-08"]["items"][0]["segment_id"] == first_leg
    assert layover["segment_id"] == first_leg
    assert second_departure["segment_id"] == second_leg
    assert arrival["segment_id"] == second_leg
    assert layover["layover_place"]["name"] == "HND"
    assert layover["layover_minutes"] == 240
    # The layover zone comes from the matching segment zones (land + take off at HND).
    assert layover["layover_timezone"] == "Asia/Tokyo"
    assert arrival["phase"] == "arrival"
    assert layover["item"]["id"] == arrival["item"]["id"] == flight["id"]

    # Replacing the legs re-derives the span and the layovers.
    patched = client.patch(
        f"{url}/items/{flight['id']}",
        json={
            "segments": [
                {"starts_at": "2026-04-08T22:00:00", "place_id": lax["id"],
                 "ends_at": "2026-04-10T10:30:00", "end_place_id": itm["id"]},
            ]
        },
        headers=sun,
    )
    assert patched.status_code == 200, patched.text
    assert len(patched.json()["segments"]) == 1
    assert patched.json()["starts_at"] == "2026-04-08T22:00:00"
    again = {d["date"]: d for d in client.get(f"{url}/itinerary", headers={**sun, **V2}).json()["days"]}
    assert [e["phase"] for e in again["2026-04-10"]["items"]] == ["arrival"]  # no layover now


def test_each_leg_departs_on_its_own_local_day(client, make_user, admin, make_trip):
    """Every leg gets a departure entry, filed under the date it leaves in its own
    start zone: a layover that runs past midnight puts the next leg on the next day."""
    sun = make_user("sun")
    url = f"/trips/{make_trip(sun)['id']}"
    created = client.post(
        f"{url}/items",
        json={
            "kind": "transit", "title": "JFK to Bangkok via Dubai",
            "segments": [
                {"starts_at": "2026-04-08T10:40:00", "start_timezone": "America/New_York",
                 "ends_at": "2026-04-09T22:10:00", "end_timezone": "Asia/Dubai"},
                {"starts_at": "2026-04-10T01:30:00", "start_timezone": "Asia/Dubai",
                 "ends_at": "2026-04-10T10:40:00", "end_timezone": "Asia/Bangkok"},
            ],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    first_leg, second_leg = (leg["id"] for leg in created.json()["segments"])
    days = {d["date"]: d for d in client.get(f"{url}/itinerary", headers={**sun, **V2}).json()["days"]}

    def timeline(date):
        return [(e["phase"], e["segment_id"]) for e in days[date]["items"]]

    assert timeline("2026-04-08") == [("departure", first_leg)]
    assert timeline("2026-04-09") == [("layover", first_leg)]
    assert days["2026-04-09"]["items"][0]["layover_minutes"] == 200
    assert timeline("2026-04-10") == [("departure", second_leg), ("arrival", second_leg)]


def test_apps_pinned_before_per_leg_departures_keep_one(client, make_user, admin, make_trip):
    """Apps that send no X-Wravel-API-Version (released before it existed), or a
    date before 2026-12-07, get the shape they were built for: only the first
    leg's departure, and no segment_id. A date on or after it gets one departure
    per leg."""
    sun = make_user("sun")
    url = f"/trips/{make_trip(sun)['id']}"
    created = client.post(
        f"{url}/items",
        json={
            "kind": "transit", "title": "JFK to Bangkok via Dubai",
            "segments": [
                {"starts_at": "2026-04-08T10:40:00", "start_timezone": "America/New_York",
                 "ends_at": "2026-04-09T08:10:00", "end_timezone": "Asia/Dubai"},
                {"starts_at": "2026-04-09T09:30:00", "start_timezone": "Asia/Dubai",
                 "ends_at": "2026-04-09T18:40:00", "end_timezone": "Asia/Bangkok"},
            ],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text

    def timeline(version=None):
        headers = sun if version is None else {**sun, "X-Wravel-API-Version": version}
        days = client.get(f"{url}/itinerary", headers=headers).json()["days"]
        return [(e["phase"], e["segment_id"]) for d in days for e in d["items"]]

    original = [("departure", None), ("layover", None), ("arrival", None)]
    assert timeline() == original
    assert timeline("2026-12-06") == original
    first_leg, second_leg = (leg["id"] for leg in created.json()["segments"])
    per_leg = [("departure", first_leg), ("layover", first_leg),
               ("departure", second_leg), ("arrival", second_leg)]
    assert timeline("2026-12-07") == per_leg
    assert timeline("2027-03-01") == per_leg  # a later pin keeps every earlier change
    # Anything but a real YYYY-MM-DD date is refused.
    for bad in ("2", "20261207", "2026-13-01", "2026-12-07T00:00:00"):
        response = client.get(f"{url}/itinerary", headers={**sun, "X-Wravel-API-Version": bad})
        assert response.status_code == 422, bad


def test_single_leg_transit_names_its_leg(client, make_user, admin, make_trip):
    sun = make_user("sun")
    url = f"/trips/{make_trip(sun)['id']}"
    flight = client.post(
        f"{url}/items",
        json={"kind": "transit", "title": "Hop",
              "segments": [{"starts_at": "2026-04-10T07:00:00", "start_timezone": "Asia/Tokyo",
                            "ends_at": "2026-04-10T08:30:00", "end_timezone": "Asia/Tokyo"}]},
        headers=sun,
    ).json()
    leg = flight["segments"][0]["id"]
    activity = client.post(
        f"{url}/items",
        json={"kind": "activity", "title": "Lunch", "starts_at": "2026-04-10T12:00:00",
              "start_timezone": "Asia/Tokyo"},
        headers=sun,
    )
    assert activity.status_code == 201, activity.text
    day = next(d for d in client.get(f"{url}/itinerary", headers={**sun, **V2}).json()["days"]
               if d["date"] == "2026-04-10")
    assert [(e["phase"], e["segment_id"]) for e in day["items"]] == [
        ("departure", leg), ("arrival", leg), (None, None)
    ]


def test_layover_timezone_comes_from_segments_without_places(client, make_user, admin, make_trip):
    """Even with no resolved place at the stop (the mail/image-import case), the
    layover carries its zone when the arriving and departing legs agree on it."""
    sun = make_user("sun")
    url = f"/trips/{make_trip(sun)['id']}"
    created = client.post(
        f"{url}/items",
        json={
            "kind": "transit", "title": "LAX to Osaka via Tokyo",
            "segments": [
                {"starts_at": "2026-04-10T07:00:00", "start_timezone": "America/Los_Angeles",
                 "ends_at": "2026-04-11T11:00:00", "end_timezone": "Asia/Tokyo"},
                {"starts_at": "2026-04-11T14:00:00", "start_timezone": "Asia/Tokyo",
                 "ends_at": "2026-04-11T15:30:00", "end_timezone": "Asia/Tokyo"},
            ],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    days = {d["date"]: d for d in client.get(f"{url}/itinerary", headers=sun).json()["days"]}
    layover = next(e for d in days.values() for e in d["items"] if e["phase"] == "layover")
    assert layover["layover_place"] is None             # nothing resolved at the stop
    assert layover["layover_timezone"] == "Asia/Tokyo"  # ...the zone still comes through


def test_layover_timezone_null_when_legs_disagree(client, make_user, admin, make_trip):
    """If the arriving end zone and the next departure zone don't match, we don't
    guess — the layover zone is null."""
    sun = make_user("sun")
    url = f"/trips/{make_trip(sun)['id']}"
    created = client.post(
        f"{url}/items",
        json={
            "kind": "transit", "title": "Mismatched zones",
            "segments": [
                {"starts_at": "2026-04-10T07:00:00", "start_timezone": "America/Los_Angeles",
                 "ends_at": "2026-04-11T11:00:00", "end_timezone": "Asia/Tokyo"},
                {"starts_at": "2026-04-11T14:00:00", "start_timezone": "Asia/Seoul",
                 "ends_at": "2026-04-11T15:30:00", "end_timezone": "Asia/Seoul"},
            ],
        },
        headers=sun,
    )
    assert created.status_code == 201, created.text
    days = {d["date"]: d for d in client.get(f"{url}/itinerary", headers=sun).json()["days"]}
    layover = next(e for d in days.values() for e in d["items"] if e["phase"] == "layover")
    assert layover["layover_timezone"] is None


def test_transit_segment_validation(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    leg = {"starts_at": "2026-04-10T09:00:00", "start_timezone": "Asia/Tokyo"}

    def post(**item):
        return client.post(url, json={"title": "x", **item}, headers=sun)

    # Only transit carries segments.
    assert post(kind="activity", segments=[leg]).status_code == 422
    # Transit needs at least one leg.
    assert post(kind="transit", segments=[]).status_code == 422
    # Can't set the span on both the item and its segments.
    assert post(kind="transit", starts_at="2026-04-10T08:00:00", segments=[leg]).status_code == 422
    # Legs must run forward: the second may not leave before the first lands.
    backwards = post(
        kind="transit",
        segments=[
            {"starts_at": "2026-04-10T09:00:00", "ends_at": "2026-04-10T15:00:00",
             "start_timezone": "Asia/Tokyo", "end_timezone": "Asia/Tokyo"},
            {"starts_at": "2026-04-10T12:00:00", "ends_at": "2026-04-10T13:00:00",
             "start_timezone": "Asia/Tokyo", "end_timezone": "Asia/Tokyo"},
        ],
    )
    assert backwards.status_code == 422

    # A two-leg booking can't be reshaped through the item's own ends.
    flight = post(
        kind="transit",
        segments=[
            {"starts_at": "2026-04-10T09:00:00", "ends_at": "2026-04-10T11:00:00",
             "start_timezone": "Asia/Tokyo", "end_timezone": "Asia/Tokyo"},
            {"starts_at": "2026-04-10T13:00:00", "ends_at": "2026-04-10T15:00:00",
             "start_timezone": "Asia/Tokyo", "end_timezone": "Asia/Tokyo"},
        ],
    ).json()
    moved = client.patch(f"{url}/{flight['id']}", json={"starts_at": "2026-04-10T08:00:00"}, headers=sun)
    assert moved.status_code == 422


def test_transit_mode_rolls_up_from_legs(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"

    # Uniform-mode multi-leg booking: the item summarizes to that mode; legs carry
    # their own mode, and a separately-ticketed leg keeps its own confirmation.
    flight = client.post(url, json={
        "kind": "transit", "title": "JFK to MEL",
        "confirmation_number": "HPY28W",
        "segments": [
            {"starts_at": "2026-11-10T16:25:00", "start_timezone": "America/New_York",
             "ends_at": "2026-11-10T19:41:00", "end_timezone": "America/Los_Angeles",
             "transit_mode": "flight", "carrier": "Delta", "flight_number": "DL771"},
            {"starts_at": "2026-11-10T20:55:00", "start_timezone": "America/Los_Angeles",
             "ends_at": "2026-11-12T08:00:00", "end_timezone": "Australia/Melbourne",
             "transit_mode": "flight", "carrier": "Delta", "flight_number": "DL11",
             "confirmation_number": "LEG2REF"},
        ],
    }, headers=sun)
    assert flight.status_code == 201, flight.text
    flight = flight.json()
    assert flight["transit_mode"] == "flight"            # rolled up from the legs
    assert flight["confirmation_number"] == "HPY28W"      # booking-level stays on the item
    assert [leg["transit_mode"] for leg in flight["segments"]] == ["flight", "flight"]
    assert flight["segments"][0]["confirmation_number"] is None
    assert flight["segments"][1]["confirmation_number"] == "LEG2REF"

    # Genuinely mixed booking → the item summarizes as "mixed".
    mixed = client.post(url, json={
        "kind": "transit", "title": "Ferry then bus",
        "segments": [
            {"starts_at": "2026-05-01T09:00:00", "start_timezone": "Europe/Athens",
             "ends_at": "2026-05-01T11:00:00", "end_timezone": "Europe/Athens", "transit_mode": "ferry"},
            {"starts_at": "2026-05-01T11:30:00", "start_timezone": "Europe/Athens",
             "ends_at": "2026-05-01T12:30:00", "end_timezone": "Europe/Athens", "transit_mode": "bus"},
        ],
    }, headers=sun).json()
    assert mixed["transit_mode"] == "mixed"
    assert [leg["transit_mode"] for leg in mixed["segments"]] == ["ferry", "bus"]

    # Plain hop: item-level mode is allowed and is copied onto the lone leg.
    hop = client.post(url, json={
        "kind": "transit", "title": "Train to Kyoto", "transit_mode": "train",
        "starts_at": "2026-04-12T10:00:00", "start_timezone": "Asia/Tokyo",
        "ends_at": "2026-04-12T12:30:00", "end_timezone": "Asia/Tokyo",
    }, headers=sun).json()
    assert hop["transit_mode"] == "train"
    assert hop["segments"][0]["transit_mode"] == "train"


def test_transit_mode_validation(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"

    def post(**item):
        return client.post(url, json={"title": "x", **item}, headers=sun)

    # Mode only on transit items.
    assert post(kind="activity", starts_at="2026-04-10T09:00:00",
                start_timezone="Asia/Tokyo", transit_mode="flight").status_code == 422
    # 'mixed' is derived from the legs, never sent directly.
    assert post(kind="transit", starts_at="2026-04-10T09:00:00",
                start_timezone="Asia/Tokyo", transit_mode="mixed").status_code == 422
    # Item-level mode can't be set alongside segments (it's derived from them).
    assert post(kind="transit", transit_mode="flight",
                segments=[{"starts_at": "2026-04-10T09:00:00", "start_timezone": "Asia/Tokyo"}]
                ).status_code == 422
    # A leg can't be 'mixed'.
    assert post(kind="transit",
                segments=[{"starts_at": "2026-04-10T09:00:00", "start_timezone": "Asia/Tokyo",
                           "transit_mode": "mixed"}]).status_code == 422


def test_deleting_an_item_cascades_its_segments_and_rsvps(
    client, make_user, admin, make_trip, add_member, session
):
    """Deleting an item must take its child rows with it — the transit legs and
    the RSVPs — not just the item row. Guards the ON DELETE CASCADE / delete-orphan
    on trip_item_transit_segments and trip_item_participants."""
    sun, sean = make_user("sun"), make_user("sean")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    sean_id = add_member(trip["id"], sun, sean)["id"]

    # A plain transit hop auto-builds a single leg from its own ends; the
    # creator is its participant and owner, and Sean is added to it and answers.
    item = client.post(
        url,
        json={
            "kind": "transit",
            "title": "Airport shuttle",
            "starts_at": "2026-04-10T09:00:00",
            "start_timezone": "Asia/Tokyo",
        },
        headers=sun,
    ).json()
    item_id = uuid.UUID(item["id"])
    on_it = [item["participants"][0]["member"]["id"], sean_id]
    client.patch(
        f"{url}/{item['id']}",
        json={"participants": [{"member_id": member_id} for member_id in on_it]},
        headers=sun,
    )
    client.put(f"{url}/{item['id']}/rsvp", json={"status": "going"}, headers=sean)

    def _count(model, column) -> int:
        session.expire_all()  # see the app's committed rows, not a stale identity map
        return session.scalar(select(func.count()).select_from(model).where(column == item_id))

    assert _count(TripItemTransitSegment, TripItemTransitSegment.trip_item_id) == 1
    assert _count(TripItemParticipant, TripItemParticipant.item_id) == 2

    assert client.delete(f"{url}/{item['id']}", headers=sun).status_code == 204

    assert _count(TripItemTransitSegment, TripItemTransitSegment.trip_item_id) == 0
    assert _count(TripItemParticipant, TripItemParticipant.item_id) == 0


def test_an_item_goes_by_its_title_or_its_place(client, make_user, admin, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    ramen = _place(client, sun, admin, name="Ichiran Shibuya", timezone="Asia/Tokyo")
    narita = _place(client, sun, admin, name="Narita", timezone="Asia/Tokyo")
    itami = _place(client, sun, admin, name="Itami", timezone="Asia/Tokyo")
    when = {"starts_at": "2026-04-10T19:00:00"}

    # Neither: nothing to call it.
    missing = client.post(url, json={"kind": "activity", **when}, headers=sun)
    assert missing.status_code == 422
    assert missing.json()["detail"] == "an item needs a title or a place"

    # A place alone will do; the title stays null.
    untitled = client.post(
        url, json={"kind": "activity", "place_id": ramen["id"], **when}, headers=sun
    )
    assert untitled.status_code == 201, untitled.text
    item = untitled.json()
    assert (item["title"], item["display_title"]) == (None, "Ichiran Shibuya")

    # A segmented transit's place is its first leg's.
    flight = client.post(
        url,
        json={
            "kind": "transit",
            "segments": [{"starts_at": "2026-04-11T09:00:00", "place_id": narita["id"],
                          "end_place_id": itami["id"]}],
        },
        headers=sun,
    )
    assert flight.status_code == 201, flight.text
    assert flight.json()["title"] is None
    assert flight.json()["place"]["name"] == "Narita"
    unplaced_legs = client.post(
        url, json={"kind": "transit", "segments": [{"starts_at": "2026-04-11T09:00:00"}]},
        headers=sun,
    )
    assert unplaced_legs.status_code == 422

    # An untitled item can't lose its place; a titled one can drop its title only
    # while it has a place.
    item_url = f"{url}/{item['id']}"
    assert client.patch(item_url, json={"place_id": None}, headers=sun).status_code == 422
    named = client.patch(item_url, json={"title": "Ramen"}, headers=sun)
    assert (named.json()["title"], named.json()["display_title"]) == ("Ramen", "Ramen")
    unplaced = client.patch(item_url, json={"place_id": None}, headers=sun)
    assert unplaced.status_code == 200, unplaced.text
    assert client.patch(item_url, json={"title": None}, headers=sun).status_code == 422
    dropped = client.patch(item_url, json={"title": None, "place_id": ramen["id"]}, headers=sun)
    assert dropped.status_code == 200, dropped.text
    assert (dropped.json()["title"], dropped.json()["display_title"]) == (None, "Ichiran Shibuya")


def test_lodging_details_round_trip(client, make_user, admin, make_trip, session):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    stay = {
        "kind": "lodging",
        "title": "Hotel",
        "starts_at": "2026-04-10T15:00:00",
        "start_timezone": "Asia/Tokyo",
        "ends_at": "2026-04-12T11:00:00",
        "lodging": {
            "property_type": "hotel",
            "phone": "+81 3-0000-0000",
            # Aware: converted into the stay's zone (06:00Z is 15:00 in Tokyo).
            "free_cancellation_until": "2026-04-08T06:00:00Z",
        },
    }
    stay["confirmation_number"] = "PH-55120"
    stay["booking_number"] = "JTB-778201"
    created = client.post(url, json=stay, headers=sun)
    assert created.status_code == 201, created.text
    item = created.json()
    assert (item["confirmation_number"], item["booking_number"]) == ("PH-55120", "JTB-778201")
    assert item["lodging"] == {
        "property_type": "hotel",
        "phone": "+81 3-0000-0000",
        "free_cancellation_until": "2026-04-08T15:00:00",
    }
    item_url = f"{url}/{item['id']}"
    assert client.get(item_url, headers=sun).json()["lodging"] == item["lodging"]

    # Other edits leave the details alone.
    renamed = client.patch(item_url, json={"title": "The Hotel"}, headers=sun).json()
    assert renamed["lodging"] == item["lodging"]

    # Sending details replaces them whole; fields left out are cleared.
    replaced = client.patch(item_url, json={"lodging": {"phone": "+81 3-1111-1111"}}, headers=sun)
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["lodging"] == {
        "property_type": None,
        "phone": "+81 3-1111-1111",
        "free_cancellation_until": None,
    }

    # null drops them.
    cleared = client.patch(item_url, json={"lodging": None}, headers=sun).json()
    assert cleared["lodging"] is None

    # Back again, then turning the stay into an activity drops them too.
    client.patch(item_url, json={"lodging": {"property_type": "hostel"}}, headers=sun)
    moved = client.patch(item_url, json={"kind": "activity"}, headers=sun).json()
    assert moved["lodging"] is None
    session.expire_all()
    assert session.get(TripItemLodging, uuid.UUID(item["id"])) is None


def test_lodging_details_validation(client, make_user, admin, make_trip, session):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    base = {"title": "x", "starts_at": "2026-04-10T15:00:00", "ends_at": "2026-04-11T11:00:00"}

    # Only stays have them.
    assert client.post(
        url, json={**base, "kind": "activity", "lodging": {"property_type": "hotel"}}, headers=sun
    ).status_code == 422
    activity = client.post(url, json={**base, "kind": "activity"}, headers=sun).json()
    assert client.patch(
        f"{url}/{activity['id']}", json={"lodging": {"property_type": "hotel"}}, headers=sun
    ).status_code == 422
    # ...but becoming a stay and gaining them in one edit is fine.
    became = client.patch(
        f"{url}/{activity['id']}",
        json={"kind": "lodging", "lodging": {"property_type": "hotel"}},
        headers=sun,
    )
    assert became.status_code == 200 and became.json()["lodging"]["property_type"] == "hotel"

    # Room types and guests live on the rooms now, not the stay.
    for bad in ({"guests": 2}, {"room_type": "King"}, {"property_type": "castle"}, {"nope": 1}):
        assert client.post(
            url, json={**base, "kind": "lodging", "lodging": bad}, headers=sun
        ).status_code == 422, bad

    # An aware deadline on a floating stay has no zone to be read in.
    floating = client.post(
        url,
        json={**base, "kind": "lodging", "lodging": {"free_cancellation_until": "2026-04-08T06:00:00Z"}},
        headers=sun,
    )
    assert floating.status_code == 422

    # Deleting the stay takes its details with it.
    stay = client.post(
        url, json={**base, "kind": "lodging", "lodging": {"phone": "+1 555"}}, headers=sun
    ).json()
    assert client.delete(f"{url}/{stay['id']}", headers=sun).status_code == 204
    session.expire_all()
    assert session.get(TripItemLodging, uuid.UUID(stay["id"])) is None


def test_a_stay_checks_out_on_a_later_date(client, make_user, make_trip, session):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/items"
    stay = {"kind": "lodging", "title": "Hotel", "starts_at": "2026-04-10T15:00:00"}

    # A check-out is required.
    response = client.post(url, json=stay, headers=sun)
    assert response.status_code == 422 and "needs a check-out" in response.text
    # Same day, even later that day: invalid.
    response = client.post(url, json={**stay, "ends_at": "2026-04-10T23:00:00"}, headers=sun)
    assert response.status_code == 422 and "later date" in response.text
    # Earlier is already refused as out of order.
    for ends_at in ("2026-04-10T11:00:00", "2026-04-09T11:00:00"):
        assert client.post(url, json={**stay, "ends_at": ends_at}, headers=sun).status_code == 422
    # The next day, whatever the time: fine — one night.
    item = client.post(url, json={**stay, "ends_at": "2026-04-11T09:00:00"}, headers=sun)
    assert item.status_code == 201, item.text
    item = item.json()

    # Edits are held to it too: no dropping the check-out, no same-day one,
    # and no turning a same-day or open-ended item into a stay.
    assert client.patch(
        f"{url}/{item['id']}", json={"ends_at": None}, headers=sun
    ).status_code == 422
    assert client.patch(
        f"{url}/{item['id']}", json={"ends_at": "2026-04-10T18:00:00"}, headers=sun
    ).status_code == 422
    open_ended = client.post(
        url, json={"kind": "activity", "title": "Spa", "starts_at": "2026-04-10T15:00:00"},
        headers=sun,
    ).json()
    assert client.patch(
        f"{url}/{open_ended['id']}", json={"kind": "lodging"}, headers=sun
    ).status_code == 422
    activity = client.post(
        url,
        json={"kind": "activity", "title": "Spa", "starts_at": "2026-04-10T15:00:00",
              "ends_at": "2026-04-10T18:00:00"},
        headers=sun,
    ).json()
    assert client.patch(
        f"{url}/{activity['id']}", json={"kind": "lodging"}, headers=sun
    ).status_code == 422

    # And the database itself refuses either.
    for change in ("ends_at = starts_at + interval '1 hour'", "ends_at = NULL, end_timezone = NULL"):
        nested = session.begin_nested()
        with pytest.raises(IntegrityError):
            session.execute(
                text(f"UPDATE trip_items SET {change} WHERE id = :id"), {"id": item["id"]}
            )
        nested.rollback()
