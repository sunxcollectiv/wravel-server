"""The source-neutral core of booking extraction: the structured result schema,
the prompt block that describes it, and the JSON parsing — shared by the mail and
image extraction services.

What differs per source is ingestion (an email body vs. image bytes) and the
framing sentence at the top of the prompt. What does NOT differ is the shape we
ask Claude for and how we validate the reply, so those live here in one place:
the schema must never drift between sources, since both feed the same later
trip-item step.
"""
import json
from datetime import UTC, date, datetime
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError, field_validator


class ExtractionError(Exception):
    """Base for a failed extraction (bad/unparseable model reply, or an upstream
    model error). The per-source services subclass this."""


class ExtractedPlace(BaseModel):
    name: str | None = None
    address: str | None = None
    city: str | None = None
    iata_code: str | None = None  # airport/station code, when applicable


class ExtractedSegment(BaseModel):
    """One leg of a multi-leg transit booking. Field names mirror
    `TripItemTransitSegment` so the later trip-item step maps 1:1."""

    transit_mode: str | None = None  # flight|train|bus|ferry|car_rental|other
    carrier: str | None = None
    flight_number: str | None = None  # flight/train number, e.g. "NH7"
    confirmation_number: str | None = None  # per-leg reference, if separate
    start_local: str | None = None
    start_timezone: str | None = None
    end_local: str | None = None
    end_timezone: str | None = None
    origin: ExtractedPlace | None = None
    destination: ExtractedPlace | None = None


def _count_or_none(value: object) -> int | None:
    # "2 adults" and the like shouldn't sink the whole extraction.
    try:
        return int(value) if value is not None else None  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


class ExtractedRoom(BaseModel):
    """One room of a stay, when the booking spells its rooms out. Field names
    mirror `TripItemLodgingRoom`. Who's in it isn't extracted: guests are
    printed by name and members are known by email, so people are placed by
    hand."""

    label: str | None = None
    room_number: str | None = None
    room_type: str | None = None
    guests: int | None = None
    confirmation_number: str | None = None

    @field_validator("guests", mode="before")
    @classmethod
    def _count(cls, value: object) -> int | None:
        return _count_or_none(value)


class ExtractedLodging(BaseModel):
    """A stay's details beyond its dates and property, as the booking states
    them. property_type/phone/free_cancellation_until land on
    `TripItemLodging`; the room summary (room_type, guests, room_count) and any
    itemized `rooms` become the item's rooms at import. Loosely typed on purpose
    (property_type is a free string, counts plain ints): a slightly-off value is
    cleaned up at import rather than failing the whole extraction."""

    property_type: str | None = None  # hotel|vacation_rental|hostel|other
    room_type: str | None = None
    guests: int | None = None
    room_count: int | None = None
    phone: str | None = None
    free_cancellation_until: str | None = None  # local "YYYY-MM-DDTHH:MM" or "YYYY-MM-DD"
    # The rooms one by one — only when the booking itemizes them; usually [].
    rooms: list[ExtractedRoom] = []

    @field_validator("guests", "room_count", mode="before")
    @classmethod
    def _counts(cls, value: object) -> int | None:
        return _count_or_none(value)


class ExtractedTraveler(BaseModel):
    """Someone a booking is for, as the booking itself names them: a passenger,
    a guest, the person a reservation is under. Matched to a trip member at
    import (see app.services.passengers), by email first and then by name."""

    name: str | None = None
    # The family name, only when the booking marks which part it is (before
    # the slash or comma, or a field labeled so); null otherwise. The one
    # part of a name whose role is known for sure.
    surname: str | None = None
    email: str | None = None


class ExtractedItem(BaseModel):
    kind: Literal["lodging", "activity", "transit"]
    # Overall transport mode for a transit item (flight|train|bus|ferry|
    # car_rental|other). Null for non-transit.
    transit_mode: str | None = None
    title: str
    confirmation_number: str | None = None  # the provider's (hotel's/airline's)
    booking_number: str | None = None  # the agent's/booking site's, if booked via one
    start_local: str | None = None
    start_timezone: str | None = None
    end_local: str | None = None
    end_timezone: str | None = None
    place: ExtractedPlace | None = None
    end_place: ExtractedPlace | None = None  # transit arrival
    segments: list[ExtractedSegment] = []  # transit legs; empty for other kinds
    lodging: ExtractedLodging | None = None  # stay details; null for other kinds
    # Who this item is for, per the booking. Empty when it names nobody.
    travelers: list[ExtractedTraveler] = []


