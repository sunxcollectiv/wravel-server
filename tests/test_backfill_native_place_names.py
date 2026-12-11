"""scripts/backfill_native_place_names.py: existing Google places get their
native name without waiting for a refresh."""

import importlib.util
from pathlib import Path

from app.models import Place
from app.services.google_places import GooglePlacesError

_SCRIPT = Path(__file__).parent.parent / "scripts" / "backfill_native_place_names.py"
_spec = importlib.util.spec_from_file_location("backfill_native_place_names", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def _google_place(session, google_id, name, country, **fields) -> Place:
    """A place as the migration leaves one: English only, marked as Google's."""
    address = f"{name} street, {country}"
    place = Place(
        google_place_id=google_id,
        name=name,
        name_language="en",
        names={"en": name},
        address=address,
        address_language="en",
        addresses={"en": address},
        google_data={
            "id": google_id,
            "displayName": {"text": name, "languageCode": "en"},
            "formattedAddress": address,
            "addressComponents": [
                {"longText": country, "shortText": country, "types": ["country", "political"]}
            ],
        },
    )
    for field, value in fields.items():
        setattr(place, field, value)
    session.add(place)
    session.commit()
    return place


def _native(google_places, google_id, language, name, address="native address") -> None:
    google_places.native[(google_id, language)] = {
        "id": google_id,
        "displayName": {"text": name, "languageCode": language},
        "formattedAddress": address,
    }


def test_it_switches_google_places_to_their_native_name(session, google_places):
    hotel = _google_place(session, "g-jp", "Hotel Kanade Shinjuku", "JP")
    _native(google_places, "g-jp", "ja", "ホテル奏 新宿", "東京都新宿区")

    counts = script.backfill(session, google_places)
    assert counts["switched"] == 1
    assert (hotel.name, hotel.name_language) == ("ホテル奏 新宿", "ja")
    assert hotel.names == {"en": "Hotel Kanade Shinjuku", "ja": "ホテル奏 新宿"}
    assert (hotel.address, hotel.address_language) == ("東京都新宿区", "ja")
    assert google_places.calls == []  # nothing fetched again in English


def test_it_asks_nothing_for_places_with_nothing_to_fetch(session, google_places):
    _google_place(session, "g-us", "Ace Hotel", "US")  # an English-named country
    session.add(Place(name="Imported stay", address="somewhere"))  # no Google id
    session.add(Place(google_place_id="g-stub"))  # never enriched
    session.commit()

    assert script.backfill(session, google_places)["to_fetch"] == 0
    assert google_places.native_calls == []


def test_running_it_again_fetches_only_what_is_left(session, google_places):
    _google_place(session, "g-jp", "Hotel Kanade Shinjuku", "JP")
    _native(google_places, "g-jp", "ja", "ホテル奏 新宿")

    script.backfill(session, google_places)
    assert script.backfill(session, google_places)["to_fetch"] == 0
    assert google_places.native_calls == [("g-jp", "ja")]


def test_a_dry_run_counts_and_asks_google_nothing(session, google_places):
    hotel = _google_place(session, "g-jp", "Hotel Kanade Shinjuku", "JP")

    counts = script.backfill(session, google_places, dry_run=True)
    assert counts["to_fetch"] == 1
    assert google_places.native_calls == []
    assert hotel.name == "Hotel Kanade Shinjuku"


def test_a_name_that_is_ours_is_kept_with_googles_beside_it(session, google_places):
    stay = _google_place(session, "g-th", "Park Hyatt Bangkok Hotel", "TH")
    stay.name, stay.name_language = "Park Hyatt Bangkok", None  # as the booking printed it
    session.commit()
    _native(google_places, "g-th", "th", "พาร์ค ไฮแอท กรุงเทพ")

    counts = script.backfill(session, google_places)
    assert (counts["switched"], counts["kept"]) == (0, 1)
    assert (stay.name, stay.name_language) == ("Park Hyatt Bangkok", None)
    assert stay.names["th"] == "พาร์ค ไฮแอท กรุงเทพ"


def test_airports_are_left_out_unless_asked_for(session, google_places):
    airport = _google_place(
        session, "g-nrt", "Narita International Airport", "JP", category="airport", code="NRT"
    )
    _native(google_places, "g-nrt", "ja", "成田国際空港")

    assert script.backfill(session, google_places)["to_fetch"] == 0
    assert script.backfill(session, google_places, airports=True)["to_fetch"] == 1
    assert airport.names["ja"] == "成田国際空港"


def test_a_place_google_no_longer_knows_is_reported_and_passed_over(session, google_places):
    _google_place(session, "g-gone", "Closed Ryokan", "JP")  # no native answer registered
    hotel = _google_place(session, "g-jp", "Hotel Kanade Shinjuku", "JP")
    _native(google_places, "g-jp", "ja", "ホテル奏 新宿")

    counts = script.backfill(session, google_places)
    assert (counts["unknown"], counts["switched"]) == (1, 1)
    assert hotel.name == "ホテル奏 新宿"


def test_it_stops_when_google_is_unreachable(session, google_places, monkeypatch):
    for number in range(8):
        _google_place(session, f"g-{number}", f"Hotel {number}", "JP")

    def down(*args, **kwargs):
        raise GooglePlacesError("Google Places request failed: no network")

    monkeypatch.setattr(google_places, "fetch_place", down)
    counts = script.backfill(session, google_places)
    assert counts["failed"] == script.MAX_FAILURES_IN_A_ROW
