"""Trip-aware place autocomplete: where the search is biased, from what the
trip knows, and that it is only ever a bias."""

import json
import uuid
from datetime import timedelta

import httpx
import pytest

from app.models import Area, Place
from app.services.google_places import AUTOCOMPLETE_URL, GooglePlacesClient
from app.services.search_bias import LatLng, SearchBias, _longitude_cover

SHINJUKU = (35.6938, 139.7034)
ASAKUSA = (35.7148, 139.7967)  # ~9 km from Shinjuku
YOKOHAMA = (35.4437, 139.6380)  # ~28 km
KYOTO = (35.0116, 135.7681)  # ~370 km
SEOUL = (37.5665, 126.9780)

TOKYO_VIEWPORT = {
    "low": {"latitude": 35.5, "longitude": 139.5},
    "high": {"latitude": 35.9, "longitude": 139.9},
}
KANTO_VIEWPORT = {
    "low": {"latitude": 35.0, "longitude": 139.0},
    "high": {"latitude": 36.5, "longitude": 140.5},
}
JAPAN_VIEWPORT = {
    "low": {"latitude": 24.0, "longitude": 122.9},
    "high": {"latitude": 45.6, "longitude": 153.9},
}
KOREA_VIEWPORT = {
    "low": {"latitude": 33.1, "longitude": 124.6},
    "high": {"latitude": 38.6, "longitude": 131.9},
}


@pytest.fixture
def spot(session):
    def _make(name: str, at: tuple[float, float]) -> str:
        place = Place(name=name, latitude=at[0], longitude=at[1], timezone="Asia/Tokyo")
        session.add(place)
        session.commit()
        return str(place.id)

    return _make


@pytest.fixture
def area(session, clock):
    def _make(name: str, viewport: dict | None, *, age_days: int = 0) -> str:
        record = Area(
            name=name,
            kind="city",
            viewport=viewport,
            geo_fetched_at=clock.now - timedelta(days=age_days),
        )
        session.add(record)
        session.commit()
        return str(record.id)

    return _make


