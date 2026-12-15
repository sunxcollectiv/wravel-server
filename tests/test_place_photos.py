"""Our own photos of places: adding them, saying where they are from, picking
the cover, and the apps being sent that cover in place of Google's."""

import io
import uuid
from datetime import UTC, datetime

import pytest
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.models import Place, PlacePhoto
from app.services.airport_linking import merge_places
from app.services.place_photos import (
    MAX_SIDE_PX,
    MAX_UPLOAD_BYTES,
    PhotoNotAnImage,
    PhotoRejected,
    PhotoTooLarge,
    process_upload,
)

VENUE_PAGE = "https://katzsdelicatessen.com/location"


def image_bytes(
    size: tuple[int, int] = (1200, 800),
    *,
    format: str = "JPEG",
    color: str | tuple[int, ...] = "tomato",
    mode: str = "RGB",
    **save: object,
) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format=format, **save)
    return out.getvalue()


def opened(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


@pytest.fixture
def place(session) -> Place:
    place = Place(name="Katz's Delicatessen", address="205 E Houston St, New York")
    session.add(place)
    session.commit()
    return place


@pytest.fixture
def add_photo(client, admin, place):
    """Adds a photo through the admin API and returns the response."""

    def _add(data: bytes | None = None, *, to: uuid.UUID | None = None, **fields: str):
        fields = {"source_type": "internal", **fields}
        return client.post(
            f"/admin/places/{to or place.id}/photos",
            files={"file": ("photo.jpg", data or image_bytes(), "image/jpeg")},
            data=fields,
            headers=admin,
        )

    return _add


def set_cover(client, admin, place_id, photo_id):
    response = client.put(
        f"/admin/places/{place_id}/cover-photo", json={"photo_id": photo_id}, headers=admin
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- what an upload is turned into ---


def test_an_upload_is_stored_as_a_jpeg_that_fits_the_cap():
    processed = process_upload(image_bytes((4000, 3000), format="PNG"))

    stored = opened(processed.data)
    assert stored.format == "JPEG"
    assert stored.size == (MAX_SIDE_PX, 1200) == (processed.width, processed.height)
    assert processed.byte_size == len(processed.data)


def test_a_small_upload_is_not_enlarged():
    processed = process_upload(image_bytes((640, 480)))

    assert (processed.width, processed.height) == (640, 480)


def test_metadata_is_removed_and_the_photo_is_turned_upright():
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: the camera was turned a quarter turn
    exif[0x010F] = "PhoneMaker"  # Make
    exif[0x8825] = {1: "N", 2: (40.0, 43.0, 20.0)}  # the GPS block
    original = image_bytes((800, 600), exif=exif.tobytes())
    assert opened(original).getexif()[0x010F] == "PhoneMaker"

    processed = process_upload(original)

    stored = opened(processed.data)
    assert dict(stored.getexif()) == {}
    assert "exif" not in stored.info and "icc_profile" not in stored.info
    assert stored.size == (600, 800)  # upright, since the tag saying so is gone


def test_transparency_is_put_on_white():
    processed = process_upload(image_bytes((100, 100), format="PNG", mode="RGBA", color=(0, 0, 0, 0)))

    red, green, blue = opened(processed.data).getpixel((50, 50))
    assert min(red, green, blue) > 240


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"", PhotoRejected),
        (b"this is not an image at all", PhotoNotAnImage),
        (image_bytes()[:200], PhotoNotAnImage),  # cut short
        (image_bytes(format="GIF"), PhotoNotAnImage),
        (image_bytes(format="BMP"), PhotoNotAnImage),
        (b"\xff" * (MAX_UPLOAD_BYTES + 1), PhotoTooLarge),
        (image_bytes((9000, 9000), format="PNG", color="white"), PhotoTooLarge),  # 81 MP
    ],
    ids=["empty", "text", "truncated", "gif", "bmp", "too many bytes", "too many pixels"],
)
def test_what_is_not_a_usable_image_is_refused(data, error):
    with pytest.raises(error):
        process_upload(data)


# --- adding and listing ---


