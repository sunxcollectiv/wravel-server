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
