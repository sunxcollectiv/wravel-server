def test_update_me_and_find_by_email(client, make_user):
    sun = make_user("sun")

    updated = client.patch("/users/me", json={"display_name": "Sun C."}, headers=sun)
    assert updated.status_code == 200
    assert updated.json()["display_name"] == "Sun C."

    found = client.get("/users", params={"email": "SUN@example.com"}, headers=sun)
    assert [user["id"] for user in found.json()] == [sun.user_id]


def test_users_cannot_be_created_outside_registration(client, make_user):
    sun = make_user("sun")
    payload = {"email": "other@example.com", "display_name": "Other"}
    assert client.post("/users", json=payload, headers=sun).status_code == 405


def test_legal_name_is_optional_at_registration(register):
    body = register("plain@example.com")
    assert (body["user"]["first_name"], body["user"]["last_name"]) == (None, None)

    named = register(
        "sun@example.com",
        display_name="Sun",
        first_name="  Sun ",
        middle_name="Wei",
        last_name="Chen",
    )
    assert {k: named["user"][k] for k in ("first_name", "middle_name", "last_name")} == {
        "first_name": "Sun", "middle_name": "Wei", "last_name": "Chen"
    }


def test_update_me_sets_and_clears_legal_name(client, make_user):
    sun = make_user("sun")
    set_ = client.patch(
        "/users/me",
        json={"first_name": "Sun", "middle_name": "Wei", "last_name": "Chen"},
        headers=sun,
    )
    assert set_.status_code == 200, set_.text
    assert set_.json()["middle_name"] == "Wei"

    # Leaving a field out keeps it; null or blank clears it.
    cleared = client.patch("/users/me", json={"middle_name": "  "}, headers=sun).json()
    assert (cleared["first_name"], cleared["middle_name"], cleared["last_name"]) == (
        "Sun", None, "Chen"
    )
    cleared = client.patch("/users/me", json={"last_name": None}, headers=sun).json()
    assert cleared["last_name"] is None
    assert client.get("/users/me", headers=sun).json()["first_name"] == "Sun"

    too_long = client.patch("/users/me", json={"last_name": "x" * 121}, headers=sun)
    assert too_long.status_code == 422


def test_other_people_never_see_a_legal_name(client, make_user):
    sun = make_user("sun")
    bob = make_user("bob")
    client.patch("/users/me", json={"first_name": "Sun", "last_name": "Chen"}, headers=sun)

    for profile in (
        client.get(f"/users/{sun.user_id}", headers=bob).json(),
        client.get("/users", params={"email": sun.email}, headers=bob).json()[0],
    ):
        assert not {"first_name", "middle_name", "last_name"} & set(profile)


def test_display_name_is_tidied_and_kept_to_what_others_can_safely_see(client, make_user):
    sun = make_user("sun")

    def patch(name):
        return client.patch("/users/me", json={"display_name": name}, headers=sun)

    assert patch("  Sun \t  Chen ").json()["display_name"] == "Sun Chen"
    assert patch("Sun\nChen").json()["display_name"] == "Sun Chen"
    assert patch("Sun 🌞").status_code == 200
    assert patch("👨\u200d👩\u200d👧 Chens").status_code == 200  # emoji joined by ZWJ
    for bad in (
        "   ",
        "x" * 51,
        "Sun\u202eneC",  # right-to-left override
        "Su\u200bn",  # zero-width space
        "🌞🌞",
        "...",
        "Sun https://scam.example",
        "visit www.scam.example",
    ):
        assert patch(bad).status_code == 422, bad


def test_legal_name_takes_latin_letters_accents_included(client, make_user):
    sun = make_user("sun")

    def patch(**parts):
        return client.patch("/users/me", json=parts, headers=sun)

    ok = patch(first_name="José María", middle_name="Ñoño", last_name="López-O\u2019Brien")
    assert ok.status_code == 200, ok.text
    assert ok.json()["last_name"] == "López-O'Brien"  # the iOS smart apostrophe made plain
    # Composed and decomposed accents (devices send either) are stored alike.
    assert patch(last_name="Lo\u0301pez").json()["last_name"] == "López"
    assert patch(first_name="  Anne   Marie ").json()["first_name"] == "Anne Marie"

    for bad in ("陈", "Ivanov Иван", "Sun2", "Sun.", "Sun_Chen", "-Sun", "Sun-", "Sun--Chen",
                "Sun 🌞", "x" * 61):
        assert patch(last_name=bad).status_code == 422, bad


def test_a_roster_name_has_the_display_name_rules(client, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    url = f"/trips/{trip['id']}/members"
    bad = client.post(url, json={"email": "g@example.com", "name": "www.scam.example"}, headers=sun)
    assert bad.status_code == 422
    good = client.post(url, json={"email": "g@example.com", "name": " Grandma  Jo "}, headers=sun)
    assert good.json()["display_name"] == "Grandma Jo"