def test_add_a_photo_of_our_own(client, admin, place, add_photo, clock):
    added = add_photo(note="Taken on the December visit")

    assert added.status_code == 201, added.text
    photo = added.json()
    assert photo["place_id"] == str(place.id)
    assert photo["source_type"] == "internal"
    assert photo["source_url"] is None and photo["uploaded_by_id"] is None
    assert photo["note"] == "Taken on the December visit"
    assert (photo["width"], photo["height"]) == (1200, 800)
    assert photo["is_cover"] is False  # picking the cover is a separate step
    assert datetime.fromisoformat(photo["created_at"]).tzinfo is not None  # when it was uploaded
    assert photo["url"].endswith(f"/place-photos/{photo['id']}/content")

    listed = client.get(f"/admin/places/{place.id}/photos", headers=admin)
    assert [p["id"] for p in listed.json()] == [photo["id"]]


def test_an_external_photo_says_where_it_is_from(add_photo):
    added = add_photo(
        source_type="external", source_url=VENUE_PAGE, attribution="Katz's Delicatessen"
    )

    assert added.status_code == 201, added.text
    assert added.json()["source_url"] == VENUE_PAGE
    assert added.json()["attribution"] == "Katz's Delicatessen"


@pytest.mark.parametrize(
    "fields",
    [
        {"source_type": "external"},
        {"source_type": "external", "source_url": ""},
        {"source_type": "external", "source_url": "katzsdelicatessen.com"},
        {"source_type": "external", "source_url": "javascript:alert(1)"},
        {"source_type": "internal", "source_url": VENUE_PAGE},
        {"source_type": "user_upload", "source_url": VENUE_PAGE},
        {"source_type": "internal", "uploaded_by_id": str(uuid.uuid4())},
        {"source_type": "user_upload", "uploaded_by_id": str(uuid.uuid4())},  # no such user
        {"source_type": "somewhere"},
    ],
    ids=[
        "external without a link", "external with a blank link", "link without a scheme",
        "link that is not a web address", "internal with a link", "user upload with a link",
        "internal with a user", "unknown user", "unknown type",
    ],
)  # fmt: skip
def test_a_source_that_does_not_add_up_is_refused(client, admin, place, add_photo, fields):
    assert add_photo(**fields).status_code == 422
    assert client.get(f"/admin/places/{place.id}/photos", headers=admin).json() == []


def test_a_users_upload_can_name_the_user(add_photo, make_user):
    amy = make_user("amy")

    added = add_photo(source_type="user_upload", uploaded_by_id=amy.user_id)

    assert added.status_code == 201, added.text
    assert added.json()["uploaded_by_id"] == amy.user_id
    assert add_photo(image_bytes(color="navy"), source_type="user_upload").status_code == 201


def test_bad_uploads_get_the_fitting_status(add_photo):
    assert add_photo(b"not an image").status_code == 415
    assert add_photo(image_bytes(format="GIF")).status_code == 415
    assert add_photo(b"\xff" * (MAX_UPLOAD_BYTES + 1)).status_code == 413


def test_the_same_file_is_not_added_to_a_place_twice(session, add_photo):
    other = Place(name="Somewhere else")
    session.add(other)
    session.commit()

    assert add_photo().status_code == 201
    assert add_photo().status_code == 409
    assert add_photo(to=other.id).status_code == 201  # another place may have it
    assert add_photo(image_bytes(color="navy")).status_code == 201


def test_photos_of_an_unknown_place(client, admin, add_photo):
    nowhere = uuid.uuid4()

    assert add_photo(to=nowhere).status_code == 404
    assert client.get(f"/admin/places/{nowhere}/photos", headers=admin).status_code == 404


def test_listing_does_not_load_the_images(client, admin, session, place, add_photo):
    add_photo()
    session.expunge_all()

    client.get(f"/admin/places/{place.id}/photos", headers=admin)

    photo = session.scalars(select(PlacePhoto)).one()
    assert "data" not in photo.__dict__


# --- correcting the source ---


def test_correct_where_a_photo_is_from(client, admin, place, add_photo):
    photo = add_photo().json()
    url = f"/admin/places/{place.id}/photos/{photo['id']}"

    external = client.patch(
        url, json={"source_type": "external", "source_url": VENUE_PAGE}, headers=admin
    )
    assert external.status_code == 200, external.text
    assert external.json()["source_url"] == VENUE_PAGE

    credited = client.patch(url, json={"attribution": "Katz's"}, headers=admin)
    assert credited.json()["attribution"] == "Katz's"
    assert credited.json()["source_url"] == VENUE_PAGE  # untouched

    # Back to our own: the link goes with the type it belonged to.
    internal = client.patch(url, json={"source_type": "internal"}, headers=admin)
    assert internal.status_code == 200, internal.text
    assert internal.json()["source_url"] is None
    assert internal.json()["attribution"] == "Katz's"


