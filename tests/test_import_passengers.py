"""Who an imported booking is for: the passenger it names, not whoever
forwarded or uploaded it."""
import uuid
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select

from app.models import EmailReceipt, Trip
from app.services.mail_extraction import (
    ExtractedItem,
    ExtractedLodging,
    ExtractedPlace,
    ExtractedSegment,
    ExtractedTraveler,
    Extraction,
)
from app.services.passengers import match_sender, match_travelers, name_tokens

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _flight(*travelers: ExtractedTraveler, sender_emails=(), confirmation="ABC123") -> Extraction:
    """A flight inside JAPAN_TRIP's dates (2026-04-09 .. 04-15)."""
    return Extraction(
        category="flight", confidence=0.95, summary="LAX to Tokyo",
        sender_emails=list(sender_emails),
        items=[ExtractedItem(
            kind="transit", transit_mode="flight", title="Flight LAX to Tokyo",
            confirmation_number=confirmation, travelers=list(travelers),
            segments=[ExtractedSegment(
                transit_mode="flight", carrier="ANA", flight_number="NH105",
                start_local="2026-04-09T11:00", start_timezone="America/Los_Angeles",
                end_local="2026-04-10T15:00", end_timezone="Asia/Tokyo",
                origin=ExtractedPlace(name="LAX", iata_code="LAX", city="Los Angeles"),
                destination=ExtractedPlace(name="HND", iata_code="HND", city="Tokyo"),
            )],
        )],
    )


def _stay(*travelers: ExtractedTraveler) -> Extraction:
    """A hotel stay inside JAPAN_TRIP's dates."""
    return Extraction(
        category="lodging", confidence=0.9, summary="Hotel stay",
        items=[ExtractedItem(
            kind="lodging", title="Hotel Tokyo", confirmation_number="H123",
            start_local="2026-04-10T15:00", start_timezone="Asia/Tokyo",
            end_local="2026-04-13T10:00", end_timezone="Asia/Tokyo",
            place=ExtractedPlace(name="Hotel Tokyo", city="Tokyo"),
            lodging=ExtractedLodging(property_type="hotel", guests=1),
            travelers=list(travelers),
        )],
    )


def _activity(*travelers: ExtractedTraveler) -> Extraction:
    """A dinner reservation inside JAPAN_TRIP's dates."""
    return Extraction(
        category="restaurant", confidence=0.9, summary="Dinner",
        items=[ExtractedItem(
            kind="activity", title="Dinner at Sukiyabashi", confirmation_number="R42",
            start_local="2026-04-11T19:00", start_timezone="Asia/Tokyo",
            end_local="2026-04-11T21:00", end_timezone="Asia/Tokyo",
            place=ExtractedPlace(name="Sukiyabashi", city="Tokyo"),
            travelers=list(travelers),
        )],
    )


def _age(session, trip):
    """The test shares one transaction, so now() stamps every trip alike."""
    session.get(Trip, uuid.UUID(trip["id"])).created_at -= timedelta(days=1)
    session.commit()


BOOKING = "Your flight LAX to Tokyo is confirmed. " * 8


def _forwarded(*chain: str) -> str:
    """A body forwarded along `chain` (original sender first), Gmail style:
    each hop's note and header block above the one it wrapped."""
    body = BOOKING
    for sender in chain:
        body = (
            "FYI\n\n---------- Forwarded message ---------\n"
            f"From: {sender}\nDate: Thu, Mar 1, 2026 at 9:00 AM\nSubject: Booking\n"
            f"To: <someone@example.com>\n\n\n{body}"
        )
    return body