@pytest.fixture
def add_item(client):
    def _add(trip, headers, **fields) -> dict:
        response = client.post(f"/trips/{trip['id']}/items", json=fields, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    return _add


@pytest.fixture
def search(client, google_places):
    """Runs an autocomplete and returns the bias the server handed Google."""

    def _search(trip, headers, **params) -> dict:
        response = client.get(
            f"/places/proximity-search/{trip['id']}",
            params={"q": "ramen", "session_token": "sess-1", **params},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        return google_places.autocompletes[-1]

    return _search


def _circle(call: dict) -> tuple[float, float, float]:
    circle = call["location_bias"]["circle"]
    return circle["center"]["latitude"], circle["center"]["longitude"], circle["radius"]


def _stay(add_item, trip, headers, place_id, check_in, check_out):
    return add_item(
        trip, headers, kind="lodging", place_id=place_id,
        starts_at=f"{check_in}T15:00:00", ends_at=f"{check_out}T11:00:00",
    )


def test_a_night_booked_biases_to_the_stay(make_user, make_trip, spot, add_item, search):
    sun = make_user("sun")
    trip = make_trip(sun)
    hotel = spot("Shinjuku hotel", SHINJUKU)
    _stay(add_item, trip, sun, hotel, "2026-04-10", "2026-04-12")

    call = search(trip, sun, date="2026-04-11")
    assert _circle(call) == (*SHINJUKU, 20_000)
    assert call["origin"] == {"latitude": SHINJUKU[0], "longitude": SHINJUKU[1]}
    assert call["session_token"] == "sess-1"


def test_the_days_other_stops_widen_the_circle_up_to_the_cap(
    make_user, make_trip, spot, add_item, search
):
    sun = make_user("sun")
    trip = make_trip(sun)
    _stay(add_item, trip, sun, spot("Shinjuku hotel", SHINJUKU), "2026-04-10", "2026-04-12")
    add_item(trip, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-11T10:00:00")
    add_item(trip, sun, kind="activity", place_id=spot("Yokohama", YOKOHAMA),
             starts_at="2026-04-11T14:00:00")
    # Too far to be part of the day's neighbourhood: ignored, not widening.
    add_item(trip, sun, kind="activity", place_id=spot("Kyoto", KYOTO),
             starts_at="2026-04-11T20:00:00")

    lat, lng, radius = _circle(search(trip, sun, date="2026-04-11"))
    assert (lat, lng) == SHINJUKU
    assert 27_000 < radius < 30_000  # out to Yokohama, not to Kyoto


def test_a_travel_day_biases_to_where_the_user_sleeps(
    make_user, make_trip, spot, add_item, search
):
    sun = make_user("sun")
    trip = make_trip(sun)
    add_item(trip, sun, kind="transit", place_id=spot("Tokyo Station", SHINJUKU),
             end_place_id=spot("Kyoto Station", KYOTO),
             starts_at="2026-04-12T09:00:00", ends_at="2026-04-12T11:15:00")
    _stay(add_item, trip, sun, spot("Kyoto ryokan", KYOTO), "2026-04-12", "2026-04-14")
    add_item(trip, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-12T07:00:00")

    call = search(trip, sun, date="2026-04-12")
    assert _circle(call)[:2] == KYOTO


def test_without_a_stay_the_days_latest_stop_wins(make_user, make_trip, spot, add_item, search):
    sun = make_user("sun")
    trip = make_trip(sun)
    add_item(trip, sun, kind="transit", place_id=spot("Tokyo Station", SHINJUKU),
             end_place_id=spot("Kyoto Station", KYOTO),
             starts_at="2026-04-12T09:00:00", ends_at="2026-04-12T11:15:00")

    assert _circle(search(trip, sun, date="2026-04-12"))[:2] == KYOTO


def test_an_empty_day_borrows_from_the_day_before(make_user, make_trip, spot, add_item, search):
    sun = make_user("sun")
    trip = make_trip(sun)
    add_item(trip, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-10T10:00:00")

    assert _circle(search(trip, sun, date="2026-04-11")) == (*ASAKUSA, 50_000)
    # The day after counts too, when there's nothing the day before.
    assert _circle(search(trip, sun, date="2026-04-09")) == (*ASAKUSA, 50_000)


def test_days_before_a_flight_are_at_its_departure_end(
    make_user, make_trip, spot, add_item, search
):
    """A later day lends where it starts, an earlier one where it ended."""
    sun = make_user("sun")
    trip = make_trip(sun, end_date="2026-04-25")
    add_item(trip, sun, kind="transit", place_id=spot("Kyoto airport", KYOTO),
             end_place_id=spot("Seoul airport", SEOUL),
             starts_at="2026-04-15T09:00:00", ends_at="2026-04-15T11:00:00")
    _stay(add_item, trip, sun, spot("Seoul hotel", SEOUL), "2026-04-15", "2026-04-17")

    # The day before, and further back, both still in Kyoto.
    assert _circle(search(trip, sun, date="2026-04-14")) == (*KYOTO, 50_000)
    assert _circle(search(trip, sun, date="2026-04-11")) == (*KYOTO, 50_000)
    # On the day and after it, where the user sleeps.
    assert _circle(search(trip, sun, date="2026-04-15"))[:2] == SEOUL
    assert _circle(search(trip, sun, date="2026-04-18"))[:2] == SEOUL
    assert _circle(search(trip, sun, date="2026-04-20"))[:2] == SEOUL


def test_a_flight_landing_before_it_left_by_the_clock_keeps_its_direction(
    client, session, make_user, make_trip, spot, add_item, search
):
    """Tokyo 17:00 to Los Angeles lands at 10:00 the same day, by the clock."""
    sun = make_user("sun")
    trip = make_trip(sun, end_date="2026-04-25")
    lax = spot("LAX", (33.94, -118.40))
    session.get(Place, uuid.UUID(lax)).timezone = "America/Los_Angeles"
    session.commit()
    add_item(trip, sun, kind="transit", place_id=spot("Haneda", SHINJUKU), end_place_id=lax,
             starts_at="2026-04-15T17:00:00", start_timezone="Asia/Tokyo",
             ends_at="2026-04-15T10:00:00", end_timezone="America/Los_Angeles")
    # After landing, though earlier by the clock than the departure.
    add_item(trip, sun, kind="activity", place_id=spot("LA lunch", (34.05, -118.24)),
             starts_at="2026-04-15T14:00:00")

    assert _circle(search(trip, sun, date="2026-04-14"))[:2] == SHINJUKU
    assert _circle(search(trip, sun, date="2026-04-15"))[:2] == (33.94, -118.40)
    assert _circle(search(trip, sun, date="2026-04-16"))[:2] == (33.94, -118.40)


def test_connecting_legs_go_first_departure_to_last_arrival(
    client, session, make_user, make_trip, spot, add_item, search
):
    """Bangkok, Vancouver, Newark in a day: Vancouver is the earliest by the
    clock, and is neither where the day starts nor where it ends."""
    sun = make_user("sun")
    trip = make_trip(sun, end_date="2026-04-25")
    bkk, yvr, ewr = (13.68, 100.75), (49.19, -123.18), (40.69, -74.18)
    middle = spot("YVR", yvr)
    add_item(trip, sun, kind="transit", segments=[
        {"place_id": spot("BKK", bkk), "end_place_id": middle,
         "starts_at": "2026-04-15T08:25:00", "start_timezone": "Asia/Bangkok",
         "ends_at": "2026-04-15T07:40:00", "end_timezone": "America/Vancouver"},
        {"place_id": middle, "end_place_id": spot("EWR", ewr),
         "starts_at": "2026-04-15T09:45:00", "start_timezone": "America/Vancouver",
         "ends_at": "2026-04-15T16:49:00", "end_timezone": "America/New_York"},
    ])

    assert _circle(search(trip, sun, date="2026-04-12"))[:2] == bkk
    assert _circle(search(trip, sun, date="2026-04-14"))[:2] == bkk
    assert _circle(search(trip, sun, date="2026-04-15"))[:2] == ewr
    assert _circle(search(trip, sun, date="2026-04-18"))[:2] == ewr


def test_without_areas_the_nearest_booked_day_is_used_however_far(
    make_user, make_trip, spot, add_item, area, search
):
    sun = make_user("sun")
    trip = make_trip(sun, end_date="2026-04-20")
    add_item(trip, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-10T10:00:00")
    _stay(add_item, trip, sun, spot("Kyoto inn", KYOTO), "2026-04-16", "2026-04-18")

    near = search(trip, sun, date="2026-04-13")
    assert near["location_bias"] == {
        "circle": {"center": {"latitude": ASAKUSA[0], "longitude": ASAKUSA[1]}, "radius": 50_000}
    }
    assert _circle(search(trip, sun, date="2026-04-14"))[:2] == KYOTO
    # Equally far both ways: the earlier day, where the user comes from.
    assert _circle(search(trip, sun, date="2026-04-13", lat=SEOUL[0], lng=SEOUL[1]))[:2] == ASAKUSA
    # Located areas still come first, so a second country isn't pinned to the first.
    located = make_trip(sun, area_ids=[area("Japan", JAPAN_VIEWPORT)])
    add_item(located, sun, kind="activity", place_id=spot("Asakusa 2", ASAKUSA),
             starts_at="2026-04-10T10:00:00")
    assert search(located, sun, date="2026-04-15")["location_bias"] == {"rectangle": JAPAN_VIEWPORT}


def test_the_days_own_place_is_used_when_nothing_is_booked(
    client, make_user, make_trip, spot, search
):
    sun = make_user("sun")
    trip = make_trip(sun)
    kyoto = spot("Kyoto", KYOTO)
    day = client.patch(f"/trips/{trip['id']}/days/2026-04-12", json={"place_id": kyoto},
                       headers=sun)
    assert day.status_code == 200, day.text

    assert _circle(search(trip, sun, date="2026-04-12")) == (*KYOTO, 20_000)


def test_a_second_country_with_nothing_booked_is_not_pinned_to_the_first(
    make_user, make_trip, spot, area, add_item, search
):
    """Japan, then Korea, with only Japan booked so far. Searching on a Korea
    day must not prefer Tokyo: the bias is one box over both countries."""
    sun = make_user("sun")
    trip = make_trip(
        sun, end_date="2026-04-20",
        area_ids=[area("Japan", JAPAN_VIEWPORT), area("South Korea", KOREA_VIEWPORT)],
    )
    _stay(add_item, trip, sun, spot("Shinjuku hotel", SHINJUKU), "2026-04-09", "2026-04-14")

    box = search(trip, sun, date="2026-04-18")["location_bias"]["rectangle"]
    assert box == {
        "low": {"latitude": 24.0, "longitude": 122.9},
        "high": {"latitude": 45.6, "longitude": 153.9},
    }
    for lat, lng in (SEOUL, SHINJUKU):
        assert box["low"]["latitude"] <= lat <= box["high"]["latitude"]
        assert box["low"]["longitude"] <= lng <= box["high"]["longitude"]


def test_without_a_date_the_trips_areas_are_the_bias(make_user, make_trip, area, search):
    sun = make_user("sun")
    trip = make_trip(sun, area_ids=[area("Tokyo", TOKYO_VIEWPORT), area("Kanto", KANTO_VIEWPORT)])

    call = search(trip, sun)
    # One box around both.
    assert call["location_bias"] == {"rectangle": KANTO_VIEWPORT}
    assert call["origin"] == {"latitude": 35.75, "longitude": 139.75}

    # However wide: a whole country still beats ranking by the server's city.
    country = make_trip(sun, area_ids=[area("Japan", JAPAN_VIEWPORT)])
    assert search(country, sun)["location_bias"] == {"rectangle": JAPAN_VIEWPORT}


def test_areas_not_located_or_out_of_date_are_left_out(make_user, make_trip, area, search):
    sun = make_user("sun")
    partly = make_trip(sun, area_ids=[area("Tokyo", TOKYO_VIEWPORT), area("Nowhere", None)])
    assert search(partly, sun)["location_bias"] == {"rectangle": TOKYO_VIEWPORT}

    # Past Google's 30-day caching limit, the coordinates can't be used.
    expired = make_trip(sun, area_ids=[area("Old Tokyo", TOKYO_VIEWPORT, age_days=31)])
    assert search(expired, sun)["location_bias"] is None


def test_the_device_is_the_last_resort(client, make_user, make_trip, spot, add_item, area, search):
    sun = make_user("sun")
    here = {"lat": SEOUL[0], "lng": SEOUL[1]}
    bare = make_trip(sun)
    assert _circle(search(bare, sun, **here)) == (*SEOUL, 50_000)

    # Anything the trip knows comes first.
    located = make_trip(sun, area_ids=[area("Tokyo", TOKYO_VIEWPORT)])
    assert search(located, sun, **here)["location_bias"] == {"rectangle": TOKYO_VIEWPORT}
    add_item(bare, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-10T10:00:00")
    assert _circle(search(bare, sun, date="2026-04-10", **here))[:2] == ASAKUSA

    url = f"/places/proximity-search/{bare['id']}"
    half = {"q": "ramen", "session_token": "s", "lat": SEOUL[0]}
    assert client.get(url, params=half, headers=sun).status_code == 422


@pytest.mark.parametrize(
    ("spans", "cover"),
    [
        # Plain spans: min to max.
        ([(122.9, 153.9), (124.6, 131.9)], (122.9, 153.9)),
        # Fiji crosses the antimeridian; Samoa sits just east of it.
        ([(177.0, -178.0), (-172.8, -171.4)], (177.0, 188.6)),
        # Far apart the short way round, near the long way: the short way wins.
        ([(170.0, 175.0), (-175.0, -170.0)], (170.0, 190.0)),
        # Spans wrapping the whole globe cover nothing useful.
        ([(-180.0, 180.0)], None),
    ],
)
def test_longitude_cover(spans, cover):
    found = _longitude_cover(spans)
    if cover is None:
        assert found is None
    else:
        assert found == pytest.approx(cover)


def test_an_area_box_across_the_antimeridian(make_user, make_trip, area, search):
    sun = make_user("sun")
    fiji = {"low": {"latitude": -21.0, "longitude": 177.0},
            "high": {"latitude": -12.5, "longitude": -178.0}}
    samoa = {"low": {"latitude": -14.1, "longitude": -172.8},
             "high": {"latitude": -13.4, "longitude": -171.4}}
    trip = make_trip(sun, area_ids=[area("Fiji", fiji), area("Samoa", samoa)])

    call = search(trip, sun)
    box = call["location_bias"]["rectangle"]
    assert box["low"] == {"latitude": -21.0, "longitude": 177.0}
    assert box["high"]["latitude"] == -12.5
    assert box["high"]["longitude"] == pytest.approx(-171.4)
    assert call["origin"]["longitude"] == pytest.approx(-177.2)


def test_the_item_being_edited_gives_the_date_but_not_the_place(
    make_user, make_trip, spot, add_item, search
):
    sun = make_user("sun")
    trip = make_trip(sun)
    add_item(trip, sun, kind="activity", place_id=spot("Asakusa", ASAKUSA),
             starts_at="2026-04-11T09:00:00")
    # Later in the day, so it would be the day's main stop if it counted.
    wrong = add_item(trip, sun, kind="activity", place_id=spot("Kyoto", KYOTO),
                     starts_at="2026-04-11T18:00:00")
    assert _circle(search(trip, sun, date="2026-04-11"))[:2] == KYOTO

    # The activity is being changed: its own place doesn't count, its date does.
    assert _circle(search(trip, sun, item_id=wrong["id"])) == (*ASAKUSA, 20_000)


@pytest.mark.parametrize("visibility", ["private", "closed"])
def test_items_whose_place_is_hidden_are_not_evidence(
    client, make_user, make_trip, add_member, spot, add_item, search, visibility
):
    sun, moon = make_user("sun"), make_user("moon")
    trip = make_trip(sun)
    add_member(trip["id"], sun, moon)
    add_item(trip, sun, kind="activity", place_id=spot("Kyoto", KYOTO), visibility=visibility,
             starts_at="2026-04-11T10:00:00")

    # On the day, beside it, or far from it.
    for day in ("2026-04-11", "2026-04-12", "2026-04-15"):
        call = search(trip, moon, date=day)
        assert call["location_bias"] is None and call["origin"] is None
    assert _circle(search(trip, sun, date="2026-04-11"))[:2] == KYOTO


def test_predictions_are_returned_in_our_shape(client, make_user, make_trip, google_places):
    sun = make_user("sun")
    trip = make_trip(sun)
    google_places.predictions = [
        {
            "placeId": "g-ichiran",
            "text": {"text": "Ichiran Shinjuku, Tokyo, Japan"},
            "structuredFormat": {
                "mainText": {"text": "Ichiran Shinjuku"},
                "secondaryText": {"text": "Tokyo, Japan"},
            },
            "types": ["ramen_restaurant", "restaurant"],
            "distanceMeters": 412,
        },
        {"placeId": "g-bare", "text": {"text": "Somewhere"}},
    ]
    response = client.get(
        f"/places/proximity-search/{trip['id']}",
        params={"q": "ichiran", "session_token": "s", "types": ["restaurant"]},
        headers=sun,
    )
    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "source": "google",
            "google_place_id": "g-ichiran",
            "name": "Ichiran Shinjuku",
            "secondary_text": "Tokyo, Japan",
            "types": ["ramen_restaurant", "restaurant"],
            "distance_m": 412,
        },
        {
            "source": "google",
            "google_place_id": "g-bare",
            "name": "Somewhere",
            "secondary_text": None,
            "types": [],
            "distance_m": None,
        },
    ]
    assert google_places.autocompletes[-1]["included_primary_types"] == ["restaurant"]


def test_autocomplete_access_and_validation(client, make_user, make_trip):
    sun, stranger = make_user("sun"), make_user("stranger")
    trip = make_trip(sun)
    url = f"/places/proximity-search/{trip['id']}"
    params = {"q": "ramen", "session_token": "s"}

    assert client.get(url, params=params).status_code == 401
    assert client.get(url, params=params, headers=stranger).status_code == 404
    assert client.get(url, params={"session_token": "s"}, headers=sun).status_code == 422
    assert client.get(url, params={"q": "ramen"}, headers=sun).status_code == 422
    unknown = {**params, "item_id": "00000000-0000-0000-0000-000000000000"}
    assert client.get(url, params=unknown, headers=sun).status_code == 404


def test_autocomplete_without_a_key_is_503(client, make_user, make_trip):
    from app.main import app
    from app.services.google_places import get_google_places_client

    sun = make_user("sun")
    trip = make_trip(sun)
    app.dependency_overrides[get_google_places_client] = lambda: GooglePlacesClient(api_key=None)
    response = client.get(
        f"/places/proximity-search/{trip['id']}",
        params={"q": "ramen", "session_token": "s"},
        headers=sun,
    )
    assert response.status_code == 503


def test_picking_a_result_passes_the_session_token_on(client, make_user, google_places):
    sun = make_user("sun")
    google_places.places["g-ichiran"] = {"id": "g-ichiran", "displayName": {"text": "Ichiran"}}
    response = client.post(
        "/places", json={"google_place_id": "g-ichiran", "session_token": "sess-1"}, headers=sun
    )
    assert response.status_code == 201, response.text
    assert google_places.session_tokens == ["sess-1"]


# --- the real client, against a stubbed transport ---


def _client(handler) -> GooglePlacesClient:
    return GooglePlacesClient("test-key", http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_autocomplete_request_biases_and_never_restricts():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["mask"] = request.headers["X-Goog-FieldMask"]
        return httpx.Response(
            200,
            json={"suggestions": [
                {"placePrediction": {"placeId": "g-1"}},
                {"queryPrediction": {"text": {"text": "ramen near me"}}},
            ]},
        )

    bias = SearchBias(source="stay", origin=LatLng(*SHINJUKU), radius_m=20_000)
    found = _client(handler).autocomplete(
        "ramen",
        location_bias=bias.location_bias(),
        origin=bias.origin.as_google(),
        session_token="sess-1",
    )
    assert found == [{"placeId": "g-1"}]
    assert seen["url"] == AUTOCOMPLETE_URL
    assert seen["body"] == {
        "input": "ramen",
        "languageCode": "en",
        "locationBias": {
            "circle": {"center": {"latitude": SHINJUKU[0], "longitude": SHINJUKU[1]},
                       "radius": 20_000},
        },
        "origin": {"latitude": SHINJUKU[0], "longitude": SHINJUKU[1]},
        "sessionToken": "sess-1",
    }
    assert "locationRestriction" not in seen["body"]
    assert "includedRegionCodes" not in seen["body"]
    assert "distanceMeters" in seen["mask"]


def test_place_details_carries_the_session_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "g-1"})

    _client(handler).fetch_place("g-1", session_token="sess-1")
    assert seen["params"] == {"languageCode": "en", "sessionToken": "sess-1"}
    _client(handler).fetch_place("g-1")
    assert seen["params"] == {"languageCode": "en"}


# --- geocoding areas (admin) ---


def test_geocoding_areas_fills_and_stamps_them(client, session, admin, google_places, clock):
    japan = Area(name="Japan", kind="country")
    kyoto = Area(name="Kyoto", kind="city", parent=japan)
    atlantis = Area(name="Atlantis", kind="city")
    session.add_all([japan, kyoto, atlantis])
    session.commit()
    google_places.geocodes = {
        "Kyoto, Japan": {
            "id": "g-kyoto",
            "location": {"latitude": KYOTO[0], "longitude": KYOTO[1]},
            "viewport": TOKYO_VIEWPORT,
        },
        "Japan": {"id": "g-japan", "location": {"latitude": 36, "longitude": 138},
                  "viewport": JAPAN_VIEWPORT},
    }

    ids = [str(kyoto.id), str(atlantis.id)]
    response = client.post("/admin/areas/geocode", json={"area_ids": ids}, headers=admin)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["geocoded"], body["not_found"], body["failed"]) == (1, 1, 0)
    session.refresh(kyoto)
    session.refresh(atlantis)
    assert (kyoto.google_place_id, kyoto.latitude, kyoto.viewport) == (
        "g-kyoto", KYOTO[0], TOKYO_VIEWPORT
    )
    assert kyoto.geo_fetched_at == clock.now
    # Not found is remembered, so it isn't asked again until due.
    assert atlantis.viewport is None and atlantis.geo_fetched_at == clock.now

    # Recently done areas are skipped unless forced.
    google_places.geocoded.clear()
    client.post("/admin/areas/geocode", json={"area_ids": ids}, headers=admin)
    assert google_places.geocoded == []
    client.post("/admin/areas/geocode", json={"area_ids": ids, "force": True}, headers=admin)
    assert sorted(google_places.geocoded) == ["Atlantis", "Kyoto, Japan"]

    # Without ids it takes whatever is due, here just Japan, and only if it's ours.
    google_places.geocoded.clear()
    response = client.post("/admin/areas/geocode", json={"limit": 200}, headers=admin)
    assert "Japan" in google_places.geocoded
    assert "Kyoto, Japan" not in google_places.geocoded
    assert response.json()["remaining"] == 0


def test_geocoding_areas_is_admin_only(client, make_user):
    sun = make_user("sun")
    assert client.post("/admin/areas/geocode", json={}, headers=sun).status_code == 403