def test_a_correction_must_add_up_too(client, admin, place, add_photo):
    photo = add_photo().json()
    url = f"/admin/places/{place.id}/photos/{photo['id']}"

    assert client.patch(url, json={"source_type": "external"}, headers=admin).status_code == 422
    assert client.patch(url, json={"source_url": VENUE_PAGE}, headers=admin).status_code == 422
    assert client.patch(url, json={"source_type": None}, headers=admin).status_code == 422
    assert client.get(f"/admin/places/{place.id}/photos", headers=admin).json()[0] == photo


def test_a_photo_is_only_reached_through_its_own_place(client, admin, session, place, add_photo):
    other = Place(name="Somewhere else")
    session.add(other)
    session.commit()
    photo = add_photo().json()
    wrong = f"/admin/places/{other.id}/photos/{photo['id']}"

    assert client.patch(wrong, json={"note": "x"}, headers=admin).status_code == 404
    assert client.delete(wrong, headers=admin).status_code == 404
    picked = client.put(
        f"/admin/places/{other.id}/cover-photo", json={"photo_id": photo["id"]}, headers=admin
    )
    assert picked.status_code == 404


# --- the cover ---


def test_pick_the_cover_and_change_it(client, admin, place, add_photo):
    first = add_photo().json()
    second = add_photo(image_bytes(color="navy")).json()

    photos = set_cover(client, admin, place.id, first["id"])
    assert [(p["id"], p["is_cover"]) for p in photos] == [
        (first["id"], True),  # the cover is listed first, though it is the older
        (second["id"], False),
    ]

    photos = set_cover(client, admin, place.id, second["id"])
    assert [(p["id"], p["is_cover"]) for p in photos] == [
        (second["id"], True),
        (first["id"], False),
    ]

    # Picking the one that already is the cover changes nothing.
    assert set_cover(client, admin, place.id, second["id"]) == photos

    photos = set_cover(client, admin, place.id, None)
    assert not any(p["is_cover"] for p in photos)


def test_the_apps_are_sent_our_cover_in_place_of_googles(
    client, admin, session, place, add_photo, make_user, monkeypatch
):
    sun = make_user("sun")
    monkeypatch.setattr(get_settings(), "google_maps_api_key", "KEY")
    place.google_place_id = "ChIJ-katz"
    place.google_fetched_at = datetime.now(UTC)
    place.google_data = {"photos": [{"name": "places/ChIJ-katz/photos/aaa"}]}
    session.commit()

    def cover():
        return client.get(f"/places/{place.id}", headers=sun).json()["cover_photo"]

    assert cover()["source"] == "google"
    assert "places.googleapis.com" in cover()["url"]

    photo = add_photo(
        source_type="external", source_url=VENUE_PAGE, attribution="Katz's Delicatessen"
    ).json()
    assert cover()["source"] == "google"  # added, but not picked yet

    set_cover(client, admin, place.id, photo["id"])
    assert cover() == {
        "url": photo["url"],
        "attributions": [{"display_name": "Katz's Delicatessen", "uri": VENUE_PAGE}],
        "is_stale": False,
        "source": "wravel",
    }

    # A corrected credit goes out with it.
    client.patch(
        f"/admin/places/{place.id}/photos/{photo['id']}",
        json={"attribution": ""},
        headers=admin,
    )
    assert cover()["attributions"] == []

    # Taken down: the image is gone, and the place shows Google's again.
    deleted = client.delete(f"/admin/places/{place.id}/photos/{photo['id']}", headers=admin)
    assert deleted.status_code == 204
    assert cover()["source"] == "google"
    assert client.get(f"/place-photos/{photo['id']}/content").status_code == 404


def _covers_of(body: object, place_id: str) -> list[dict]:
    """The cover_photo of every copy of the place anywhere in a response."""
    found = []
    if isinstance(body, dict):
        if body.get("id") == place_id and "cover_photo" in body:
            found.append(body["cover_photo"])
        for value in body.values():
            found += _covers_of(value, place_id)
    elif isinstance(body, list):
        for value in body:
            found += _covers_of(value, place_id)
    return found


