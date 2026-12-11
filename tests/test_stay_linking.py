"""Linking imported stays to Google places: only on a certain match of both
name and address, once, and without disturbing what the booking said."""

import pytest
from sqlalchemy import select

from app.models import Place, TripItem, TripItemSource
from app.services.google_places import GooglePlacesError
from app.services.stay_linking import choose_match

BANGKOK = "88 Wireless Road, Pathumwan, Bangkok, 10330"


def _hotel(
    name="Park Hyatt Bangkok",
    address="Central Embassy, 88 Thanon Witthayu, Pathum Wan, Krung Thep Maha Nakhon 10330, Thailand",
    *, number="88", postcode="10330", place_id="g-hotel", types=("hotel", "lodging"),
) -> dict:
    components = [
        {"longText": text, "types": [kind]}
        for text, kind in ((number, "street_number"), (postcode, "postal_code"))
        if text
    ]
    return {
        "id": place_id, "displayName": {"text": name}, "formattedAddress": address,
        "location": {"latitude": 13.74, "longitude": 100.55}, "primaryType": types[0],
        "types": list(types), "addressComponents": components,
        "timeZone": {"id": "Asia/Bangkok"},
    }


NYC = dict(address="99 Washington St, New York, NY 10006, USA", number="99", postcode="10006")


@pytest.mark.parametrize(
    ("name", "address", "candidate"),
    [
        # Street and city in another language: name, number and postcode agree.
        ("Park Hyatt Bangkok", BANGKOK, _hotel()),
        ("Park Hyatt", BANGKOK + ", Krung Thep Maha Nakhon, Bangkok", _hotel()),
        # Abbreviations, ZIP+4, no postcode, and the group's name on one side.
        ("Holiday Inn", "99 Washington Street, New York, NY 10006-1234", _hotel("Holiday Inn", **NYC)),
        ("The Edition Hotel", "99 Washington Street, New York", _hotel("EDITION", **NYC)),
        ("Hotel Indigo", "99 Washington St, New York, NY", _hotel("Hotel Indigo by IHG", **NYC)),
        # Japanese numbering has no street number, and is split differently.
        ("Park Hyatt Tokyo", "3-7-1-2 Nishi Shinjuku, Shinjuku-ku, Tokyo 163-1055",
         _hotel("Park Hyatt Tokyo", "2, 3-chōme-7-1 Nishishinjuku, Shinjuku City, Tokyo 163-1055",
                number=None, postcode="163-1055")),
    ],
)
def test_certain_matches(name, address, candidate):
    match, reason = choose_match(Place(name=name, address=address), [candidate])
    assert match is candidate, reason


@pytest.mark.parametrize(
    ("name", "address", "candidate"),
    [
        # Same name, different address.
        ("Park Hyatt Bangkok", "1 Sukhumvit Road, Bangkok 10110", _hotel()),
        ("Park Hyatt Bangkok", "89 Wireless Road, Bangkok 10330", _hotel()),
        ("Park Hyatt Bangkok", "Bangkok 10330", _hotel()),  # a district, not a building
        ("Park Hyatt Bangkok", "Wireless Road, Bangkok", _hotel()),
        ("Holiday Inn", "99 Other Road, Elsewhere", _hotel("Holiday Inn", **NYC)),
        # Same address, different property.
        ("Hilton Garden Inn", BANGKOK, _hotel()),
        ("Holiday Inn", NYC["address"], _hotel("Holiday Inn Express", **NYC)),
        ("Hyatt Place", NYC["address"], _hotel("Hyatt House", **NYC)),
        ("Bangkok Suites", BANGKOK, _hotel("Bangkok Residences")),
        # The hotel's own bar, and missing halves.
        ("Park Hyatt Bangkok", BANGKOK, _hotel(types=("bar", "restaurant"))),
        ("Park Hyatt Bangkok", None, _hotel()),
        (None, BANGKOK, _hotel()),
    ],
)
def test_anything_less_is_refused(name, address, candidate):
    assert choose_match(Place(name=name, address=address), [candidate])[0] is None


