"""An imported stay checks in 90 minutes after its people land that day, so a
fresh import never puts the hotel before the flight that gets them there."""
import pytest

from app.services.mail_extraction import (
    ExtractedItem,
    ExtractedLodging,
    ExtractedPlace,
    ExtractedSegment,
    Extraction,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _flight_item(lands: str) -> ExtractedItem:
    return ExtractedItem(
        kind="transit", transit_mode="flight", title="Flight LAX to Tokyo",
        confirmation_number="ABC123",
        segments=[ExtractedSegment(
            transit_mode="flight", carrier="ANA", flight_number="NH105",
            start_local="2026-04-09T11:00", start_timezone="America/Los_Angeles",
            end_local=lands, end_timezone="Asia/Tokyo",
            origin=ExtractedPlace(name="LAX", iata_code="LAX", city="Los Angeles"),
            destination=ExtractedPlace(name="HND", iata_code="HND", city="Tokyo"),
        )],
    )


# Booked from 15:00 on the 10th, the conventional check-in.
STAY_ITEM = ExtractedItem(
    kind="lodging", title="Hotel Tokyo", confirmation_number="H123",
    start_local="2026-04-10T15:00", start_timezone="Asia/Tokyo",
    end_local="2026-04-13T11:00", end_timezone="Asia/Tokyo",
    place=ExtractedPlace(name="Hotel Tokyo", city="Tokyo"),
    lodging=ExtractedLodging(property_type="hotel", guests=1),
)


def _flight(lands: str = "2026-04-10T17:30") -> Extraction:
    return Extraction(category="flight", confidence=0.95, summary="Flight", items=[_flight_item(lands)])


STAY = Extraction(category="lodging", confidence=0.9, summary="Hotel", items=[STAY_ITEM])


def _upload(client, image_extractor, uploader, extraction, outcome="placed") -> None:
    image_extractor.result = extraction
    response = client.post(
        "/received/images/process", files={"file": ("b.png", PNG, "image/png")}, headers=uploader
    )
    assert response.status_code == 201 and response.json()["outcome"] == outcome, response.text


def _check_in(client, trip, viewer) -> str:
    items = client.get(f"/trips/{trip['id']}/items", headers=viewer).json()
    [stay] = [item for item in items if item["kind"] == "lodging"]
    return stay["starts_at"]


def test_a_stay_checks_in_90_minutes_after_its_guest_lands(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _flight(lands="2026-04-10T17:30"))
    _upload(client, image_extractor, sun, STAY)
    assert _check_in(client, trip, sun) == "2026-04-10T19:00:00"


def test_an_early_landing_checks_in_early_too(client, make_user, make_trip, image_extractor):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _flight(lands="2026-04-10T08:00"))
    _upload(client, image_extractor, sun, STAY)
    assert _check_in(client, trip, sun) == "2026-04-10T09:30:00"


def test_a_late_landing_still_checks_in_that_day(client, make_user, make_trip, image_extractor):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _flight(lands="2026-04-10T23:15"))
    _upload(client, image_extractor, sun, STAY)
    assert _check_in(client, trip, sun) == "2026-04-10T23:59:00"


def test_a_stay_booked_with_its_flight_checks_in_after_it(
    client, make_user, make_trip, image_extractor
):
    # One booking, the stay listed first: the flight is placed before it.
    sun = make_user("sun")
    trip = make_trip(sun)
    package = Extraction(
        category="other", confidence=0.9, summary="Package",
        items=[STAY_ITEM, _flight_item("2026-04-10T17:30")],
    )
    _upload(client, image_extractor, sun, package)
    assert _check_in(client, trip, sun) == "2026-04-10T19:00:00"


def test_someone_elses_landing_doesnt_move_the_stay(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    _upload(client, image_extractor, bob, _flight())  # Bob's flight, just for him
    _upload(client, image_extractor, sun, STAY)  # Sun's stay, just for her
    assert _check_in(client, trip, sun) == "2026-04-10T15:00:00"


def test_a_landing_on_another_day_doesnt_move_the_stay(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _flight(lands="2026-04-11T08:00"))
    _upload(client, image_extractor, sun, STAY)
    assert _check_in(client, trip, sun) == "2026-04-10T15:00:00"


def test_a_flight_imported_after_the_stay_leaves_it_alone(
    client, make_user, make_trip, image_extractor
):
    # Set once, on the stay's own import; nothing follows the flight.
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, STAY)
    _upload(client, image_extractor, sun, _flight())
    assert _check_in(client, trip, sun) == "2026-04-10T15:00:00"