def test_the_itinerary_carries_our_cover(client, admin, place, add_photo, make_user, make_trip):
    sun = make_user("sun")
    trip = make_trip(sun)
    item = client.post(
        f"/trips/{trip['id']}/items",
        json={"kind": "activity", "title": "Lunch", "place_id": str(place.id),
              "starts_at": "2026-04-10T12:00:00"},
        headers=sun,
    )  # fmt: skip
    assert item.status_code == 201, item.text
    photo = add_photo().json()
    set_cover(client, admin, place.id, photo["id"])

    itinerary = client.get(f"/trips/{trip['id']}/itinerary", headers=sun).json()

    covers = [cover for cover in _covers_of(itinerary, str(place.id))]
    assert covers and all(cover["url"] == photo["url"] for cover in covers)
    assert covers[0]["source"] == "wravel"


def test_a_place_with_no_photo_at_all_has_no_cover(client, place, make_user):
    sun = make_user("sun")

    assert client.get(f"/places/{place.id}", headers=sun).json()["cover_photo"] is None


# --- the image itself ---


def test_anyone_can_load_the_image(client, add_photo):
    photo = add_photo(image_bytes((4000, 3000), format="PNG")).json()
    path = photo["url"][photo["url"].index("/place-photos/") :]

    served = client.get(path)  # no token: the apps load a cover without one

    assert served.status_code == 200
    assert served.headers["content-type"] == "image/jpeg"
    assert served.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert len(served.content) == photo["byte_size"]
    assert opened(served.content).size == (photo["width"], photo["height"]) == (1600, 1200)


def test_an_unknown_image(client):
    assert client.get(f"/place-photos/{uuid.uuid4()}/content").status_code == 404


# --- who may manage them ---


def test_managing_photos_is_admin_only(client, place, add_photo, make_user):
    photo = add_photo().json()
    sun = make_user("sun")
    base = f"/admin/places/{place.id}"
    upload = {"files": {"file": ("x.jpg", image_bytes(color="navy"), "image/jpeg")},
              "data": {"source_type": "internal"}}  # fmt: skip

    for headers, expected in ((sun, 403), ({}, 401)):
        assert client.get(f"{base}/photos", headers=headers).status_code == expected
        assert client.post(f"{base}/photos", headers=headers, **upload).status_code == expected
        assert (
            client.patch(f"{base}/photos/{photo['id']}", json={"note": "x"}, headers=headers).status_code
            == expected
        )
        assert (
            client.put(f"{base}/cover-photo", json={"photo_id": photo["id"]}, headers=headers).status_code
            == expected
        )
        assert client.delete(f"{base}/photos/{photo['id']}", headers=headers).status_code == expected


# --- deleting and merging places ---


def test_deleting_a_place_takes_its_photos(session, place, add_photo):
    add_photo()

    session.delete(place)
    session.commit()

    assert session.scalars(select(PlacePhoto)).all() == []


def _photo_ids(client, admin, place_id) -> list[tuple[str, bool]]:
    listed = client.get(f"/admin/places/{place_id}/photos", headers=admin).json()
    return [(p["id"], p["is_cover"]) for p in listed]


def _duplicate_of(session, place) -> Place:
    duplicate = Place(name="Katz's Deli")
    session.add(duplicate)
    session.commit()
    return duplicate


def test_merging_places_moves_the_photos_and_keeps_the_keepers_cover(
    client, admin, session, place, add_photo
):
    duplicate = _duplicate_of(session, place)
    kept = add_photo().json()
    moved = add_photo(image_bytes(color="navy"), to=duplicate.id).json()
    set_cover(client, admin, place.id, kept["id"])
    set_cover(client, admin, duplicate.id, moved["id"])

    merge_places(session, duplicate, place)
    session.commit()

    assert _photo_ids(client, admin, place.id) == [(kept["id"], True), (moved["id"], False)]
    assert place.cover_photo.url == kept["url"]


def test_merging_into_a_place_with_no_cover_brings_the_duplicates(
    client, admin, session, place, add_photo
):
    duplicate = _duplicate_of(session, place)
    moved = add_photo(to=duplicate.id).json()
    set_cover(client, admin, duplicate.id, moved["id"])
    assert place.cover_photo is None

    merge_places(session, duplicate, place)
    session.commit()

    assert _photo_ids(client, admin, place.id) == [(moved["id"], True)]
    assert place.cover_photo.url == moved["url"]


def test_merging_places_that_have_the_same_file_keeps_one_copy(
    client, admin, session, place, add_photo
):
    duplicate = _duplicate_of(session, place)
    kept = add_photo().json()
    twin = add_photo(to=duplicate.id).json()  # the same file, on the other place
    set_cover(client, admin, duplicate.id, twin["id"])

    merge_places(session, duplicate, place)
    session.commit()

    # The keeper had no cover, so its copy of the duplicate's cover becomes it.
    assert _photo_ids(client, admin, place.id) == [(kept["id"], True)]
    assert client.get(f"/place-photos/{twin['id']}/content").status_code == 404


