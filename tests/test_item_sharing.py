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

    # Any member can add items for anyone, and edit an open one.
    edited = client.patch(
        f"{url}/items/{everyone['id']}", json={"title": "Ceremony (moved)"}, headers=sean
    )
    assert edited.status_code == 200


def test_private_items_are_only_for_participants(client, wedding):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    secret = add(sean, participants=["sean", "amy"], title="Ring shopping", visibility="private")
    # Whoever added one owns it, and keeps sight of it without being on it.
    surprise = add(sun, participants=["grandma"], title="Grandma's surprise", visibility="private")

    assert _titles(client, url, sean) == ["Ring shopping"]
    assert _titles(client, url, amy) == ["Ring shopping"]
    assert _titles(client, url, sun) == ["Grandma's surprise"]
    # Being the organizer gets Sun nothing on someone else's.
    for call in (client.get, client.delete):
        assert call(f"{url}/items/{secret['id']}", headers=sun).status_code == 404
    assert client.patch(
        f"{url}/items/{secret['id']}", json={"title": "x"}, headers=sun
    ).status_code == 404
    itinerary = client.get(f"{url}/itinerary", headers=sun).json()
    shown = [e["item"] for day in itinerary["days"] for e in day["items"]]
    assert [item["id"] for item in shown] == [surprise["id"]]
    assert shown[0]["redacted"] is False and shown[0]["can_delete"] is True


def test_open_items_show_everything_to_everyone(client, wedding):
    url, sun, amy, add = (wedding[k] for k in ("url", "sun", "amy", "add"))
    add(sun, participants=["sun"], title="Spa", notes="Ask for Yuki", confirmation_number="X1")

    [spa] = client.get(f"{url}/items", headers=amy).json()
    assert spa["redacted"] is False
    assert (spa["notes"], spa["confirmation_number"]) == ("Ask for Yuki", "X1")
    assert _rsvps(spa) == {"sun@example.com": None}


def test_closed_items_show_only_what_when_and_who_to_non_participants(client, wedding, admin):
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

    # Everyone else sees that something is on, when, and who's going.
    [seen] = client.get(f"{url}/items", headers=amy).json()
    assert seen["redacted"] is True
    assert (seen["kind"], seen["title"], seen["visibility"]) == (
        "activity", "Anniversary dinner", "closed"
    )
    assert seen["starts_at"] == dinner["starts_at"]
    hidden = ("notes", "confirmation_number", "image_url", "place", "end_place")
    assert all(seen[field] is None for field in hidden)
    assert seen["tags"] == seen["owners"] == []
    [going] = seen["participants"]
    assert going["member"]["id"] == dinner["participants"][0]["member"]["id"]
    assert going["status"] is None and going["room_id"] is None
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


def _in_area(client, admin, place, name):
    """Put `place` in a new area called `name`."""
    area = client.post("/admin/areas", json={"name": name}, headers=admin).json()
    patched = client.patch(
        f"/admin/places/{place['id']}", json={"area_id": area["id"]}, headers=admin
    )
    assert patched.status_code == 200, patched.text
    return patched.json()