def test_returning_a_rental_car_that_day_doesnt_move_the_stay(
    client, make_user, make_trip, image_extractor
):
    # A rental's end is its drop-off, not a landing.
    sun = make_user("sun")
    trip = make_trip(sun)
    rental = Extraction(
        category="car_rental", confidence=0.9, summary="Car",
        items=[ExtractedItem(
            kind="transit", transit_mode="car_rental", title="Car hire",
            segments=[ExtractedSegment(
                transit_mode="car_rental",
                start_local="2026-04-09T10:00", start_timezone="Asia/Tokyo",
                end_local="2026-04-10T17:30", end_timezone="Asia/Tokyo",
                origin=ExtractedPlace(name="Narita rental desk", city="Narita"),
                destination=ExtractedPlace(name="Tokyo rental desk", city="Tokyo"),
            )],
        )],
    )
    _upload(client, image_extractor, sun, rental)
    _upload(client, image_extractor, sun, STAY)
    assert _check_in(client, trip, sun) == "2026-04-10T15:00:00"


# --- the night before the trip (04-09 .. 04-15) ---


def _eve_stay(starts: str = "2026-04-08T15:00") -> ExtractedItem:
    return STAY_ITEM.model_copy(update={"start_local": starts})


def _eve_flight(lands: str) -> ExtractedItem:
    flight = _flight_item(lands)
    segment = flight.segments[0].model_copy(update={"start_local": "2026-04-07T17:00"})
    return flight.model_copy(update={"segments": [segment]})


def _booking(*items: ExtractedItem) -> Extraction:
    return Extraction(category="other", confidence=0.9, summary="Booking", items=list(items))


@pytest.mark.parametrize("starts", ["2026-04-08T15:00", "2026-04-08"])
def test_a_stay_the_night_before_follows_a_late_flight_on_the_trip(
    client, make_user, make_trip, image_extractor, starts
):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _booking(_eve_flight("2026-04-08T21:30")))
    _upload(client, image_extractor, sun, _booking(_eve_stay(starts)))
    assert _check_in(client, trip, sun) == "2026-04-08T23:00:00"


def test_a_stay_the_night_before_follows_a_late_flight_in_its_booking(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    package = _booking(_eve_stay(), _eve_flight("2026-04-08T23:00"))
    _upload(client, image_extractor, sun, package)
    assert _check_in(client, trip, sun) == "2026-04-08T23:59:00"


def test_a_stay_the_night_before_needs_a_late_flight(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    make_trip(sun)
    _upload(client, image_extractor, sun, _booking(_eve_stay()), outcome="no_match")
    # A flight landing too early for the trip takes the stay down with it.
    early = _booking(_eve_stay(), _eve_flight("2026-04-08T20:00"))
    _upload(client, image_extractor, sun, early, outcome="no_match")
    # So does one leaving late with no landing time: it lands nowhere we know.
    unknown = _eve_flight("2026-04-08T23:00")
    unknown = unknown.model_copy(update={"segments": [unknown.segments[0].model_copy(
        update={"start_local": "2026-04-08T22:00", "end_local": None}
    )]})
    _upload(client, image_extractor, sun, _booking(_eve_stay(), unknown), outcome="no_match")


def test_someone_elses_late_flight_doesnt_place_the_stay(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    _upload(client, image_extractor, bob, _booking(_eve_flight("2026-04-08T21:30")))
    _upload(client, image_extractor, sun, _booking(_eve_stay()), outcome="no_match")


def test_a_stay_goes_to_the_trip_its_guests_flight_is_on(
    client, make_user, make_trip, image_extractor
):
    # Two trips starting the same day: the older one has no late flight.
    sun = make_user("sun")
    make_trip(sun)
    newer = make_trip(sun)
    flight = client.post(f"/trips/{newer['id']}/items", headers=sun, json={
        "kind": "transit", "title": "Flight",
        "starts_at": "2026-04-08T17:00:00", "ends_at": "2026-04-08T22:00:00",
    })
    assert flight.status_code == 201, flight.text
    _upload(client, image_extractor, sun, _booking(_eve_stay()))
    assert _check_in(client, newer, sun) == "2026-04-08T23:30:00"