# --- which places to give a photo first ---


def _on_a_trip(client, headers, trip, place, title="Stop"):
    item = client.post(
        f"/trips/{trip['id']}/items",
        json={"kind": "activity", "title": title, "place_id": str(place.id),
              "starts_at": f"{trip['start_date']}T12:00:00"},
        headers=headers,
    )  # fmt: skip
    assert item.status_code == 201, item.text


def _listed(client, admin, **params) -> list[dict]:
    listed = client.get("/admin/places", params=params, headers=admin)
    assert listed.status_code == 200, listed.text
    return listed.json()


def test_the_admin_list_counts_how_much_a_place_is_used(
    client, admin, session, place, make_user, make_trip, add_member, clock
):
    sun, amy, bo = make_user("sun"), make_user("amy"), make_user("bo")
    unused = Place(name="Nobody goes here")
    session.add(unused)
    session.commit()
    past = make_trip(sun, start_date="2026-04-09", end_date="2026-04-15")
    coming = make_trip(sun, start_date="2026-12-01", end_date="2026-12-09")
    add_member(coming["id"], sun, amy)
    add_member(coming["id"], sun, bo)
    _on_a_trip(client, sun, past, place)
    _on_a_trip(client, sun, coming, place)
    _on_a_trip(client, sun, coming, place, title="Again")  # twice on a trip is one trip

    usage = {p["name"]: p["usage"] for p in _listed(client, admin)}

    assert usage[place.name] == {
        "trip_count": 2,
        "member_count": 4,  # Sun on both, Amy and Bo on one
        "active_trip_count": 1,
        "active_member_count": 3,
    }
    assert usage[unused.name] == {
        "trip_count": 0, "member_count": 0, "active_trip_count": 0, "active_member_count": 0
    }  # fmt: skip

    # A trip still counts on its last day, and not the day after.
    clock.now = datetime(2026, 12, 9, 23, tzinfo=UTC)
    assert _listed(client, admin, q="Katz")[0]["usage"]["active_trip_count"] == 1
    clock.now = datetime(2026, 12, 10, 1, tzinfo=UTC)
    assert _listed(client, admin, q="Katz")[0]["usage"]["active_trip_count"] == 0


def test_the_admin_list_sorts_by_use(client, admin, session, place, make_user, make_trip, add_member):
    sun, amy = make_user("sun"), make_user("amy")
    busy, old, unused = Place(name="Zebra Bar"), Place(name="Old Haunt"), Place(name="Aardvark")
    session.add_all([busy, old, unused])
    session.commit()
    past = make_trip(sun, start_date="2026-04-09", end_date="2026-04-15")
    add_member(past["id"], sun, amy)
    coming = make_trip(sun, start_date="2026-12-01", end_date="2026-12-09")
    solo = make_trip(sun, start_date="2026-12-20", end_date="2026-12-22")
    add_member(coming["id"], sun, amy)
    _on_a_trip(client, sun, coming, busy)  # 2 people, trip to come
    _on_a_trip(client, sun, solo, place)  # 1 person, trip to come
    _on_a_trip(client, sun, past, old)  # 2 people, but the trip is over

    by_use = [p["name"] for p in _listed(client, admin, sort="usage")]
    by_name = [p["name"] for p in _listed(client, admin)]

    assert by_use == ["Zebra Bar", "Katz's Delicatessen", "Old Haunt", "Aardvark"]
    assert by_name == ["Aardvark", "Katz's Delicatessen", "Old Haunt", "Zebra Bar"]
    assert [p["name"] for p in _listed(client, admin, sort="usage", limit=2, offset=1)] == by_use[1:3]
    assert client.get("/admin/places", params={"sort": "luck"}, headers=admin).status_code == 422


def test_the_admin_list_filters_by_whose_cover_shows(client, admin, session, place, add_photo):
    google = Place(name="Has Google's", google_data={"photos": [{"name": "places/x/photos/a"}]})
    both = Place(name="Has both", google_data={"photos": [{"name": "places/y/photos/b"}]})
    empty = Place(name="Photo list is empty", google_data={"photos": []})
    session.add_all([google, both, empty])
    session.commit()
    for covered in (place, both):
        photo = add_photo(to=covered.id).json()
        set_cover(client, admin, covered.id, photo["id"])
    add_photo(image_bytes(color="navy"), to=google.id)  # added, but not picked

    def names(cover):
        return sorted(p["name"] for p in _listed(client, admin, cover=cover))

    assert names("wravel") == ["Has both", "Katz's Delicatessen"]
    assert names("google") == ["Has Google's"]
    assert names("none") == ["Photo list is empty"]
    assert client.get("/admin/places", params={"cover": "ours"}, headers=admin).status_code == 422
    # What the filter says is what each place is sent with.
    for cover, source in (("wravel", "wravel"), ("none", None)):
        for listed in _listed(client, admin, cover=cover):
            assert (listed["cover_photo"] or {}).get("source") == source