def test_closed_transit_tells_the_trip_who_leaves_and_arrives_where(client, wedding, admin):
    """The rest of the trip learns who's travelling, when, and between which
    areas: enough to meet someone, without the booking itself."""
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    tokyo, seoul, la = (_place(client, sun, admin, name) for name in ("Haneda", "Incheon", "LAX"))
    _in_area(client, admin, tokyo, "Tokyo")
    _in_area(client, admin, la, "Los Angeles")
    flight = add(
        sean,
        participants=["sean"],
        kind="transit",
        title="Flight home",
        notes="Seat 12A",
        confirmation_number="PNR123",
        segments=[
            {"starts_at": "2026-04-16T10:00:00", "ends_at": "2026-04-16T12:30:00",
             "place_id": tokyo["id"], "end_place_id": seoul["id"],
             "carrier": "KE", "flight_number": "KE2102", "transit_mode": "flight"},
            {"starts_at": "2026-04-16T15:00:00", "ends_at": "2026-04-16T23:00:00",
             "place_id": seoul["id"], "end_place_id": la["id"], "carrier": "KE",
             "flight_number": "KE17", "transit_mode": "flight"},
        ],
    )
    assert flight["visibility"] == "closed" and flight["redacted"] is False
    assert [leg["flight_number"] for leg in flight["segments"]] == ["KE2102", "KE17"]

    for headers in (amy, sun):  # a member and an organizer, neither on it
        [seen] = client.get(f"{url}/items", headers=headers).json()
        assert seen["redacted"] is True
        assert (seen["title"], seen["starts_at"], seen["ends_at"]) == (
            "Flight home", "2026-04-16T10:00:00", "2026-04-16T23:00:00"
        )
        assert (seen["area"]["name"], seen["end_area"]["name"]) == ("Tokyo", "Los Angeles")
        assert _rsvps(seen) == {"sean@example.com": None}
        hidden = ("notes", "confirmation_number", "place", "end_place", "transit_mode")
        assert all(seen[field] is None for field in hidden)
        assert seen["segments"] == seen["owners"] == []
        assert not (seen["can_edit"] or seen["can_delete"] or seen["can_change_visibility"])
        assert seen == client.get(f"{url}/items/{flight['id']}", headers=headers).json()

        # It's not theirs to change, organizer or not.
        item_url = f"{url}/items/{flight['id']}"
        assert client.patch(item_url, json={"notes": "x"}, headers=headers).status_code == 403
        assert client.delete(item_url, headers=headers).status_code == 403

    # The itinerary shows them one departure and one arrival: no legs, no
    # layover in Seoul, and no places to refresh.
    v2 = {"X-Wravel-API-Version": "2026-12-07"}
    itinerary = client.get(f"{url}/itinerary", headers={**amy, **v2}).json()
    entries = [e for day in itinerary["days"] for e in day["items"]]
    assert [e["phase"] for e in entries] == ["departure", "arrival"]
    assert all(e["segment_id"] is None and e["item"]["redacted"] for e in entries)
    assert itinerary["stale_place_ids"] == []

    # Sean, who's on it, gets every leg.
    theirs = client.get(f"{url}/itinerary", headers={**sean, **v2}).json()
    phases = [e["phase"] for day in theirs["days"] for e in day["items"]]
    assert phases == ["departure", "layover", "departure", "arrival"]


def test_a_closed_stay_tells_the_trip_who_is_staying_where(client, wedding, admin):
    url, sean, amy, add = (wedding[k] for k in ("url", "sean", "amy", "add"))
    ryokan = _place(client, sean, admin, "Tawaraya")
    stay = add(
        sean,
        participants=["sean", "grandma"],
        kind="lodging",
        ends_at=(FIRST_AT + timedelta(days=2)).isoformat(),
        place_id=ryokan["id"],
        confirmation_number="H-77",
        lodging={"phone": "+81 75 211 5566"},
        rooms=[{"label": "Garden room", "occupants": [wedding["ids"]["grandma"]]}],
    )
    assert stay["visibility"] == "closed"

    [seen] = client.get(f"{url}/items", headers=amy).json()
    assert seen["redacted"] is True
    # The property, so she can find her way there, and who's in it.
    assert seen["place"]["name"] == seen["display_title"] == "Tawaraya"
    assert set(_rsvps(seen)) == {"sean@example.com", "grandma@example.com"}
    assert all(p["room_id"] is None for p in seen["participants"])
    assert seen["confirmation_number"] is None and seen["lodging"] is None
    assert seen["rooms"] == []
    assert seen["can_edit"] is False
    itinerary = client.get(f"{url}/itinerary", headers=amy).json()
    assert itinerary["stale_place_ids"] == [ryokan["id"]]


