"""Who an item is for (its participants) and what everyone else sees of it
(its visibility: private, open or closed)."""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import TripItemOwner

FIRST_AT = datetime(2026, 4, 10, 9, 0)  # floating wall time; the wedding needs no zone


def _titles(client, url, headers):
    response = client.get(f"{url}/items", headers=headers)
    assert response.status_code == 200, response.text
    return [item["title"] for item in response.json()]


def _rsvps(item: dict) -> dict[str, str | None]:
    return {p["member"]["email"]: p["status"] for p in item["participants"]}


def _place(client, headers, admin, name):
    stub = client.post("/places", json={"google_place_id": f"g-{name}"}, headers=headers)
    assert stub.status_code == 201, stub.text
    return client.patch(
        f"/admin/places/{stub.json()['id']}", json={"name": name}, headers=admin
    ).json()


@pytest.fixture
def wedding(client, make_user, admin, make_trip):
    """Sun organizes; Sean and Amy are on the trip, and Grandma has no account."""
    sun, sean, amy = make_user("sun"), make_user("sean"), make_user("amy")
    trip = make_trip(
        sun,
        title="Wedding",
        members=[{"email": sean.email}, {"email": amy.email}, {"email": "grandma@example.com"}],
    )
    url = f"/trips/{trip['id']}"
    ids = {m["email"].split("@")[0]: m["id"] for m in trip["members"]}
    clock = iter(range(1, 100))

    def add(headers, participants=None, **fields):
        """Each item starts an hour after the previous one, so lists come back in
        creation order. `participants` names members, e.g. ["sun", "grandma"]."""
        starts_at = (FIRST_AT + timedelta(hours=next(clock))).isoformat()
        payload = {"kind": "activity", **fields}
        if "segments" not in fields:  # a multi-leg transit takes its times from its legs
            payload["starts_at"] = starts_at
        if participants is not None:
            payload["participants"] = [{"member_id": ids[name]} for name in participants]
        response = client.post(f"{url}/items", json=payload, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    return {"url": url, "sun": sun, "sean": sean, "amy": amy, "ids": ids, "add": add}


def test_items_are_for_their_listed_participants(client, wedding):
    url, sun, sean, add = (wedding[k] for k in ("url", "sun", "sean", "add"))

    # Left out, it's just for whoever added it.
    mine = add(sean, title="Call home")
    assert _rsvps(mine) == {"sean@example.com": None}

    # Nobody is implied: a whole-trip item lists everyone, Grandma included.
    everyone = add(sun, participants=["sun", "sean", "amy", "grandma"], title="Ceremony")
    assert set(_rsvps(everyone)) == {
        "sun@example.com",
        "sean@example.com",
        "amy@example.com",
        "grandma@example.com",
    }

    # The creator needn't be on it.
    for_grandma = add(sun, participants=["grandma"], title="Grandma's taxi")
    assert _rsvps(for_grandma) == {"grandma@example.com": None}

    # Any member can add and edit items, for anyone, for now.
    edited = client.patch(
        f"{url}/items/{everyone['id']}", json={"title": "Ceremony (moved)"}, headers=sean
    )
    assert edited.status_code == 200
    assert client.delete(f"{url}/items/{for_grandma['id']}", headers=sean).status_code == 204


def test_private_items_are_only_for_participants(client, wedding):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    secret = add(sean, participants=["sean", "amy"], title="Ring shopping", visibility="private")
    # Even its creator loses sight of it if they aren't on it.
    add(sun, participants=["grandma"], title="Grandma's surprise", visibility="private")

    assert _titles(client, url, sean) == ["Ring shopping"]
    assert _titles(client, url, amy) == ["Ring shopping"]
    assert _titles(client, url, sun) == []
    assert client.get(f"{url}/items/{secret['id']}", headers=sun).status_code == 404
    assert client.patch(
        f"{url}/items/{secret['id']}", json={"title": "x"}, headers=sun
    ).status_code == 404
    itinerary = client.get(f"{url}/itinerary", headers=sun).json()
    assert all(not day["items"] for day in itinerary["days"])


def test_open_items_show_everything_to_everyone(client, wedding):
    url, sun, amy, add = (wedding[k] for k in ("url", "sun", "amy", "add"))
    add(sun, participants=["sun"], title="Spa", notes="Ask for Yuki", confirmation_number="X1")

    [spa] = client.get(f"{url}/items", headers=amy).json()
    assert spa["redacted"] is False
    assert (spa["notes"], spa["confirmation_number"]) == ("Ask for Yuki", "X1")
    assert _rsvps(spa) == {"sun@example.com": None}


def test_closed_items_show_only_what_and_when_to_non_participants(client, wedding, admin):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    restaurant = _place(client, sun, admin, "Sukiyabashi")
    dinner = add(
        sean,
        participants=["sean"],
        title="Anniversary dinner",
        visibility="closed",
        notes="Table 4",
        confirmation_number="R123",
        tags=["date"],
        place_id=restaurant["id"],
    )

    # Its participant sees it all.
    assert dinner["redacted"] is False
    assert dinner["notes"] == "Table 4"

    # Everyone else sees that something is on, and when.
    [seen] = client.get(f"{url}/items", headers=amy).json()
    assert seen["redacted"] is True
    assert (seen["kind"], seen["title"], seen["visibility"]) == (
        "activity", "Anniversary dinner", "closed"
    )
    assert seen["starts_at"] == dinner["starts_at"]
    hidden = ("notes", "confirmation_number", "image_url", "place", "end_place")
    assert all(seen[field] is None for field in hidden)
    assert seen["tags"] == seen["participants"] == []
    assert seen["created_by"] is None
    assert client.get(f"{url}/items/{dinner['id']}", headers=amy).json() == seen

    # The itinerary hides the same things: no places to refresh.
    itinerary = client.get(f"{url}/itinerary", headers=amy).json()
    [entry] = [e for day in itinerary["days"] for e in day["items"]]
    assert entry["item"]["redacted"] is True
    assert itinerary["stale_place_ids"] == []
    theirs = client.get(f"{url}/itinerary", headers=sean).json()
    assert theirs["stale_place_ids"] == [restaurant["id"]]

    # Adding someone as a participant opens it up to them.
    client.patch(
        f"{url}/items/{dinner['id']}",
        json={"participants": [{"member_id": wedding["ids"][n]} for n in ("sean", "amy")]},
        headers=sean,
    )
    assert client.get(f"{url}/items/{dinner['id']}", headers=amy).json()["notes"] == "Table 4"


def test_closed_transit_shows_in_full_to_everyone(client, wedding, admin):
    """Closed doesn't hide a transit booking: whoever manages it for the group
    needs its legs, times and places to fix it."""
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    tokyo, seoul = _place(client, sun, admin, "Haneda"), _place(client, sun, admin, "Incheon")
    flight = add(
        sean,
        participants=["sean"],
        kind="transit",
        title="Flight home",
        visibility="closed",
        notes="Seat 12A",
        confirmation_number="PNR123",
        segments=[
            {"starts_at": "2026-04-16T10:00:00", "ends_at": "2026-04-16T12:30:00",
             "place_id": tokyo["id"], "end_place_id": seoul["id"],
             "carrier": "KE", "flight_number": "KE2102", "transit_mode": "flight"},
            {"starts_at": "2026-04-16T15:00:00", "ends_at": "2026-04-16T23:00:00",
             "place_id": seoul["id"], "carrier": "KE", "flight_number": "KE17",
             "transit_mode": "flight"},
        ],
    )

    for headers in (amy, sun):  # a member and an organizer, neither on it
        [seen] = client.get(f"{url}/items", headers=headers).json()
        assert seen["redacted"] is False
        assert (seen["notes"], seen["confirmation_number"]) == ("Seat 12A", "PNR123")
        assert seen["place"]["name"] == "Haneda"
        assert [leg["flight_number"] for leg in seen["segments"]] == ["KE2102", "KE17"]
        assert seen == client.get(f"{url}/items/{flight['id']}", headers=headers).json()

    # ...and so does the itinerary: every leg, its layover, and its places.
    v2 = {"X-Wravel-API-Version": "2026-12-07"}
    itinerary = client.get(f"{url}/itinerary", headers={**amy, **v2}).json()
    entries = [e for day in itinerary["days"] for e in day["items"]]
    assert [e["phase"] for e in entries] == ["departure", "layover", "departure", "arrival"]
    assert all(e["segment_id"] is not None for e in entries)
    assert set(itinerary["stale_place_ids"]) == {tokyo["id"], seoul["id"]}

    # Anyone on the trip can fix it.
    fixed = client.patch(
        f"{url}/items/{flight['id']}", json={"notes": "Seat 14C"}, headers=amy
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["notes"] == "Seat 14C"


def test_answering_is_no_way_onto_a_closed_item(client, wedding):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    dinner = add(
        sean, participants=["sean", "amy"], title="Anniversary dinner", visibility="closed",
        notes="Table 4",
    )
    rsvp_url = f"{url}/items/{dinner['id']}/rsvp"

    # Sun sees that it's on, but can't answer her way into its details.
    assert client.put(rsvp_url, json={"status": "going"}, headers=sun).status_code == 403
    seen = client.get(f"{url}/items/{dinner['id']}", headers=sun).json()
    assert seen["redacted"] is True and seen["notes"] is None

    # Those on it answer as before.
    answered = client.put(rsvp_url, json={"status": "going"}, headers=amy)
    assert answered.status_code == 200, answered.text
    assert _rsvps(answered.json()) == {"sean@example.com": None, "amy@example.com": "going"}


def test_rsvps_add_you_and_clearing_keeps_you_on(client, wedding):
    url, sun, sean, add = (wedding[k] for k in ("url", "sun", "sean", "add"))
    dinner = add(sun, participants=["sun"], title="Dinner")
    rsvp_url = f"{url}/items/{dinner['id']}/rsvp"

    answered = client.put(rsvp_url, json={"status": "going"}, headers=sean)
    assert answered.status_code == 200
    assert _rsvps(answered.json()) == {"sun@example.com": None, "sean@example.com": "going"}

    assert client.delete(rsvp_url, headers=sean).status_code == 204
    after = client.get(f"{url}/items/{dinner['id']}", headers=sean).json()
    assert _rsvps(after) == {"sun@example.com": None, "sean@example.com": None}
    assert client.delete(rsvp_url, headers=sean).status_code == 404


def test_removing_a_member_takes_them_off_items(client, wedding):
    url, sun, sean, add = (wedding[k] for k in ("url", "sun", "sean", "add"))
    add(sean, participants=["sean"], title="Sean's flight")
    ceremony = add(sun, participants=["sun", "sean"], title="Ceremony")

    removed = client.delete(f"{url}/members/{wedding['ids']['sean']}", headers=sun)
    assert removed.status_code == 204

    # The items stay; he's just off them.
    assert _titles(client, url, sun) == ["Sean's flight", "Ceremony"]
    after = client.get(f"{url}/items/{ceremony['id']}", headers=sun).json()
    assert _rsvps(after) == {"sun@example.com": None}


def test_an_untitled_item_is_named_by_what_the_reader_can_see(client, wedding, admin):
    url, sun, amy, add = (wedding[k] for k in ("url", "sun", "amy", "add"))
    spa = _place(client, sun, admin, "Thermae")
    add(sun, participants=["sun"], place_id=spa["id"], visibility="closed")
    add(sun, participants=["sun"], title="Massage", place_id=spa["id"], visibility="closed")

    names = lambda items: [(i["title"], i["display_title"], bool(i["place"])) for i in items]
    # Its participant sees the place, so it goes by the place's name.
    assert names(client.get(f"{url}/items", headers=sun).json()) == [
        (None, "Thermae", True),
        ("Massage", "Massage", True),
    ]
    # Anyone else can't, so it goes by its kind; a title shows either way.
    assert names(client.get(f"{url}/items", headers=amy).json()) == [
        (None, "Activity", False),
        ("Massage", "Massage", False),
    ]


def test_closed_lodging_hides_its_stay_details(client, wedding):
    url, sun, amy, add = (wedding[k] for k in ("url", "sun", "amy", "add"))
    stay = add(
        sun,
        participants=["sun"],
        kind="lodging",
        title="Hotel",
        ends_at="2026-04-20T11:00:00",
        visibility="closed",
        booking_number="AGENCY-1",
        lodging={"phone": "+1 555 0100"},
    )
    assert stay["lodging"]["phone"] == "+1 555 0100"
    [seen] = client.get(f"{url}/items", headers=amy).json()
    assert seen["redacted"] is True and seen["lodging"] is None
    assert seen["booking_number"] is None


STAY = {"kind": "lodging", "title": "Ryokan", "ends_at": (FIRST_AT + timedelta(days=2)).isoformat()}


def test_only_activities_can_be_open(client, wedding):
    url, sun, add = (wedding[k] for k in ("url", "sun", "add"))

    # Left to itself an activity is open, a stay or a transit closed.
    assert add(sun, title="Tea ceremony")["visibility"] == "open"
    stay = add(sun, **STAY)
    flight = add(sun, kind="transit", title="Flight home")
    assert stay["visibility"] == flight["visibility"] == "closed"

    # Neither can be made open, at creation or after; private is fine.
    for fields in (STAY, {"kind": "transit", "title": "Taxi"}):
        payload = {**fields, "starts_at": FIRST_AT.isoformat(), "visibility": "open"}
        assert client.post(f"{url}/items", json=payload, headers=sun).status_code == 422
    for item in (stay, flight):
        item_url = f"{url}/items/{item['id']}"
        assert client.patch(item_url, json={"visibility": "open"}, headers=sun).status_code == 422
        hidden = client.patch(item_url, json={"visibility": "private"}, headers=sun)
        assert hidden.status_code == 200 and hidden.json()["visibility"] == "private"


def test_an_open_activity_closes_when_it_becomes_a_booking(client, wedding):
    url, sun, add = (wedding[k] for k in ("url", "sun", "add"))
    ride = add(sun, title="Ride to the venue")
    item_url = f"{url}/items/{ride['id']}"

    # Asking for both at once is refused; the kind alone takes the visibility with it.
    both = {"kind": "transit", "visibility": "open"}
    assert client.patch(item_url, json=both, headers=sun).status_code == 422
    changed = client.patch(item_url, json={"kind": "transit"}, headers=sun)
    assert changed.status_code == 200, changed.text
    assert changed.json()["visibility"] == "closed"

    # Back to an activity, it can be opened again, but isn't on its own.
    back = client.patch(item_url, json={"kind": "activity"}, headers=sun).json()
    assert back["visibility"] == "closed"
    opened = client.patch(item_url, json={"visibility": "open"}, headers=sun)
    assert opened.status_code == 200 and opened.json()["visibility"] == "open"


def test_whoever_adds_an_item_owns_it_on_it_or_not(client, wedding, session):
    sun, sean, ids, add = (wedding[k] for k in ("sun", "sean", "ids", "add"))
    own = add(sean, title="Call home")
    for_grandma = add(sun, participants=["grandma"], title="Grandma's taxi")

    def owners(item) -> list[str]:
        rows = session.scalars(
            select(TripItemOwner.member_id).where(TripItemOwner.item_id == uuid.UUID(item["id"]))
        )
        return [str(member_id) for member_id in rows]

    assert owners(own) == [ids["sean"]]
    assert owners(for_grandma) == [ids["sun"]]
