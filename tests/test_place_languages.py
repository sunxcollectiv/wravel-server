"""A place is stored under its native name, with the other languages beside
it; apps from before that contract keep getting English."""

import httpx

from app.api_versions import NATIVE_PLACE_NAMES
from app.models import Place
from app.services.google_places import NATIVE_FIELD_MASK, GooglePlacesClient
from app.services.place_languages import native_language

NEW_APP = {"X-Wravel-API-Version": NATIVE_PLACE_NAMES.isoformat()}
# The newest contract before this one: what the build in review sends.
OLD_APP = {"X-Wravel-API-Version": "2026-12-09"}

HOTEL_ID = "g-kanade"
EN_NAME, JA_NAME = "Hotel Kanade Shinjuku", "ホテル奏 新宿"
EN_ADDRESS = "1 Chome Kabukicho, Shinjuku City, Tokyo 160-0021, Japan"
JA_ADDRESS = "日本、〒160-0021 東京都新宿区歌舞伎町１丁目"


def _country(code: str, name: str) -> dict:
    return {"longText": name, "shortText": code, "types": ["country", "political"]}


HOTEL_EN = {
    "id": HOTEL_ID,
    "displayName": {"text": EN_NAME, "languageCode": "en"},
    "formattedAddress": EN_ADDRESS,
    "location": {"latitude": 35.6938, "longitude": 139.7034},
    "timeZone": {"id": "Asia/Tokyo"},
    "primaryType": "hotel",
    "addressComponents": [_country("JP", "Japan")],
}
HOTEL_JA = {
    "id": HOTEL_ID,
    "displayName": {"text": JA_NAME, "languageCode": "ja"},
    "formattedAddress": JA_ADDRESS,
}


def _japanese_hotel(google_places) -> None:
    google_places.places[HOTEL_ID] = HOTEL_EN
    google_places.native[(HOTEL_ID, "ja")] = HOTEL_JA


def _create(client, headers, google_place_id=HOTEL_ID) -> dict:
    created = client.post("/places", json={"google_place_id": google_place_id}, headers=headers)
    assert created.status_code in (200, 201), created.text
    return created.json()


def test_a_new_app_gets_the_native_name_with_the_others_beside_it(
    client, make_user, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)

    place = _create(client, sun | NEW_APP)
    assert (place["name"], place["name_language"]) == (JA_NAME, "ja")
    assert place["names"] == {"en": EN_NAME, "ja": JA_NAME}
    assert (place["address"], place["address_language"]) == (JA_ADDRESS, "ja")
    assert place["addresses"] == {"en": EN_ADDRESS, "ja": JA_ADDRESS}
    assert google_places.calls == [HOTEL_ID]
    assert google_places.native_calls == [(HOTEL_ID, "ja")]


def test_an_older_app_keeps_getting_english(client, make_user, google_places):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun | NEW_APP)["id"]

    # No header (the first builds), and the newest contract before this one.
    for headers in (sun, sun | OLD_APP):
        place = client.get(f"/places/{place_id}", headers=headers).json()
        assert (place["name"], place["name_language"]) == (EN_NAME, "en")
        assert (place["address"], place["address_language"]) == (EN_ADDRESS, "en")

    # Also where a place is built by hand, not by the response model.
    refreshed = client.post("/places/refresh", json={"place_ids": [place_id]}, headers=sun)
    assert refreshed.json()["places"][place_id]["name"] == EN_NAME
    refreshed = client.post(
        "/places/refresh", json={"place_ids": [place_id]}, headers=sun | NEW_APP
    )
    assert refreshed.json()["places"][place_id]["name"] == JA_NAME


def test_an_older_app_creating_the_place_gets_english_too(client, make_user, google_places):
    sun = make_user("sun")
    _japanese_hotel(google_places)

    place = _create(client, sun)
    assert (place["name"], place["address"]) == (EN_NAME, EN_ADDRESS)
    # Stored natively all the same, for the apps that ask.
    assert client.get(f"/places/{place['id']}", headers=sun | NEW_APP).json()["name"] == JA_NAME


def test_the_version_of_one_request_does_not_leak_into_the_next(
    client, make_user, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun | NEW_APP)["id"]

    assert client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()["name"] == JA_NAME
    assert client.get(f"/places/{place_id}", headers=sun).json()["name"] == EN_NAME


def test_a_place_in_an_english_named_country_is_asked_about_once(
    client, make_user, google_places
):
    sun = make_user("sun")
    google_places.places["g-ace"] = {
        "id": "g-ace",
        "displayName": {"text": "Ace Hotel", "languageCode": "en"},
        "formattedAddress": "20 W 29th St, New York, NY 10001, USA",
        "addressComponents": [_country("US", "United States")],
    }

    place = _create(client, sun | NEW_APP, "g-ace")
    assert (place["name"], place["name_language"]) == ("Ace Hotel", "en")
    assert place["names"] == {"en": "Ace Hotel"}
    assert google_places.native_calls == []