def test_what_each_person_may_do_to_an_item(client, wedding):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))

    def may(item, headers) -> str:
        seen = client.get(f"{url}/items/{item['id']}", headers=headers).json()
        flags = ("can_edit", "can_delete", "can_change_visibility")
        return "".join(letter for letter, flag in zip("edv", flags) if seen[flag])

    # Open: anyone edits; its owner and the organizer can delete it.
    hike = add(sean, participants=["sean"], title="Hike")
    assert [o["email"] for o in hike["owners"]] == ["sean@example.com"]
    assert (may(hike, sean), may(hike, amy), may(hike, sun)) == ("edv", "e", "ed")
    item_url = f"{url}/items/{hike['id']}"
    assert client.patch(item_url, json={"notes": "Bring water"}, headers=amy).status_code == 200
    # Only its owner decides who sees it, whichever way that's asked.
    for change in ({"visibility": "closed"}, {"kind": "transit"}):
        assert client.patch(item_url, json=change, headers=amy).status_code == 403
        assert client.patch(item_url, json=change, headers=sun).status_code == 403
    assert client.delete(item_url, headers=amy).status_code == 403

    # Closed: its participants edit; only its owner deletes or reopens it.
    dinner = add(sean, participants=["sean", "amy"], title="Dinner", visibility="closed")
    assert (may(dinner, sean), may(dinner, amy), may(dinner, sun)) == ("edv", "e", "")
    item_url = f"{url}/items/{dinner['id']}"
    assert client.patch(item_url, json={"notes": "Table 4"}, headers=amy).status_code == 200
    assert client.patch(item_url, json={"visibility": "open"}, headers=amy).status_code == 403
    # Sending the visibility it already has isn't changing it.
    assert client.patch(item_url, json={"visibility": "closed"}, headers=amy).status_code == 200
    assert client.delete(item_url, headers=amy).status_code == 403
    assert client.delete(item_url, headers=sun).status_code == 403
    assert client.delete(item_url, headers=sean).status_code == 204

    # The organizer can clear away an open item that isn't hers.
    assert client.delete(f"{url}/items/{hike['id']}", headers=sun).status_code == 204


def test_an_owner_who_is_not_on_an_item_still_looks_after_it(client, wedding):
    """Sean adds Amy's massage: he isn't going, but it's his to fix or remove."""
    url, sean, amy, add = (wedding[k] for k in ("url", "sean", "amy", "add"))
    massage = add(sean, participants=["amy"], title="Massage", visibility="closed", notes="4pm")
    item_url = f"{url}/items/{massage['id']}"

    seen = client.get(item_url, headers=sean).json()
    assert seen["redacted"] is False and seen["notes"] == "4pm"
    assert _rsvps(seen) == {"amy@example.com": None}
    assert seen["can_edit"] and seen["can_delete"] and seen["can_change_visibility"]

    hidden = client.patch(item_url, json={"visibility": "private"}, headers=sean)
    assert hidden.status_code == 200 and hidden.json()["redacted"] is False
    assert _titles(client, url, sean) == _titles(client, url, amy) == ["Massage"]
    assert client.delete(item_url, headers=sean).status_code == 204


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
    current = {**sun, "X-Wravel-API-Version": "2026-12-09"}
    for fields in (STAY, {"kind": "transit", "title": "Taxi"}):
        payload = {**fields, "starts_at": FIRST_AT.isoformat(), "visibility": "open"}
        assert client.post(f"{url}/items", json=payload, headers=current).status_code == 422
    for item in (stay, flight):
        item_url = f"{url}/items/{item['id']}"
        opened = client.patch(item_url, json={"visibility": "open"}, headers=current)
        assert opened.status_code == 422
        hidden = client.patch(item_url, json={"visibility": "private"}, headers=sun)
        assert hidden.status_code == 200 and hidden.json()["visibility"] == "private"


@pytest.mark.parametrize("version", [None, "2026-12-07"])
def test_older_apps_asking_for_an_open_booking_get_a_closed_one(client, wedding, version):
    """Apps from before 2026-12-09 send "open" for every new item, and offer it
    for every kind: a stay or a transit is saved closed, not refused."""
    url, sun, add = (wedding[k] for k in ("url", "sun", "add"))
    older = {**sun, **({"X-Wravel-API-Version": version} if version else {})}

    for fields in (STAY, {"kind": "transit", "title": "Taxi"}):
        payload = {**fields, "starts_at": FIRST_AT.isoformat(), "visibility": "open"}
        made = client.post(f"{url}/items", json=payload, headers=older)
        assert made.status_code == 201, made.text
        assert made.json()["visibility"] == "closed"
        # The same on an edit, which resends the whole form.
        item_url = f"{url}/items/{made.json()['id']}"
        saved = client.patch(item_url, json={"visibility": "open", "notes": "x"}, headers=older)
        assert saved.status_code == 200, saved.text
        assert (saved.json()["visibility"], saved.json()["notes"]) == ("closed", "x")

    # An activity is still theirs to open.
    assert add(older, title="Tea", visibility="open")["visibility"] == "open"


