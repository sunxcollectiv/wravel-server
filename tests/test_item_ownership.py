"""What becomes of items when their people leave the trip, are removed from
it or delete their account, and how owners hand an item on."""

import pytest

from tests.conftest import PASSWORD

STARTS_AT = "2026-04-10T19:00:00"


@pytest.fixture
def wedding(client, make_user, make_trip):
    """Sun organizes; Sean and Amy are on the trip, and Grandma has no account."""
    sun, sean, amy = make_user("sun"), make_user("sean"), make_user("amy")
    trip = make_trip(
        sun,
        title="Wedding",
        members=[{"email": sean.email}, {"email": amy.email}, {"email": "grandma@example.com"}],
    )
    url = f"/trips/{trip['id']}"
    ids = {m["email"].split("@")[0]: m["id"] for m in trip["members"]}

    def add(headers, title, participants, visibility=None, **fields):
        payload = {
            "kind": "activity",
            "title": title,
            "starts_at": STARTS_AT,
            "participants": [{"member_id": ids[name]} for name in participants],
            **fields,
        }
        if visibility:
            payload["visibility"] = visibility
        response = client.post(f"{url}/items", json=payload, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    def owners(headers, item):
        seen = client.get(f"{url}/items/{item['id']}", headers=headers)
        assert seen.status_code == 200, seen.text
        return sorted(owner["email"].split("@")[0] for owner in seen.json()["owners"])

    def titles(headers):
        return sorted(item["title"] for item in client.get(f"{url}/items", headers=headers).json())

    def preview(headers, *names):
        return client.post(
            f"{url}/members/removal-preview",
            json={"member_ids": [ids[name] for name in names]},
            headers=headers,
        )

    return {
        "url": url, "sun": sun, "sean": sean, "amy": amy, "ids": ids,
        "add": add, "owners": owners, "titles": titles, "preview": preview,
    }


def _remove(client, wedding, headers, name):
    return client.delete(f"{wedding['url']}/members/{wedding['ids'][name]}", headers=headers)


def test_removing_an_owner_passes_their_items_on_or_deletes_them(client, wedding):
    sun, sean, amy, add = (wedding[k] for k in ("sun", "sean", "amy", "add"))
    shared = add(sean, "Dinner", ["sean", "amy"], "closed", notes="Table 4")
    add(sean, "Barber", ["sean"], "closed")
    add(sean, "Ring shopping", ["sean"], "private")
    for_grandma = add(sean, "Grandma's taxi", ["grandma"], "closed")
    open_one = add(sean, "Hike", ["sean"])
    co_owned = add(amy, "Spa", ["amy", "sean"], "closed")

    assert _remove(client, wedding, sun, "sean").status_code == 204

    # Amy was on it with him: it's hers now, details and all.
    assert wedding["owners"](amy, shared) == ["amy"]
    seen = client.get(f"{wedding['url']}/items/{shared['id']}", headers=amy).json()
    assert seen["notes"] == "Table 4" and seen["can_delete"] is True
    assert [p["member"]["email"] for p in seen["participants"]] == ["amy@example.com"]
    # Nobody on Grandma's taxi can look after it, so the organizer does.
    assert wedding["owners"](sun, for_grandma) == ["sun"]
    # An open item is the whole trip's anyway: it stays, with the organizer.
    assert wedding["owners"](sun, open_one) == ["sun"]
    # Amy's own item only loses him as a participant.
    assert wedding["owners"](amy, co_owned) == ["amy"]
    # What was only his went with him.
    assert wedding["titles"](sun) == ["Dinner", "Grandma's taxi", "Hike", "Spa"]
    assert wedding["titles"](amy) == ["Dinner", "Grandma's taxi", "Hike", "Spa"]


def test_the_preview_warns_what_a_removal_would_delete(client, wedding):
    sun, sean, amy, add = (wedding[k] for k in ("sun", "sean", "amy", "add"))
    add(sean, "Dinner", ["sean", "amy"], "closed")
    add(sean, "Barber", ["sean"], "closed", notes="Ask for Ken")
    add(sean, "Ring shopping", ["sean"], "private")
    add(sean, "Hike", ["sean"])
    before = wedding["titles"](sean)

    # The organizer sees the closed one as she does today, and only a count
    # of the private one.
    asked = wedding["preview"](sun, "sean")
    assert asked.status_code == 200, asked.text
    body = asked.json()
    assert [(i["title"], i["redacted"], i["notes"]) for i in body["deleted_items"]] == [
        ("Barber", True, None)
    ]
    assert (body["private_deleted_count"], body["reassigned_count"]) == (1, 2)

    # Sean, asking before he leaves, is shown his own in full.
    his = wedding["preview"](sean, "sean").json()
    assert sorted((i["title"], i["redacted"]) for i in his["deleted_items"]) == [
        ("Barber", False), ("Ring shopping", False)
    ]
    assert his["private_deleted_count"] == 0

    # Asking changes nothing.
    assert wedding["titles"](sean) == before
    # A member can't ask about anyone else, and the owner can't be removed.
    assert wedding["preview"](amy, "sean").status_code == 403
    assert wedding["preview"](sun, "sun").status_code == 409


def test_leaving_does_what_the_preview_said(client, wedding):
    sun, sean, amy, add = (wedding[k] for k in ("sun", "sean", "amy", "add"))
    add(sean, "Barber", ["sean"], "closed")
    dinner = add(sean, "Dinner", ["sean", "amy"], "closed")
    said = wedding["preview"](sean, "sean").json()
    assert [i["title"] for i in said["deleted_items"]] == ["Barber"]
    assert said["reassigned_count"] == 1

    assert _remove(client, wedding, sean, "sean").status_code == 204
    assert wedding["titles"](sun) == ["Dinner"]
    assert wedding["owners"](amy, dinner) == ["amy"]


def test_people_removed_together_are_no_heirs_to_each_other(client, wedding):
    """A roster edit that drops Sean and Amy at once: their dinner has nobody
    left, where dropping either alone would have left it to the other."""
    url, sun, sean, add = (wedding[k] for k in ("url", "sun", "sean", "add"))
    add(sean, "Dinner", ["sean", "amy"], "closed")
    with_sun = add(sean, "Rehearsal", ["sean", "amy", "sun"], "closed")

    both = wedding["preview"](sun, "sean", "amy").json()
    assert [i["title"] for i in both["deleted_items"]] == ["Dinner"]
    assert both["reassigned_count"] == 1
    assert wedding["preview"](sun, "sean").json()["deleted_items"] == []

    kept = [{"email": sun.email, "role": "organizer"}, {"email": "grandma@example.com"}]
    saved = client.patch(url, json={"members": kept}, headers=sun)
    assert saved.status_code == 200, saved.text
    assert wedding["titles"](sun) == ["Rehearsal"]
    assert wedding["owners"](sun, with_sun) == ["sun"]


def test_deleting_an_account_hands_on_what_it_owned(client, wedding):
    sun, sean, amy, add = (wedding[k] for k in ("sun", "sean", "amy", "add"))
    dinner = add(sean, "Dinner", ["sean", "amy"], "closed")
    barber = add(sean, "Barber", ["sean"], "closed")
    add(sean, "Ring shopping", ["sean"], "private")

    gone = client.request(
        "DELETE", "/users/me", json={"password": PASSWORD}, headers=sean
    )
    assert gone.status_code == 204, gone.text

    # He stays on the roster and on his items as a guest; Amy owns the dinner.
    assert wedding["owners"](amy, dinner) == ["amy"]
    seen = client.get(f"{wedding['url']}/items/{dinner['id']}", headers=amy).json()
    assert len(seen["participants"]) == 2
    # Nobody else is on the barber, so the organizer looks after it.
    assert wedding["owners"](sun, barber) == ["sun"]
    # His private item, which nobody could see, is gone.
    assert wedding["titles"](sun) == ["Barber", "Dinner"]


def test_owners_share_hand_over_and_step_down(client, wedding):
    url, sun, sean, amy, ids, add = (
        wedding[k] for k in ("url", "sun", "sean", "amy", "ids", "add")
    )
    dinner = add(sean, "Dinner", ["sean", "amy"], "closed")
    item_url = f"{url}/items/{dinner['id']}"

    def own(headers, *names):
        return client.patch(
            item_url, json={"owner_ids": [ids[name] for name in names]}, headers=headers
        )

    # Only an owner says who owns it; resending the owners it has is no change.
    assert own(amy, "sean", "amy").status_code == 403
    assert own(amy, "sean").status_code == 200
    # It always has an owner, and one who can act on it.
    assert own(sean).status_code == 422
    assert own(sean, "grandma").status_code == 422

    # Sean shares it with Amy: now either can delete it or change who sees it.
    shared = own(sean, "sean", "amy")
    assert shared.status_code == 200, shared.text
    assert wedding["owners"](sean, dinner) == ["amy", "sean"]
    as_amy = client.get(item_url, headers=amy).json()
    assert as_amy["can_delete"] and as_amy["can_change_visibility"]

    # He steps down, leaving it to her, and can't take it back.
    assert own(sean, "amy").status_code == 200
    assert wedding["owners"](amy, dinner) == ["amy"]
    assert own(sean, "sean", "amy").status_code == 403
    # An owner needn't be on the item: Amy hands it to the organizer.
    assert own(amy, "sun").status_code == 200
    assert wedding["owners"](sun, dinner) == ["sun"]