def _forward(
    client, admin, resend, mail_extractor, sender, extraction, email_id="re_p1", text=BOOKING
) -> dict:
    """`sender` forwards a booking (`text`); run it through extract and import."""
    resend.received = [{
        "id": email_id, "from": sender.email, "to": ["trips@wravel.app"], "subject": "Fwd: Booking",
        "message_id": f"<{email_id}@x.example>", "created_at": "2026-03-01T12:00:00.000Z",
        "text": text,
    }]
    mail_extractor.result = extraction
    assert client.post("/admin/received/mail", headers=admin).status_code == 200
    r = client.post(f"/admin/received/mail/extract/{email_id}", headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "extracted", r.text
    return client.post(f"/admin/received/mail/import/{email_id}", headers=admin).json()


def _upload(client, image_extractor, uploader, extraction) -> dict:
    image_extractor.result = extraction
    resp = client.post(
        "/received/images/process", files={"file": ("t.png", PNG, "image/png")}, headers=uploader
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _for(client, trip, viewer) -> list[str]:
    """The emails of who the trip's one item is for."""
    items = client.get(f"/trips/{trip['id']}/items", headers=viewer).json()
    assert len(items) == 1, items
    return sorted(p["member"]["email"] for p in items[0]["participants"])


# --- forwarded email ---


def test_email_goes_to_the_passenger_named_in_it_not_the_forwarder(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    # Bob, a plain member, forwards Sun's ticket.
    body = _forward(client, admin, resend, mail_extractor, bob, _flight(ExtractedTraveler(name="SUN")))
    assert body["outcome"] == "placed" and body["trip_id"] == trip["id"]
    assert _for(client, trip, sun) == ["sun@example.com"]


def test_email_passenger_email_wins_over_their_name(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob, carol = make_user("sun"), make_user("bob"), make_user("carol")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    add_member(trip["id"], sun, carol)
    traveler = ExtractedTraveler(name="Carol", email="Bob@Example.com")
    _forward(client, admin, resend, mail_extractor, sun, _flight(traveler))
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_email_every_named_passenger_on_the_trip_is_on_the_item(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob, carol = make_user("sun"), make_user("bob"), make_user("carol")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    add_member(trip["id"], sun, carol)
    travelers = [ExtractedTraveler(name=n) for n in ("Bob", "Carol", "Someone Else")]
    _forward(client, admin, resend, mail_extractor, sun, _flight(*travelers))
    assert _for(client, trip, sun) == ["bob@example.com", "carol@example.com"]


def test_email_matches_a_member_with_no_account_by_email(
    client, make_user, admin, make_trip, resend, mail_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    added = client.post(
        f"/trips/{trip['id']}/members", json={"email": "guest@example.com"}, headers=sun
    )
    assert added.status_code == 201, added.text
    traveler = ExtractedTraveler(name="A Guest", email="guest@example.com")
    _forward(client, admin, resend, mail_extractor, sun, _flight(traveler))
    assert _for(client, trip, sun) == ["guest@example.com"]


def test_email_naming_nobody_falls_back_to_the_first_member_in_the_chain(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    # The airline sent it to Sun, Sun sent it to Bob, Bob forwarded it to us:
    # the chain comes from the forwarding headers, not from Claude.
    text = _forwarded("noreply@airline.example", "Sun <sun@example.com>")
    _forward(client, admin, resend, mail_extractor, bob, _flight(), text=text)
    assert _for(client, trip, sun) == ["sun@example.com"]
    # What Claude read was the airline's message alone.
    assert mail_extractor.calls[-1][1] == BOOKING.strip("\n")


def test_email_stored_before_stripping_uses_the_chain_claude_read(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor, session
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    resend.received = [{
        "id": "re_old", "from": bob.email, "to": ["trips@wravel.app"], "subject": "Fwd: Booking",
        "message_id": "<re_old@x.example>", "created_at": "2026-03-01T12:00:00.000Z",
        "text": BOOKING,
    }]
    assert client.post("/admin/received/mail", headers=admin).status_code == 200
    # Stored the old way: Resend's payload as it came, no `senders`.
    receipt = session.scalar(select(EmailReceipt).where(EmailReceipt.resend_email_id == "re_old"))
    receipt.raw = {"id": "re_old", "text": BOOKING, "headers": {}}
    session.commit()
    mail_extractor.result = _flight(sender_emails=["sun@example.com"])
    assert client.post("/admin/received/mail/extract/re_old", headers=admin).json()["status"] == "extracted"
    client.post("/admin/received/mail/import/re_old", headers=admin)
    assert _for(client, trip, sun) == ["sun@example.com"]


def test_email_naming_only_strangers_falls_back_to_the_chain(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    extraction = _flight(ExtractedTraveler(name="Not Onthetrip"))
    _forward(client, admin, resend, mail_extractor, bob, extraction, text=_forwarded("sun@example.com"))
    assert _for(client, trip, sun) == ["sun@example.com"]


def test_email_with_no_passenger_and_no_chain_is_the_forwarders(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    _forward(client, admin, resend, mail_extractor, bob, _flight())
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_passenger_picks_between_the_forwarders_overlapping_trips(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    shared = make_trip(sun)
    add_member(shared["id"], sun, bob)
    make_trip(bob)  # Bob's own trip over the same dates; Sun isn't on it
    body = _forward(client, admin, resend, mail_extractor, bob, _flight(ExtractedTraveler(name="Sun")))
    assert body["outcome"] == "placed" and body["trip_id"] == shared["id"]


def test_overlapping_trips_go_to_the_oldest_when_the_passenger_is_the_forwarder(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor, session
):
    sun, bob = make_user("sun"), make_user("bob")
    shared = make_trip(sun)
    add_member(shared["id"], sun, bob)
    make_trip(bob)
    _age(session, shared)
    body = _forward(client, admin, resend, mail_extractor, bob, _flight(ExtractedTraveler(name="Bob")))
    assert body["outcome"] == "placed" and body["trip_id"] == shared["id"]


def test_passenger_beats_the_oldest_of_the_forwarders_overlapping_trips(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor, session
):
    sun, bob = make_user("sun"), make_user("bob")
    _age(session, make_trip(bob))  # older, and Bob's alone
    shared = make_trip(sun)
    add_member(shared["id"], sun, bob)
    body = _forward(client, admin, resend, mail_extractor, bob, _flight(ExtractedTraveler(name="Sun")))
    assert body["outcome"] == "placed" and body["trip_id"] == shared["id"]


# --- image ---


def test_image_goes_to_the_passenger_shown_not_the_uploader(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    body = _upload(client, image_extractor, sun, _flight(ExtractedTraveler(name="Mr Bob")))
    assert body["outcome"] == "placed"
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_image_passenger_email_is_tried_before_the_name(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob, carol = make_user("sun"), make_user("bob"), make_user("carol")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    add_member(trip["id"], sun, carol)
    traveler = ExtractedTraveler(name="Bob", email="carol@example.com")
    _upload(client, image_extractor, sun, _flight(traveler))
    assert _for(client, trip, sun) == ["carol@example.com"]


def test_image_ignores_senders_caught_in_the_picture(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob = make_user("sun"), make_user("bob")
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    # A screenshot of a message from Bob, with nobody named on the booking:
    # Bob being in the picture doesn't make it his.
    _upload(client, image_extractor, sun, _flight(sender_emails=["bob@example.com"]))
    assert _for(client, trip, sun) == ["sun@example.com"]


def test_image_naming_nobody_on_the_trip_is_the_uploaders(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    _upload(client, image_extractor, sun, _flight(ExtractedTraveler(name="Somebody Else")))
    assert _for(client, trip, sun) == ["sun@example.com"]


# --- matching ---


def _member(id_, email, display_name=None, name=None, legal=(None, None, None)):
    """`display_name` and `legal` (first, middle, last) are an account's;
    `name` is what an organizer called a member who has no account."""
    first, middle, last = legal
    user = (
        SimpleNamespace(
            email=email, display_name=display_name,
            first_name=first, middle_name=middle, last_name=last,
        )
        if display_name
        else None
    )
    return SimpleNamespace(id=id_, email=email, user=user, display_name=display_name or name)


def _who(roster, name, surname=None):
    """The ids of the members a booking naming this person is for."""
    return [m.id for m in match_travelers(roster, [{"name": name, "surname": surname}])]


def test_name_tokens_ignore_order_case_accents_and_titles():
    assert name_tokens("CHEN/SUN MR") == name_tokens("Sun Chen") == {"sun", "chen"}
    assert name_tokens("José Álvarez") == {"jose", "alvarez"}
    assert name_tokens(None) == frozenset()


def test_name_matches_through_a_middle_name_or_a_short_profile_name():
    sun = _member(1, "sun@example.com", "Sun Chen")
    bob = _member(2, "bob@example.com", "Bob")
    roster = [sun, bob]
    assert match_travelers(roster, [{"name": "Sun Wei Chen"}]) == [sun]
    assert match_travelers(roster, [{"name": "Bob Marlowe"}]) == [bob]
    assert match_travelers(roster, [{"name": "Bobby Marlowe"}]) == []


def test_an_exact_name_beats_a_partial_one_and_a_tie_matches_nobody():
    alex_kim = _member(1, "a@example.com", "Alex Kim")
    alex = _member(2, "b@example.com", "Alex")
    assert match_travelers([alex_kim, alex], [{"name": "Kim Alex"}]) == [alex_kim]
    other_alex = _member(3, "c@example.com", "Alex")
    assert match_travelers([alex, other_alex], [{"name": "Alex Kim"}]) == []


def test_name_matches_an_accounts_legal_name_as_well_as_its_display_name():
    sunny = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    bob = _member(2, "bob@example.com", "Bob")
    roster = [sunny, bob]
    assert _who(roster, "Sun Wei Chen", surname="CHEN") == [1]
    assert _who(roster, "Sunny") == [1]
    assert _who(roster, "Bob Marlowe") == [2]


def test_legal_name_in_any_order_when_the_booking_marks_no_surname():
    sun = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    assert _who([sun], "Chen Sun Wei") == _who([sun], "Wei Sun Chen") == [1]


def test_a_middle_name_left_out_or_cut_to_an_initial_is_a_partial_fit():
    sun = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    assert _who([sun], "Sun Chen") == [1]
    assert _who([sun], "Sun W Chen", surname="Chen") == [1]
    # ...and loses to someone it fits exactly.
    other = _member(2, "o@example.com", "Other", legal=("Sun", None, "Chen"))
    assert _who([sun, other], "Sun Chen") == [2]
    # An initial on the account's side works too.
    initial = _member(3, "i@example.com", "Ivy", legal=("Ivy", "M", "Tan"))
    assert _who([initial], "Ivy May Tan") == [3]


def test_the_first_name_cant_be_left_out():
    sun = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    assert _who([sun], "Wei Chen", surname="Chen") == []


def test_a_marked_surname_settles_which_name_is_the_family_name():
    lee = _member(1, "a@example.com", "A", legal=("Lee", None, "Wong"))
    wong = _member(2, "b@example.com", "B", legal=("Wong", None, "Lee"))
    roster = [lee, wong]
    assert _who(roster, "Wong Lee") == []  # either way round: a tie
    assert _who(roster, "Wong Lee", surname="LEE") == [2]
    assert _who(roster, "Lee Wong", surname="Wong") == [1]


def test_a_marked_surname_that_isnt_their_last_name_rules_them_out():
    bob = _member(1, "bob@example.com", "Bob", legal=("Robert", None, "Marlowe"))
    assert _who([bob], "Bob Smith", surname="Smith") == []
    assert _who([bob], "Bob Smith") == [1]  # unmarked: their display name fits


def test_given_names_run_together():
    sun = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    assert _who([sun], "Sunwei Chen", surname="CHEN") == [1]  # CHEN/SUNWEI MR
    assert _who([sun], "Sunweimr Chen", surname="CHEN") == [1]  # CHEN/SUNWEIMR
    mary = _member(2, "m@example.com", "M", legal=("Mary Ann", None, "Lee"))
    assert _who([mary], "Maryann Lee") == [2]


def test_compound_surnames_with_or_without_the_hyphen():
    ana = _member(1, "a@example.com", "Ana", legal=("Ana", None, "García-López"))
    assert _who([ana], "Ana Garcialopez", surname="GARCIALOPEZ") == [1]
    assert _who([ana], "Ana Garcia Lopez") == [1]


def test_accented_legal_names_match_however_a_booking_writes_them_in_plain_letters():
    ana = _member(1, "a@example.com", "Ana", legal=("Ana", None, "López"))
    assert _who([ana], "LOPEZ/ANA", surname="LOPEZ") == [1]
    assert _who([ana], "Ana López") == [1]
    hans = _member(2, "h@example.com", "Hans", legal=("Hans", None, "Müller"))
    assert _who([hans], "Hans Muller", surname="MULLER") == [2]
    assert _who([hans], "Hans Mueller", surname="MUELLER") == [2]
    assert _who([hans], "MUELLERHANS") == [2]
    soren = _member(3, "s@example.com", "S", legal=("Søren", None, "Kierkegaard"))
    assert _who([soren], "Soren Kierkegaard") == _who([soren], "Soeren Kierkegaard") == [3]
    lukasz = _member(4, "l@example.com", "L", legal=("Łukasz", None, "Øster"))
    assert _who([lukasz], "Lukasz Oster", surname="OSTER") == [4]


def test_a_name_run_all_together_is_the_last_resort():
    sun = _member(1, "sun@example.com", "Sunny", legal=("Sun", "Wei", "Chen"))
    bob = _member(2, "bob@example.com", "Bob Marlowe")
    roster = [sun, bob]
    for mashed in ("SUNWEICHEN", "CHENSUNWEI", "CHENSUNMR", "SUNCHEN"):
        assert _who(roster, mashed) == [1], mashed
    assert _who(roster, "MARLOWEBOB") == _who(roster, "BOBMARLOWE") == [2]
    assert _who(roster, "SUNCHENG") == []
    # Only when no name fits otherwise: here a display name does.
    nick = _member(3, "n@example.com", "Sunchen")
    assert _who([sun, nick], "SUNCHEN") == [3]


def test_a_tie_on_legal_names_matches_nobody_rather_than_a_display_name():
    one = _member(1, "a@example.com", "Alex", legal=("Alex", None, "Kim"))
    two = _member(2, "b@example.com", "Alex Kim", legal=("Alex", None, "Kim"))
    assert _who([one, two], "Alex Kim") == []


def test_legal_names_are_tried_before_display_names():
    # Even a partial legal fit beats an exact display name.
    nickname = _member(1, "a@example.com", "Alex Kim")
    legal = _member(2, "b@example.com", "AK", legal=("Alex", "Morgan", "Kim"))
    assert _who([nickname, legal], "Alex Kim", surname="KIM") == [2]


def test_a_member_with_no_account_and_no_name_is_never_matched_by_name():
    guest = _member(1, "guest@example.com")
    assert match_travelers([guest], [{"name": "guest"}]) == []
    assert match_travelers([guest], [{"name": "x", "email": " Guest@Example.com "}]) == [guest]


def test_a_member_with_no_account_matches_by_the_name_the_organizer_gave():
    sun = _member(1, "sun@example.com", "Sun Chen")
    matthew = _member(2, "mm98@example.com", name="Matthew Bonilla")
    assert match_travelers([sun, matthew], [{"name": "BONILLA/MATTHEW MR"}]) == [matthew]


def test_image_goes_to_a_named_member_who_has_no_account(
    client, make_user, make_trip, image_extractor
):
    sun = make_user("sun")
    trip = make_trip(sun)
    added = client.post(
        f"/trips/{trip['id']}/members",
        json={"email": "mm98@example.com", "name": "Matthew Bonilla"},
        headers=sun,
    )
    assert added.status_code == 201, added.text
    _upload(client, image_extractor, sun, _flight(ExtractedTraveler(name="MATTHEW BONILLA")))
    assert _for(client, trip, sun) == ["mm98@example.com"]


def test_sender_chain_takes_the_earliest_member():
    sun, bob = _member(1, "sun@example.com", "Sun"), _member(2, "bob@example.com", "Bob")
    chain = ["noreply@airline.example", None, "Bob <bob@example.com>", "sun@example.com"]
    assert match_sender([sun, bob], chain) is bob
    assert match_sender([sun, bob], ["nobody@example.com"]) is None


# --- legal names, for every kind of item ---


def _legal_named_bob(client, make_user, make_trip, add_member):
    """Sun's trip, with Bob on it going by "Bobby" but legally Robert Lee Marlowe."""
    sun, bob = make_user("sun"), make_user("bob")
    client.patch(
        "/users/me",
        json={"display_name": "Bobby", "first_name": "Robert", "middle_name": "Lee",
              "last_name": "Marlowe"},
        headers=bob,
    )
    trip = make_trip(sun)
    add_member(trip["id"], sun, bob)
    return sun, bob, trip


def test_flight_goes_to_the_member_with_that_legal_name(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob, trip = _legal_named_bob(client, make_user, make_trip, add_member)
    _upload(client, image_extractor, sun, _flight(ExtractedTraveler(name="MARLOWE/ROBERT MR")))
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_stay_goes_to_the_guest_with_that_legal_name(
    client, make_user, admin, make_trip, add_member, resend, mail_extractor
):
    sun, bob, trip = _legal_named_bob(client, make_user, make_trip, add_member)
    _forward(client, admin, resend, mail_extractor, sun, _stay(ExtractedTraveler(name="Robert Marlowe")))
    # A stay is closed: Sun, who isn't on it, sees only that it's there.
    assert _for(client, trip, sun) == []
    assert _for(client, trip, bob) == ["bob@example.com"]


def test_activity_goes_to_the_member_its_booked_under_by_legal_name(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob, trip = _legal_named_bob(client, make_user, make_trip, add_member)
    _upload(
        client, image_extractor, sun, _activity(ExtractedTraveler(name="Robert Lee Marlowe"))
    )
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_display_name_still_matches_when_no_legal_name_fits(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, bob, trip = _legal_named_bob(client, make_user, make_trip, add_member)
    _upload(client, image_extractor, sun, _activity(ExtractedTraveler(name="Bobby")))
    assert _for(client, trip, sun) == ["bob@example.com"]


def test_a_marked_surname_from_the_booking_picks_between_reversed_names(
    client, make_user, make_trip, add_member, image_extractor
):
    sun, lee, wong = make_user("sun"), make_user("lee"), make_user("wong")
    client.patch("/users/me", json={"first_name": "Lee", "last_name": "Wong"}, headers=lee)
    client.patch("/users/me", json={"first_name": "Wong", "last_name": "Lee"}, headers=wong)
    trip = make_trip(sun)
    add_member(trip["id"], sun, lee)
    add_member(trip["id"], sun, wong)
    traveler = ExtractedTraveler(name="Wong Lee", surname="LEE")  # LEE/WONG MR
    _upload(client, image_extractor, sun, _stay(traveler))
    assert _for(client, trip, wong) == ["wong@example.com"]  # closed: only its guest sees who