def test_an_open_activity_closes_when_it_becomes_a_booking(client, wedding):
    url, sun, add = (wedding[k] for k in ("url", "sun", "add"))
    ride = add(sun, title="Ride to the venue")
    item_url = f"{url}/items/{ride['id']}"

    # Asking for both at once is refused; the kind alone takes the visibility with it.
    both = {"kind": "transit", "visibility": "open"}
    current = {**sun, "X-Wravel-API-Version": "2026-12-09"}
    assert client.patch(item_url, json=both, headers=current).status_code == 422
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


def test_an_outline_names_people_without_their_answers(client, wedding):
    url, sean, amy, sun, add = (wedding[k] for k in ("url", "sean", "amy", "sun", "add"))
    dinner = add(sean, participants=["sean", "amy"], title="Dinner", visibility="closed")
    answered = client.put(
        f"{url}/items/{dinner['id']}/rsvp", json={"status": "going"}, headers=amy
    )
    assert answered.status_code == 200, answered.text

    # Its people see who said what; the rest of the trip only who's on it.
    theirs = client.get(f"{url}/items/{dinner['id']}", headers=sean).json()
    assert _rsvps(theirs) == {"sean@example.com": None, "amy@example.com": "going"}
    days = client.get(f"{url}/itinerary", headers=sun).json()["days"]
    [entry] = [e for day in days for e in day["items"]]
    for read in (client.get(f"{url}/items/{dinner['id']}", headers=sun).json(), entry["item"]):
        assert read["redacted"] is True
        assert _rsvps(read) == {"sean@example.com": None, "amy@example.com": None}


def test_participants_of_a_closed_item_decide_who_is_on_it(client, wedding):
    """Anyone on a closed item changes who's going. Coming off it costs a
    participant their place; the owner keeps theirs."""
    url, sun, sean, amy, ids, add = (
        wedding[k] for k in ("url", "sun", "sean", "amy", "ids", "add")
    )
    dinner = add(
        sean, participants=["sean", "amy"], title="Dinner", visibility="closed", notes="Table 4"
    )
    item_url = f"{url}/items/{dinner['id']}"

    def going(headers, *names):
        return client.patch(
            item_url,
            json={"participants": [{"member_id": ids[name]} for name in names]},
            headers=headers,
        )

    # Amy, who doesn't own it, brings Sun along: Sun now sees it all.
    assert going(amy, "sean", "amy", "sun").status_code == 200
    seen = client.get(item_url, headers=sun).json()
    assert seen["redacted"] is False and seen["notes"] == "Table 4"
    # Being the organizer and on it still doesn't make it hers to delete.
    assert (seen["can_edit"], seen["can_delete"], seen["can_change_visibility"]) == (
        True, False, False
    )
    assert client.delete(item_url, headers=sun).status_code == 403

    # Amy takes herself off, and is back to the outline with no way in.
    left = going(amy, "sean", "sun")
    assert left.status_code == 200 and left.json()["redacted"] is True
    assert left.json()["notes"] is None
    assert going(amy, "sean", "sun", "amy").status_code == 403

    # Sun takes Sean off his own item. He still owns it: he sees it in full,
    # puts himself back, and deletes it.
    assert going(sun, "sun").status_code == 200
    his = client.get(item_url, headers=sean).json()
    assert his["redacted"] is False and his["notes"] == "Table 4"
    assert [o["email"] for o in his["owners"]] == ["sean@example.com"]
    assert going(sean, "sun", "sean").status_code == 200
    assert client.delete(item_url, headers=sean).status_code == 204


def test_a_private_item_is_on_its_owners_itinerary_and_nobody_elses(client, wedding):
    url, sun, sean, amy, add = (wedding[k] for k in ("url", "sun", "sean", "amy", "add"))
    add(sean, participants=["amy"], title="Surprise party", visibility="private")

    def on_itinerary(headers):
        days = client.get(f"{url}/itinerary", headers=headers).json()["days"]
        return [(e["item"]["title"], e["item"]["redacted"]) for day in days for e in day["items"]]

    # Amy is on it; Sean isn't, but added it.
    assert on_itinerary(amy) == on_itinerary(sean) == [("Surprise party", False)]
    assert on_itinerary(sun) == []