def test_a_leg_of_a_journey_and_a_days_place_count_as_use(session, place, make_user, make_trip, client, admin):
    from app.models import TripDay

    sun = make_user("sun")
    trip = make_trip(sun)
    day = session.get(TripDay, (uuid.UUID(trip["id"]), datetime(2026, 4, 10).date()))
    day.place_id = place.id
    session.commit()

    assert _listed(client, admin, q="Katz")[0]["usage"]["trip_count"] == 1


def test_apps_are_not_sent_usage(client, place, make_user):
    sun = make_user("sun")

    assert "usage" not in client.get(f"/places/{place.id}", headers=sun).json()


def test_the_admin_list_filters(client, admin, session, place):
    from app.models import Area

    bangkok, phuket = Area(name="Bangkok"), Area(name="Phuket")
    session.add_all([bangkok, phuket])
    session.flush()
    session.add_all(
        [
            Place(name="Hotel A", category="hotel", area_id=bangkok.id, google_place_id="g-a"),
            Place(name="Hotel B", category="hotel", area_id=phuket.id),
            Place(name="Cafe C", category="cafe", area_id=bangkok.id, google_place_id="g-c"),
            Place(name="Cafeteria D", category="cafeteria"),
        ]
    )
    session.commit()  # and Katz's: no category, no area, not linked

    def names(**params):
        return [p["name"] for p in _listed(client, admin, **params)]

    assert names(category="hotel") == ["Hotel A", "Hotel B"]
    assert names(category="cafe") == ["Cafe C"]  # exactly, not "cafeteria" too
    assert names(category="Hotel") == []
    assert names(area_id=str(bangkok.id)) == ["Cafe C", "Hotel A"]
    assert names(area_id=str(uuid.uuid4())) == []
    assert names(has_area="false") == ["Cafeteria D", "Katz's Delicatessen"]
    assert names(has_area="true") == ["Cafe C", "Hotel A", "Hotel B"]
    assert names(google_linked="true") == ["Cafe C", "Hotel A"]
    assert names(google_linked="false") == ["Cafeteria D", "Hotel B", "Katz's Delicatessen"]

    # Together, a place must pass them all.
    assert names(category="hotel", area_id=str(bangkok.id)) == ["Hotel A"]
    assert names(q="hotel", google_linked="false") == ["Hotel B"]
    assert names(category="hotel", cover="none", has_area="true", sort="usage") == ["Hotel A", "Hotel B"]
    assert names(area_id=str(bangkok.id), has_area="false") == []

    for bad in ({"area_id": "bangkok"}, {"has_area": "maybe"}, {"category": "x" * 61}):
        assert client.get("/admin/places", params=bad, headers=admin).status_code == 422


def test_the_admin_list_says_how_many_match_in_all(client, admin, session, place):
    session.add_all([Place(name=f"Hotel {n}", category="hotel") for n in range(5)])
    session.commit()

    def total(**params):
        listed = client.get("/admin/places", params=params, headers=admin)
        return int(listed.headers["x-total-count"]), len(listed.json())

    assert total() == (6, 6)
    assert total(limit=2) == (6, 2)
    assert total(limit=2, offset=4, category="hotel") == (5, 1)
    assert total(offset=50) == (6, 0)
    assert total(q="nothing like this") == (0, 0)
    assert total(sort="usage", cover="none", limit=1) == (6, 1)


def test_the_categories_places_have(client, admin, session, place, make_user):
    session.add_all(
        [Place(name="A", category="hotel"), Place(name="B", category="airport"),
         Place(name="C", category="hotel")]
    )  # fmt: skip
    session.commit()  # Katz's has no category

    listed = client.get("/admin/places/categories", headers=admin)

    assert listed.status_code == 200, listed.text
    assert listed.json() == ["airport", "hotel"]
    assert client.get("/admin/places/categories", headers=make_user("sun")).status_code == 403