class Extraction(BaseModel):
    category: Literal[
        "flight", "lodging", "train", "car_rental", "restaurant", "event", "other", "not_a_booking"
    ]
    confidence: float
    summary: str
    items: list[ExtractedItem] = []
    # Email only: the address of everyone who sent or forwarded the message, as
    # its quoted headers show, original sender first. The fallback for finding
    # whose booking it is when the booking names nobody on the trip.
    sender_emails: list[str] = []

    @field_validator("sender_emails", mode="before")
    @classmethod
    def _addresses(cls, value: object) -> list[str]:
        # A stray null or non-string entry shouldn't sink the whole extraction.
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, str)]


# The schema + rules half of the system prompt, shared verbatim by every source.
# Each service prepends its own one-paragraph framing (what the input is) before
# this block. We ask for JSON in the prompt and validate it with the models above
# rather than the API's strict structured outputs — our nested schema (items →
# places + multi-leg segments) trips the structured-output complexity limit.
EXTRACTION_SCHEMA_PROMPT = """\
Reply with ONE JSON object and nothing else — no prose, no markdown fences — in \
exactly this shape:

{
  "category": one of "flight" | "lodging" | "train" | "car_rental" | "restaurant" | "event" | "other" | "not_a_booking",
  "confidence": a number 0.0-1.0,
  "summary": "one short line describing the booking",
  "sender_emails": [email address strings] (emails only; [] for anything else),
  "items": [
    {
      "kind": "lodging" | "activity" | "transit",
      "transit_mode": "flight" | "train" | "bus" | "ferry" | "car_rental" | "other" (transit only, else null),
      "title": "short title",
      "confirmation_number": string or null,
      "booking_number": string or null,
      "start_local": "YYYY-MM-DDTHH:MM" or null,
      "start_timezone": "IANA zone like Asia/Tokyo" or null,
      "end_local": "YYYY-MM-DDTHH:MM" or null,
      "end_timezone": "IANA zone" or null,
      "place": {"name": str|null, "address": str|null, "city": str|null, "iata_code": str|null} or null,
      "end_place": same shape or null,
      "segments": [
        {"transit_mode": "flight"|"train"|"bus"|"ferry"|"car_rental"|"other"|null,
         "carrier": str|null, "flight_number": str|null, "confirmation_number": str|null,
         "start_local": str|null, "start_timezone": str|null,
         "end_local": str|null, "end_timezone": str|null, "origin": place|null, "destination": place|null}
      ],
      "lodging": {
        "property_type": "hotel" | "vacation_rental" | "hostel" | "other" | null,
        "room_type": str|null, "guests": int|null, "room_count": int|null, "phone": str|null,
        "free_cancellation_until": "YYYY-MM-DDTHH:MM" | "YYYY-MM-DD" | null,
        "rooms": [
          {"label": str|null, "room_number": str|null, "room_type": str|null,
           "guests": int|null, "confirmation_number": str|null}
        ]
      } (lodging only, else null),
      "travelers": [{"name": str|null, "surname": str|null, "email": str|null}]
    }
  ]
}

Rules:
- category "not_a_booking" if this isn't a travel confirmation (marketing, an ad \
or newsletter, a receipt with no booking, or unrelated content).
- confidence: be conservative — a vague or ambiguous booking scores low.
- kind "lodging" for stays (start = check-in, end = check-out), "transit" for \
flights/trains/ferries/buses/car rentals (start = departure, end = arrival; one \
entry per leg in "segments" with its mode, carrier and number), "activity" for \
anything else. Use "segments": [] for non-transit items.
- confirmation_number vs booking_number: confirmation_number is the provider's \
own reference — the hotel's confirmation, the airline's PNR. booking_number is \
the reference of the travel agent or booking site it was booked through \
(Expedia, Booking.com, an agency), when the source gives one. A travel agent's \
itinerary covering several bookings repeats its one booking_number on EVERY \
item, each item keeping its own confirmation_number (null if none is issued \
yet). With only one reference, put it in confirmation_number and leave \
booking_number null.
- lodging: one item per property stay (several rooms at one property are ONE \
item with "room_count" set; two hotels are two items). "place" is the property, with \
its street address when given; "end_place" null. start_local/end_local are \
check-in/check-out: if the source gives only the DATE (no check-in/check-out \
time), write just "YYYY-MM-DD" — never invent a time. property_type \
"vacation_rental" for a whole home/apartment (Airbnb, VRBO), "hostel" for \
hostels, "hotel" for hotels/inns/ryokans/B&Bs, else "other". guests = total \
guests (adults + children). phone = the property's own number, not the booking \
site's. free_cancellation_until = the last moment it can be cancelled free, in \
the property's local time; null if non-refundable or not stated. \
"rooms": list the rooms one by one ONLY when the booking itemizes them with \
something per room (its own type, guest count, room number or confirmation \
number) — otherwise []. A room's confirmation_number is only for a room \
confirmed separately from the stay's own; usually null. label = how the \
booking names the room ("Room 1"), else null.
- travelers: the people THIS item is booked for, as the booking itself names \
them: a flight's or train's passengers, a stay's guests, the name a \
reservation, rental or ticket is under. One entry per person. name = their \
full name as the booking prints it, every part kept, written given name(s) then \
family name ("CHEN/SUN WEI MR" is "Sun Wei Chen"), without titles. Issuers \
order names differently (family name first or last); only reorder when the \
booking shows which part is the family name, else keep its order. Never add or \
expand a part it doesn't print: a middle name it leaves out stays out, an \
initial stays an initial ("Sun W Chen"), and parts it runs together stay \
together ("CHEN/SUNWEI" is "Sunwei Chen", "SUNWEICHEN" is "Sunweichen"). \
surname = the family name exactly as printed, ONLY when the booking marks it: \
the part before the slash ("CHEN/SUN" has surname "Chen") or before the comma \
("Chen, Sun Wei"), or a field labeled surname, last name or family name; else \
null. Never infer it from word order or from what looks like a family name: \
in "Sun Wei Chen" with no such mark, surname is null. email = that person's \
own address when the booking shows it: next to them (the passenger's or guest's contact email), or \
as the address the provider's ORIGINAL confirmation was sent to ("To: ...", in \
an email's quoted headers or visible in a screenshot of it) when that \
confirmation is plainly theirs: it greets them by name, or they are the only \
traveler. The To of a later forward is never theirs for that reason. Else \
null. Take the people ONLY from the booking's own content. Whoever sent, \
forwarded or received the message is not a traveler for that reason alone, and \
neither is anyone who merely appears around the booking: a chat contact or \
message author, the name on a device's status bar or notification, an account \
or profile shown in an app's chrome, a travel agent, host, driver or support \
contact, or a signature. [] when the booking names nobody.
- sender_emails: for an email, the From address of every message in the chain, \
read from the quoted forwarding/reply headers in the body ("From: ...", in \
whatever language), ordered from the ORIGINAL message to the most recent \
forward. Include each hop's sender (the airline or hotel too); leave out To/Cc \
recipients and addresses that only appear in the content or a signature. [] \
when there are no such headers, and always [] for an image.
- transit_mode: set each leg's mode, and the item's overall mode (the shared \
value when every leg is the same). Most bookings are one mode (a flight's legs \
are all flights); only a genuinely mixed booking (e.g. ferry + connecting bus) \
has differing leg modes. A leg's confirmation_number is only for a leg ticketed \
separately from the booking-level one; usually null.
- Times are naive local wall-clock with NO offset ("YYYY-MM-DDTHH:MM"; a \
lodging's check-in/check-out may be a bare "YYYY-MM-DD", see above). Give the IANA timezone per \
end when you can tell it from the airport/city; null if unsure rather than \
guessing. Use null for any field the source doesn't state.
- Year: if a date gives a month and day but no year, assume the booking is within \
the next 12 months — use the soonest occurrence of that month/day on or after the \
reference date given with the input (this is the ONE case where you supply a \
value the source doesn't literally state; everything else stays null if unstated)."""


def reference_date_line(today: date | None = None) -> str:
    """The line handed to the model alongside the input so it can resolve a
    year-less date to the next 12 months. Carried in the user turn (not the cached
    system prompt) since it changes by the day. `today` is injectable for tests."""
    today = today or datetime.now(UTC).date()
    return (
        f"Reference date (today): {today.isoformat()}. When a booking date has no "
        "year, use the soonest occurrence of that month/day on or after this date."
    )


def parse_extraction(response: anthropic.types.Message) -> Extraction:
    """Pull the single JSON object out of a Claude reply and validate it against
    `Extraction`. Tolerates stray prose around the object by slicing to the outer
    braces. Raises `ExtractionError` if there's no object or it doesn't validate."""
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ExtractionError("the model returned no JSON object")
    try:
        return Extraction.model_validate(json.loads(text[start : end + 1]))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ExtractionError(f"could not parse extraction: {exc}") from exc
