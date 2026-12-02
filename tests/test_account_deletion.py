"""Deleting an account: what has to happen first (handing off shared trips),
and what it does to the trips, items, credits and imports it touched."""

import uuid
from itertools import combinations

from sqlalchemy import select

from app.models import CreditEntry, EmailReceipt, EmailReceiptStatus, Trip
from tests.conftest import FUTURE_TRIP, PASSWORD, STARTING_CREDITS


def _delete(client, headers, password=PASSWORD):
    return client.request("DELETE", "/users/me", json={"password": password}, headers=headers)


def _inbox(client, headers):
    response = client.get("/notifications", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _member_id(trip, email):
    return next(m["id"] for m in trip["members"] if m["email"] == email)


def test_preview_sorts_trips_by_what_happens_to_them(client, make_user, make_trip, session):
    sun, sean, amy = make_user("sun"), make_user("sean"), make_user("amy")
    solo = make_trip(sun, title="Solo")
    with_guest = make_trip(sun, title="With Grandma", members=[{"email": "grandma@example.com"}])
    shared = make_trip(
        sun,
        title="Shared",
        members=[{"email": amy.email}, {"email": sean.email, "role": "organizer"}],
    )
    theirs = make_trip(sean, title="Sean's", members=[{"email": sun.email}])

    response = client.get("/users/me/deletion-eligibility", headers=sun)
    assert response.status_code == 200, response.text
    preview = response.json()

    assert preview["can_delete"] is False
    assert preview["credits_balance_cents"] == STARTING_CREDITS - 3 * 800
    # Only someone else with an account on it blocks, and the preview says why.
    [blocking] = preview["blocking_trips"]
    assert blocking["id"] == shared["id"]
    assert blocking["reason"] == "registered_members"
    assert blocking["message"] == (
        "Sean and Amy have Wravel accounts and are on this trip. "
        "Make one of them the owner, take them off the trip, or delete it."
    )
    # Organizers first, then by when they were added; never the owner.
    assert [m["email"] for m in blocking["registered_members"]] == [sean.email, amy.email]
    # Trips with nobody else, or only guests without an account, go with it,
    # and the guests who lose them are named.
    deleted = {t["id"]: t for t in preview["trips_to_delete"]}
    assert set(deleted) == {solo["id"], with_guest["id"]}
    assert deleted[solo["id"]]["guests"] == []
    assert [g["email"] for g in deleted[with_guest["id"]]["guests"]] == ["grandma@example.com"]
    assert [t["id"] for t in preview["trips_as_guest"]] == [theirs["id"]]

    # Refused while it blocks, and nothing changes.
    refused = _delete(client, sun)
    assert refused.status_code == 409
    assert [t["id"] for t in refused.json()["detail"]["blocking_trips"]] == [shared["id"]]
    assert client.get("/users/me", headers=sun).status_code == 200

    # Handing it off unblocks it.
    handed = client.post(
        f"/trips/{shared['id']}/owner",
        json={"member_id": _member_id(shared, amy.email)},
        headers=sun,
    )
    assert handed.status_code == 200, handed.text
    assert client.get("/users/me/deletion-eligibility", headers=sun).json()["can_delete"] is True
    assert _delete(client, sun).status_code == 204

    # The handed-off trip lives on with Amy; the ones nobody else could take are gone.
    assert client.get(f"/trips/{shared['id']}", headers=amy).status_code == 200
    assert client.get(f"/trips/{theirs['id']}", headers=sean).status_code == 200
    assert client.get(f"/trips/{solo['id']}", headers=amy).status_code == 404
    session.expire_all()
    assert {t.id for t in session.scalars(select(Trip))} == {
        uuid.UUID(shared["id"]),
        uuid.UUID(theirs["id"]),
    }


def test_one_registered_member_or_many(client, make_user, make_trip):
    sun = make_user("sun")
    names = ["Amy", "Bob", "Cat", "Dan"]
    people = [make_user(name.lower()) for name in names]
    make_trip(sun, title="One", members=[{"email": people[0].email}])
    make_trip(sun, title="Many", members=[{"email": p.email} for p in people])

    eligibility = client.get("/users/me/deletion-eligibility", headers=sun).json()
    messages = {t["title"]: t["message"] for t in eligibility["blocking_trips"]}
    assert messages["One"].startswith("Amy has a Wravel account and is on this trip.")
    # Two named (in roster order; added together, so either way round), then a count.
    first, rest = messages["Many"].split(" and 2 others ", 1)
    assert sorted(first.split(", ")) in [sorted(pair) for pair in combinations(names, 2)]
    assert rest.startswith("have Wravel accounts and are on this trip.")


def test_transferring_ownership(client, make_user, make_trip):
    sun, sean, amy = make_user("sun"), make_user("sean"), make_user("amy")
    trip = make_trip(
        sun, members=[{"email": sean.email}, {"email": amy.email}, {"email": "gran@example.com"}]
    )
    url = f"/trips/{trip['id']}/owner"

    # Only the owner, only to someone with an account who doesn't already own it.
    to_sean = {"member_id": _member_id(trip, sean.email)}
    assert client.post(url, json=to_sean, headers=amy).status_code == 403
    to_gran = {"member_id": _member_id(trip, "gran@example.com")}
    assert client.post(url, json=to_gran, headers=sun).status_code == 409
    to_self = {"member_id": _member_id(trip, sun.email)}
    assert client.post(url, json=to_self, headers=sun).status_code == 409
    assert client.post(url, json={"member_id": str(uuid.uuid4())}, headers=sun).status_code == 404

    response = client.post(url, json=to_sean, headers=sun)
    assert response.status_code == 200, response.text
    moved = response.json()
    assert moved["owner_id"] == sean.user_id
    roles = {m["email"]: m["role"] for m in moved["members"]}
    assert roles[sean.email] == roles[sun.email] == "organizer"

    # Sean hears about it; nobody else does.
    assert [n["type"] for n in _inbox(client, sean)] == ["trip.ownership_transferred"]
    assert _inbox(client, amy) == []

    # The old owner can now leave, and the new one can't be removed.
    assert client.post(url, json=to_sean, headers=sun).status_code == 403
    leave = client.delete(f"/trips/{trip['id']}/members/{to_self['member_id']}", headers=sun)
    assert leave.status_code == 204


def test_they_stay_on_other_trips_as_a_guest(client, make_user, make_trip, credits_of):
    sun, amy, bob = make_user("sun"), make_user("amy"), make_user("bob")
    five = [{"email": f"p{i}@example.com"} for i in range(3)]
    trip = make_trip(
        sun,
        **FUTURE_TRIP,
        members=[*five, {"email": amy.email, "name": "Aunt A"}, {"email": bob.email}],
    )
    url = f"/trips/{trip['id']}"
    # Sun pays for the sixth person: Amy and Bob are both on it.
    assert credits_of(sun)["balance_cents"] == STARTING_CREDITS - 940
    before = {m["email"]: m for m in trip["members"]}
    dinner = client.post(
        f"{url}/items",
        json={
            "kind": "activity",
            "title": "Dinner",
            "starts_at": "2026-12-02T19:00:00",
            "participants": [{"member_id": before[e]["id"]} for e in (amy.email, bob.email)],
        },
        headers=sun,
    ).json()
    rsvp = client.put(
        f"{url}/items/{dinner['id']}/rsvp", json={"status": "going"}, headers=amy
    )
    assert rsvp.status_code == 200, rsvp.text

    assert _delete(client, amy).status_code == 204
    assert _delete(client, bob).status_code == 204

    # Same rows, unlinked: what the organizer entered and nothing from the account.
    after = {m["email"]: m for m in client.get(f"{url}/members", headers=sun).json()}
    assert after[amy.email]["id"] == before[amy.email]["id"]
    assert (after[amy.email]["user"], after[amy.email]["display_name"]) == (None, "Aunt A")
    assert (after[bob.email]["user"], after[bob.email]["display_name"]) == (None, None)
    # Still on the dinner, answer kept; still counted, so nothing comes back.
    item = client.get(f"{url}/items/{dinner['id']}", headers=sun).json()
    assert {p["member"]["email"]: p["status"] for p in item["participants"]} == {
        amy.email: "going",
        bob.email: None,
    }
    assert credits_of(sun)["balance_cents"] == STARTING_CREDITS - 940

    # Registering again with the address links the same row back up.
    again = client.post(
        "/auth/register",
        json={"email": amy.email, "password": PASSWORD, "display_name": "Amy"},
    )
    assert again.status_code == 201, again.text
    headers = {"Authorization": f"Bearer {again.json()['token']}"}
    assert [t["id"] for t in client.get("/trips", headers=headers).json()] == [trip["id"]]


def test_organizers_hear_that_someone_became_a_guest(client, make_user, make_trip):
    sun, sean, amy = make_user("sun"), make_user("sean"), make_user("amy")
    make_trip(
        sun,
        title="Wedding",
        members=[{"email": sean.email, "role": "organizer"}, {"email": amy.email}],
    )
    bob = make_user("bob")
    trip = make_trip(sun, title="Party", members=[{"email": bob.email}, {"email": amy.email}])
    assert _delete(client, bob).status_code == 204

    [sun_note] = _inbox(client, sun)
    assert (sun_note["type"], sun_note["title"], sun_note["body"]) == (
        "trip.member_became_guest",
        "Party",
        "Bob deleted their account and is a guest on the trip now",
    )
    assert sun_note["trip_id"] == trip["id"]
    # Amy is only a member, and Sean isn't on that trip.
    assert _inbox(client, amy) == []
    assert _inbox(client, sean) == []


def test_their_items(client, make_user, make_trip):
    sun, amy = make_user("sun"), make_user("amy")
    trip = make_trip(sun, members=[{"email": amy.email}, {"email": "gran@example.com"}])
    url = f"/trips/{trip['id']}/items"
    ids = {m["email"]: m["id"] for m in trip["members"]}

    def add(title, participants, visibility="open"):
        payload = {
            "kind": "activity",
            "title": title,
            "starts_at": "2026-04-10T09:00:00",
            "visibility": visibility,
            "participants": [{"member_id": ids[p]} for p in participants],
        }
        response = client.post(url, json=payload, headers=amy)
        assert response.status_code == 201, response.text
        return response.json()

    # Private, and nobody left with an account on them: nobody can see these now.
    add("Amy's spa", [amy.email], "private")
    add("Amy and Gran's taxi", [amy.email, "gran@example.com"], "private")
    add("Amy and Sun's secret", [amy.email, sun.email], "private")
    add("Dinner", [amy.email, sun.email])
    add("Amy's flight", [amy.email])

    assert _delete(client, amy).status_code == 204

    items = {item["title"]: item for item in client.get(url, headers=sun).json()}
    assert set(items) == {"Amy and Sun's secret", "Dinner", "Amy's flight"}
    assert items["Dinner"]["created_by"] is None
    assert {p["member"]["email"] for p in items["Dinner"]["participants"]} == {
        amy.email,
        sun.email,
    }
    assert [p["member"]["email"] for p in items["Amy's flight"]["participants"]] == [amy.email]


def test_what_goes_with_the_account(client, make_user, make_trip, credits_of, session):
    amy = make_user("amy")
    make_trip(amy, title="Solo")
    session.add(
        EmailReceipt(
            resend_email_id="re_1",
            status=EmailReceiptStatus.PROCESSED,
            user_id=uuid.UUID(amy.user_id),
            subject="Your booking",
        )
    )
    session.flush()

    assert _delete(client, amy, password="wrong password").status_code == 401
    assert client.get("/users/me", headers=amy).status_code == 200

    assert _delete(client, amy).status_code == 204
    session.expire_all()

    # Signed out everywhere.
    assert client.get("/users/me", headers=amy).status_code == 401
    # Their trip and forwarded mail are gone; the ledger stays, unowned.
    assert session.scalars(select(Trip)).all() == []
    assert session.scalars(select(EmailReceipt)).all() == []
    entries = session.scalars(select(CreditEntry)).all()
    assert entries and {e.user_id for e in entries} == {None}

    # The email can sign up again, fresh: no trips, no credits carried over.
    again = client.post(
        "/auth/register",
        json={"email": amy.email, "password": PASSWORD, "display_name": "Amy"},
    )
    assert again.status_code == 201, again.text
    headers = {"Authorization": f"Bearer {again.json()['token']}"}
    assert client.get("/trips", headers=headers).json() == []


def test_admins_can_delete_an_account(client, make_user, make_trip, admin):
    sun, amy = make_user("sun"), make_user("amy")
    make_trip(sun, members=[{"email": amy.email}])

    assert client.delete(f"/admin/users/{sun.user_id}", headers=admin).status_code == 409
    assert client.delete(f"/admin/users/{amy.user_id}", headers=amy).status_code == 403
    assert client.delete(f"/admin/users/{amy.user_id}", headers=admin).status_code == 204
    assert client.get("/users/me", headers=amy).status_code == 401
    assert client.delete(f"/admin/users/{amy.user_id}", headers=admin).status_code == 404
    # With Amy gone, Sun's trip no longer blocks.
    assert client.delete(f"/admin/users/{sun.user_id}", headers=admin).status_code == 204