def test_two_fitting_results_are_ambiguous():
    match, reason = choose_match(
        Place(name="Park Hyatt Bangkok", address=BANGKOK), [_hotel(), _hotel(place_id="g-2")]
    )
    assert match is None and reason.startswith("ambiguous")


@pytest.fixture
def stay(client, session, make_user, make_trip):
    """An imported stay on a trip: (headers, trip, place id)."""

    def _make(*, source=TripItemSource.EMAIL, kind="lodging"):
        sun = make_user("sun")
        trip = make_trip(sun)
        place = Place(name="Park Hyatt Bangkok", address=BANGKOK, timezone="Asia/Bangkok")
        session.add(place)
        session.commit()
        item = client.post(
            f"/trips/{trip['id']}/items",
            json={"kind": kind, "title": "Stay", "place_id": str(place.id),
                  "starts_at": "2026-04-10T15:00:00", "ends_at": "2026-04-12T11:00:00"},
            headers=sun,
        )
        assert item.status_code == 201, item.text
        session.scalar(select(TripItem).where(TripItem.place_id == place.id)).source = source
        session.commit()
        return sun, trip, str(place.id)

    return _make


def _refresh(client, headers, place_id, **extra):
    response = client.post(
        "/places/refresh", json={"place_ids": [place_id], **extra}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["places"]


def test_opening_the_trip_links_the_stay_and_search_then_uses_it(client, stay, google_places):
    sun, trip, place_id = stay()
    google_places.search_results = [_hotel()]
    itinerary = client.get(f"/trips/{trip['id']}/itinerary", headers=sun).json()
    assert place_id in itinerary["stale_place_ids"]  # so the app does ask

    place = _refresh(client, sun, place_id)[place_id]
    assert place["google_place_id"] == "g-hotel"
    assert (place["latitude"], place["longitude"]) == (13.74, 100.55)
    assert (place["name"], place["address"]) == ("Park Hyatt Bangkok", BANGKOK)  # ours stay
    assert google_places.searches[0]["query"] == f"Park Hyatt Bangkok, {BANGKOK}"

    client.get(
        f"/places/proximity-search/{trip['id']}",
        params={"q": "coffee", "session_token": "s", "date": "2026-04-11"}, headers=sun,
    )
    circle = google_places.autocompletes[-1]["location_bias"]["circle"]
    assert circle["center"] == {"latitude": 13.74, "longitude": 100.55}


THAI_NAME = "โรงแรมพาร์ค ไฮแอท กรุงเทพ"
THAI_ADDRESS = "เซ็นทรัล เอ็มบาสซี 88 ถ. วิทยุ กรุงเทพมหานคร 10330"


def _thai_hotel(google_places) -> dict:
    """The search result, in Thailand, with its Thai name there to be asked for."""
    hotel = _hotel()
    hotel["addressComponents"].append({"longText": "Thailand", "shortText": "TH", "types": ["country"]})
    google_places.native[("g-hotel", "th")] = {
        "id": "g-hotel",
        "displayName": {"text": THAI_NAME, "languageCode": "th"},
        "formattedAddress": THAI_ADDRESS,
    }
    return hotel


def test_linking_a_stay_fetches_its_native_name_and_address(client, stay, google_places):
    sun, _, place_id = stay()
    google_places.search_results = [_thai_hotel(google_places)]

    place = _refresh(client, sun, place_id)[place_id]
    assert google_places.native_calls == [("g-hotel", "th")]
    assert place["names"] == {"en": "Park Hyatt Bangkok", "th": THAI_NAME}
    assert place["addresses"]["th"] == THAI_ADDRESS
    # An older app still gets what the booking said.
    assert (place["name"], place["address"]) == ("Park Hyatt Bangkok", BANGKOK)
    # The address is the booking's, so it stays for every app, with no language.
    new = _refresh(client, sun | {"X-Wravel-API-Version": "2026-12-11"}, place_id)[place_id]
    assert (new["address"], new["address_language"]) == (BANGKOK, None)
    assert google_places.native_calls == [("g-hotel", "th")]  # not asked again


def test_a_stay_linked_without_its_native_name_still_links(client, stay, google_places):
    sun, _, place_id = stay()
    hotel = _thai_hotel(google_places)
    del google_places.native[("g-hotel", "th")]  # Google can't answer in Thai
    google_places.search_results = [hotel]

    place = _refresh(client, sun, place_id)[place_id]
    assert place["google_place_id"] == "g-hotel"
    assert place["names"] == {"en": "Park Hyatt Bangkok"}


def test_a_stay_merged_into_a_place_we_have_asks_for_nothing_more(
    client, session, stay, google_places
):
    sun, _, place_id = stay()
    session.add(Place(name="Park Hyatt Bangkok", google_place_id="g-hotel"))
    session.commit()
    google_places.search_results = [_thai_hotel(google_places)]

    _refresh(client, sun, place_id)
    assert google_places.native_calls == []


def test_an_unmatched_stay_is_asked_about_once_until_it_is_corrected(
    client, admin, stay, google_places
):
    sun, _, place_id = stay()
    google_places.search_results = [_hotel("Some Other Hotel")]
    for extra in ({}, {}, {"refresh_after_days": 0}):
        assert _refresh(client, sun, place_id, **extra)[place_id]["google_place_id"] is None
    assert len(google_places.searches) == 1

    edited = client.patch(
        f"/admin/places/{place_id}", json={"name": "Some Other Hotel"}, headers=admin
    )
    assert edited.status_code == 200, edited.text
    assert _refresh(client, sun, place_id)[place_id]["google_place_id"] == "g-hotel"


def test_a_stay_an_admin_unlinked_is_not_linked_back(client, admin, stay, google_places):
    sun, _, place_id = stay()
    google_places.search_results = [_hotel()]
    _refresh(client, sun, place_id)
    client.patch(f"/admin/places/{place_id}", json={"google_place_id": None}, headers=admin)
    assert _refresh(client, sun, place_id)[place_id]["google_place_id"] is None


def test_a_google_failure_is_tried_again(client, stay, google_places, monkeypatch):
    sun, _, place_id = stay()

    def fail(*args, **kwargs):
        raise GooglePlacesError("down")

    with monkeypatch.context() as patch:
        patch.setattr(google_places, "search_text", fail)
        assert _refresh(client, sun, place_id)[place_id]["google_place_id"] is None
    google_places.search_results = [_hotel()]
    assert _refresh(client, sun, place_id)[place_id]["google_place_id"] == "g-hotel"


def test_a_stay_we_already_have_is_merged_into_it(client, session, stay, google_places):
    sun, trip, place_id = stay()
    keeper = Place(name="Park Hyatt", google_place_id="g-hotel", latitude=13.74, longitude=100.55)
    session.add(keeper)
    session.commit()
    keeper_id = str(keeper.id)
    google_places.search_results = [_hotel()]

    assert _refresh(client, sun, place_id)[place_id]["id"] == keeper_id
    item = client.get(f"/trips/{trip['id']}/items", headers=sun).json()[0]
    assert item["place"]["id"] == keeper_id
    assert session.scalar(select(Place).where(Place.name == "Park Hyatt Bangkok")) is None


@pytest.mark.parametrize(
    "made", [{"source": TripItemSource.MANUAL}, {"kind": "activity"}]
)
def test_only_imported_stays_are_looked_up(client, stay, google_places, made):
    sun, _, place_id = stay(**made)
    google_places.search_results = [_hotel()]
    assert _refresh(client, sun, place_id)[place_id]["google_place_id"] is None
    assert google_places.searches == []