def test_a_failed_native_lookup_leaves_english_until_the_next_refresh(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    google_places.places[HOTEL_ID] = HOTEL_EN  # the Japanese answer isn't there yet

    place = _create(client, sun | NEW_APP)
    assert (place["name"], place["name_language"]) == (EN_NAME, "en")

    google_places.native[(HOTEL_ID, "ja")] = HOTEL_JA
    refreshed = client.post(
        f"/admin/places/{place['id']}/refresh-google", headers=admin | NEW_APP
    ).json()
    assert (refreshed["name"], refreshed["name_language"]) == (JA_NAME, "ja")


def test_a_name_someone_typed_is_kept_and_sent_to_every_app(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    renamed = client.patch(
        f"/admin/places/{place_id}", json={"name": "Kanade (the one by the station)"}, headers=admin
    )
    assert renamed.status_code == 200, renamed.text
    client.post(f"/admin/places/{place_id}/refresh-google", headers=admin)

    for headers in (sun, sun | NEW_APP):
        place = client.get(f"/places/{place_id}", headers=headers).json()
        assert (place["name"], place["name_language"]) == (
            "Kanade (the one by the station)",
            None,
        )
        assert place["names"] == {"en": EN_NAME, "ja": JA_NAME}  # Google's, still there
    # The address wasn't touched, so it is still Google's native one.
    assert client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()["address"] == JA_ADDRESS


def test_an_admin_can_say_which_language_a_typed_name_is_in(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    client.patch(
        f"/admin/places/{place_id}",
        json={"name": "ホテル奏", "name_language": "ja"},
        headers=admin,
    )
    assert client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()["name"] == "ホテル奏"
    assert client.get(f"/places/{place_id}", headers=sun).json()["name"] == EN_NAME


def test_google_renaming_a_place_is_followed_in_both_languages(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    google_places.places[HOTEL_ID] = HOTEL_EN | {
        "displayName": {"text": "Hotel Kanade Kabukicho", "languageCode": "en"}
    }
    google_places.native[(HOTEL_ID, "ja")] = HOTEL_JA | {
        "displayName": {"text": "ホテル奏 歌舞伎町", "languageCode": "ja"}
    }
    client.post(f"/admin/places/{place_id}/refresh-google", headers=admin)

    assert client.get(f"/places/{place_id}", headers=sun).json()["name"] == "Hotel Kanade Kabukicho"
    new = client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()
    assert new["name"] == "ホテル奏 歌舞伎町"
    assert new["names"] == {"en": "Hotel Kanade Kabukicho", "ja": "ホテル奏 歌舞伎町"}


def test_airport_search_finds_a_natively_named_airport_by_either_name(
    client, make_user, session
):
    sun = make_user("sun")
    session.add(
        Place(
            name="成田国際空港",
            name_language="ja",
            names={"en": "Narita International Airport", "ja": "成田国際空港"},
            category="airport",
            code="NRT",
        )
    )
    session.commit()

    for q in ("narita", "成田", "nrt"):
        found = client.get("/places/airports", params={"q": q}, headers=sun).json()
        assert [place["code"] for place in found] == ["NRT"], q
        assert found[0]["name"] == "Narita International Airport"  # an older app


def test_the_admin_list_searches_every_language(client, admin, session):
    session.add(Place(name=JA_NAME, name_language="ja", names={"en": EN_NAME, "ja": JA_NAME}))
    session.commit()

    for q in ("kanade", "ホテル"):
        found = client.get("/admin/places", params={"q": q}, headers=admin).json()
        assert len(found) == 1, q


def test_name_in_prefers_our_own_name_when_its_language_is_unknown():
    booked = Place(name="Park Hyatt Bangkok", names={"en": "Park Hyatt Bangkok Hotel"})
    assert booked.name_in("en") == "Park Hyatt Bangkok"
    native = Place(name=JA_NAME, name_language="ja", names={"en": EN_NAME, "ja": JA_NAME})
    assert native.name_in("en") == EN_NAME
    assert native.name_in("fr") == JA_NAME  # nothing in French: as stored


def test_hebrew_is_asked_for_as_iw_and_stored_as_he(client, make_user, google_places):
    sun = make_user("sun")
    google_places.places["g-tlv"] = {
        "id": "g-tlv",
        "displayName": {"text": "The Norman Tel Aviv", "languageCode": "en"},
        "formattedAddress": "Nachmani St 23, Tel Aviv-Yafo, Israel",
        "addressComponents": [_country("IL", "Israel")],
    }
    google_places.native[("g-tlv", "iw")] = {
        "id": "g-tlv",
        "displayName": {"text": "מלון נורמן תל אביב", "languageCode": "iw"},
        "formattedAddress": "נחמני 23, תל אביב-יפו",
    }

    place = _create(client, sun | NEW_APP, "g-tlv")
    assert google_places.native_calls == [("g-tlv", "iw")]  # Google's own code
    assert (place["name_language"], place["address_language"]) == ("he", "he")
    assert set(place["names"]) == set(place["addresses"]) == {"en", "he"}


def test_native_language_goes_by_the_country():
    assert native_language(HOTEL_EN) == "ja"
    assert native_language({"addressComponents": [_country("US", "United States")]}) == "en"
    assert native_language({}) == "en"


def test_the_native_call_asks_for_the_language_and_only_the_text():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["mask"] = request.headers["X-Goog-FieldMask"]
        return httpx.Response(200, json=HOTEL_JA)

    client = GooglePlacesClient("test-key", http=httpx.Client(transport=httpx.MockTransport(handler)))
    client.fetch_place(HOTEL_ID, language="ja", field_mask=NATIVE_FIELD_MASK)
    assert seen == {"params": {"languageCode": "ja"}, "mask": NATIVE_FIELD_MASK}


def _values(body, keys: set[str]) -> set:
    """Every value under any of `keys`, anywhere in a JSON body."""
    if isinstance(body, dict):
        found = {value for key, value in body.items() if key in keys and isinstance(value, str)}
        return found.union(*(_values(value, keys) for value in body.values()))
    if isinstance(body, list):
        return set().union(*(_values(value, keys) for value in body))
    return set()


def _activity_at(client, session, headers, trip) -> dict:
    """An untitled activity at a natively named place: it goes by the place."""
    place = Place(
        name=JA_NAME,
        name_language="ja",
        names={"en": EN_NAME, "ja": JA_NAME},
        timezone="Asia/Tokyo",
    )
    session.add(place)
    session.commit()
    created = client.post(
        f"/trips/{trip['id']}/items",
        json={"kind": "activity", "place_id": str(place.id), "starts_at": "2026-04-10T15:00:00"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()


def test_an_item_named_by_its_place_is_titled_in_english_for_every_app(
    client, session, make_user, make_trip
):
    sun = make_user("sun")
    trip = make_trip(sun)
    item = _activity_at(client, session, sun, trip)
    assert item["display_title"] == EN_NAME

    for headers, name in ((sun, EN_NAME), (sun | OLD_APP, EN_NAME), (sun | NEW_APP, JA_NAME)):
        itinerary = client.get(f"/trips/{trip['id']}/itinerary", headers=headers)
        assert itinerary.status_code == 200, itinerary.text
        # The native name is nothing an older app shows: only in the maps.
        shown = _values(itinerary.json(), {"name", "display_title", "title"})
        assert (JA_NAME in shown) == (name == JA_NAME)
        assert EN_NAME in shown
        read = client.get(f"/trips/{trip['id']}/items/{item['id']}", headers=headers).json()
        assert read["display_title"] == EN_NAME  # the server's own wording
        assert read["place"]["name"] == name


def test_an_admin_sending_googles_old_hebrew_code_stores_the_current_one(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    patched = client.patch(
        f"/admin/places/{place_id}", json={"name": "מלון", "name_language": "iw"}, headers=admin
    )
    assert patched.status_code == 200, patched.text
    read = client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()
    assert read["name_language"] == "he"


def test_an_older_caller_saving_the_name_it_was_shown_keeps_the_native_one(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    # The admin tool sends no version, is shown English, and saves its whole form.
    patched = client.patch(
        f"/admin/places/{place_id}",
        json={"name": EN_NAME, "address": EN_ADDRESS, "notes": "Late check-in"},
        headers=admin,
    )
    assert patched.status_code == 200, patched.text
    read = client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()
    assert (read["name"], read["name_language"]) == (JA_NAME, "ja")
    assert (read["address"], read["address_language"]) == (JA_ADDRESS, "ja")
    assert read["notes"] == "Late check-in"


def test_linking_a_place_to_another_google_place_drops_the_old_ones_names(
    client, make_user, admin, google_places
):
    sun = make_user("sun")
    _japanese_hotel(google_places)
    place_id = _create(client, sun)["id"]

    patched = client.patch(
        f"/admin/places/{place_id}", json={"google_place_id": "g-other"}, headers=admin
    )
    assert patched.status_code == 200, patched.text
    read = client.get(f"/places/{place_id}", headers=sun | NEW_APP).json()
    assert (read["name"], read["name_language"], read["names"]) == (EN_NAME, None, {})
    assert (read["address"], read["address_language"], read["addresses"]) == (EN_ADDRESS, None, {})
