from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.area import Area
from app.models.base import LocalDateTime, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.models.place import Place
from app.models.trip import Trip, TripMember
from app.models.user import User
from app.services.timekeeping import to_utc


class TripItemKind(StrEnum):
    LODGING = "lodging"  # starts_at = check-in, ends_at = check-out (required, a later date)
    ACTIVITY = "activity"
    # place -> end_place; starts_at = departure, ends_at = arrival. A
    # member's own transit is how the group learns when they come and go.
    TRANSIT = "transit"


class TransitMode(StrEnum):
    """How a transit leg moves. Lives on each segment (a booking can mix modes,
    e.g. a ferry + connecting bus); the item carries the overall mode, which is
    the shared value when every leg agrees or `mixed` when they differ. `mixed`
    is item-level only and is never stored on a segment."""

    FLIGHT = "flight"
    TRAIN = "train"
    BUS = "bus"
    FERRY = "ferry"
    CAR_RENTAL = "car_rental"
    OTHER = "other"
    MIXED = "mixed"


class LodgingType(StrEnum):
    """What kind of place a stay is at."""

    HOTEL = "hotel"
    VACATION_RENTAL = "vacation_rental"  # an Airbnb/VRBO-style whole place
    HOSTEL = "hostel"
    OTHER = "other"


class TripItemSource(StrEnum):
    """Where an item came from. Set when it's made and never changed: an
    imported item the user then edits is still `email`/`image` (see
    `edited_at`)."""

    MANUAL = "manual"  # entered by hand
    EMAIL = "email"  # imported from a forwarded confirmation email
    IMAGE = "image"  # imported from an uploaded screenshot/photo


class TripItemRequirement(StrEnum):
    """How much the participants are expected to be there. A label, not an
    enforcement: people can still decline."""

    MANDATORY = "mandatory"
    RECOMMENDED = "recommended"
    OPTIONAL = "optional"


class TripItemVisibility(StrEnum):
    """What people on the trip who aren't an item's own (its participants and
    owners) see of it. Its own people always see all of it."""

    PRIVATE = "private"  # nothing: the item doesn't exist for them
    # Everything. Activities only: a stay or a booking is its people's own
    # arrangement, so lodging and transit are never open.
    OPEN = "open"
    # An outline: its kind, title, times and who's on it, plus a stay's
    # property and the areas a transit runs between (see item_visibility).
    CLOSED = "closed"


def default_visibility(kind: TripItemKind) -> TripItemVisibility:
    """What an item of `kind` gets when nobody says: an activity is open to the
    trip, a stay or a transit closed."""
    return (
        TripItemVisibility.OPEN if kind is TripItemKind.ACTIVITY else TripItemVisibility.CLOSED
    )


class RsvpStatus(StrEnum):
    GOING = "going"
    MAYBE = "maybe"
    DECLINED = "declined"


class LocalTimeSpan:
    """A start and an optional end, each a naive wall time plus, when known, the
    IANA zone it's read in — the way a ticket prints them, so a flight departs in
    its origin's zone and lands in its destination's. No zone ("dinner at 7 on
    the 17th") is a floating time: shown as written, the client picking a zone
    only when it needs an instant. The `*_utc` columns hold the instants of the
    zoned ends, for ordering, and are derived on every flush by sync_instants;
    nothing writes them directly. Mixed into the models that carry such a span
    (see local_time_span_constraints and register_instant_sync)."""

    starts_at: Mapped[datetime] = mapped_column(LocalDateTime)
    start_timezone: Mapped[str | None] = mapped_column(String(64))
    ends_at: Mapped[datetime | None] = mapped_column(LocalDateTime)
    end_timezone: Mapped[str | None] = mapped_column(String(64))
    starts_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def sync_instants(self) -> None:
        """Recompute the UTC instants from the local time + zone pairs; a
        floating end has none. Reads only this row's columns so it's safe inside
        a flush."""
        if self.starts_at.tzinfo is not None or (
            self.ends_at is not None and self.ends_at.tzinfo is not None
        ):
            raise ValueError("times must be naive local wall times")
        self.starts_at_utc = (
            to_utc(self.starts_at, self.start_timezone) if self.start_timezone else None
        )
        self.ends_at_utc = (
            to_utc(self.ends_at, self.end_timezone)
            if self.ends_at is not None and self.end_timezone
            else None
        )


def local_time_span_constraints() -> tuple[CheckConstraint, ...]:
    """The invariants a LocalTimeSpan's columns must hold, for a table's args."""
    return (
        # Zoned ends are ordered by instant: a westbound flight can land at an
        # earlier local time than it took off. Floating ones by wall time.
        CheckConstraint(
            "ends_at_utc IS NULL OR ends_at_utc >= starts_at_utc", name="instants_ordered"
        ),
        CheckConstraint(
            "start_timezone IS NOT NULL OR ends_at IS NULL OR ends_at >= starts_at",
            name="floating_ordered",
        ),
        # A zoned start with an end has a zoned end; otherwise no end zone. An
        # instant exists exactly when its zone does.
        CheckConstraint(
            "(start_timezone IS NOT NULL AND ends_at IS NOT NULL) = (end_timezone IS NOT NULL)"
            " AND (start_timezone IS NULL) = (starts_at_utc IS NULL)"
            " AND (end_timezone IS NULL) = (ends_at_utc IS NULL)",
            name="zones_consistent",
        ),
    )


def register_instant_sync(*models: type[LocalTimeSpan]) -> None:
    """Keep each model's `*_utc` instants in step with its local times on flush."""
    for model in models:
        event.listen(model, "before_insert", _sync_instants)
        event.listen(model, "before_update", _sync_instants)


def _sync_instants(mapper: object, connection: object, target: LocalTimeSpan) -> None:
    target.sync_instants()


class TripItem(UUIDPrimaryKeyMixin, TimestampMixin, LocalTimeSpan, Base):
    """An entry on a trip's itinerary. Its times are a LocalTimeSpan: for a
    lodging, check-in to check-out; for a transit, the whole booking's departure
    to final arrival (with the legs in transit_segments)."""

    __tablename__ = "trip_items"
    __table_args__ = (
        *local_time_span_constraints(),
        CheckConstraint(
            "transit_mode IS NULL OR kind = 'transit'", name="transit_mode_only_transit"
        ),
        # Only an activity can be open to the whole trip (see TripItemVisibility).
        CheckConstraint(
            "kind = 'activity' OR visibility <> 'open'", name="open_only_activity"
        ),
        # A stay always has a check-out, on a later (local) date than its
        # check-in: at least one night.
        CheckConstraint(
            "kind <> 'lodging' OR (ends_at IS NOT NULL AND ends_at::date > starts_at::date)",
            name="stay_spans_a_night",
        ),
        # An item links to at most the one receipt it came from, of its own
        # source's type. (A receipt may be gone — the link is then null.)
        CheckConstraint(
            "(source_email_receipt_id IS NULL OR source = 'email')"
            " AND (source_image_id IS NULL OR source = 'image')",
            name="source_link_matches",
        ),
        Index("ix_trip_items_trip_id_starts_at", "trip_id", "starts_at"),
    )

    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    kind: Mapped[TripItemKind] = mapped_column(str_enum(TripItemKind, "trip_item_kind"))
    requirement: Mapped[TripItemRequirement | None] = mapped_column(
        str_enum(TripItemRequirement, "trip_item_requirement")
    )
    # Always set by whoever makes the item (see default_visibility).
    visibility: Mapped[TripItemVisibility] = mapped_column(
        str_enum(TripItemVisibility, "trip_item_visibility")
    )
    # Optional when the item has a place: it's then known by the place's name
    # (see display_title). The API requires one or the other.
    title: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    # Booking reference / record locator for the whole item — a flight PNR, a
    # hotel confirmation number, etc. Null for items that aren't a booking.
    confirmation_number: Mapped[str | None] = mapped_column(String(120))
    # The reference of whoever the item was booked through, when that's not the
    # provider itself — a travel agent's or booking site's booking number. One
    # booking can cover several items (an agent's three hotels: three items, each
    # with its hotel's confirmation_number, all sharing this). Null for a direct
    # booking, whose one reference is the confirmation_number.
    booking_number: Mapped[str | None] = mapped_column(String(120))
    # The booking's overall transport mode, carried down from its legs (the
    # shared value, or `mixed`). Only set for transit items. Clients read this
    # for a one-glance type instead of inspecting the legs.
    transit_mode: Mapped[TransitMode | None] = mapped_column(
        str_enum(TransitMode, "transit_mode")
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(60)), default=list, server_default=text("'{}'")
    )
    # starts_at/ends_at (+ zones, + derived *_utc) come from LocalTimeSpan.
    image_url: Mapped[str | None] = mapped_column(String(2048))

    place_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("places.id", ondelete="SET NULL"), index=True
    )
    end_place_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("places.id", ondelete="SET NULL")
    )
    # Who added it, for the record. It grants nothing by itself: whoever adds
    # an item starts out as its owner (see `owners`), and that can move on.
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Where it came from, and for an import the receipt it was read from — so
    # the user can check it against (or show staff) the original. Deleting
    # the receipt keeps the item and clears the link.
    source: Mapped[TripItemSource] = mapped_column(
        str_enum(TripItemSource, "trip_item_source"),
        default=TripItemSource.MANUAL,
        server_default=TripItemSource.MANUAL.value,
    )
    source_email_receipt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("r_email.id", ondelete="SET NULL"), index=True
    )
    source_image_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("r_images.id", ondelete="SET NULL"), index=True
    )
    # The last time a person changed the booking itself — its kind, title,
    # times, places, references, lodging details, rooms or legs — and who.
    # Never set by an import, and not by changes to who's on it (or in which
    # room), its visibility, requirement, notes or tags. On an imported item,
    # set means "no longer exactly what the booking said".
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    edited_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )

    trip: Mapped[Trip] = relationship(back_populates="items")
    place: Mapped[Place | None] = relationship(foreign_keys=[place_id])
    end_place: Mapped[Place | None] = relationship(foreign_keys=[end_place_id])
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    edited_by: Mapped[User | None] = relationship(foreign_keys=[edited_by_id])
    participants: Mapped[list[TripItemParticipant]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TripItemParticipant.created_at",
    )
    # Who the item belongs to (see TripItemOwner).
    owners: Mapped[list[TripItemOwner]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TripItemOwner.created_at",
    )
    # A transit booking's legs, in order. Always at least one for transit (a
    # plain hop is a single leg); empty for every other kind. The item's own
    # span (starts_at/ends_at, place/end_place) is kept as the first leg's
    # departure and the last leg's arrival, so the itinerary and every
    # cross-kind sort keep reading one row; the per-leg detail and the layovers
    # between legs live here.
    transit_segments: Mapped[list[TripItemTransitSegment]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TripItemTransitSegment.position",
    )
    # A stay's details beyond its span and place. Only ever set on a lodging;
    # optional even then (a stay entered by hand may have none).
    lodging: Mapped[TripItemLodging | None] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )
    # A stay's rooms, in order, when someone has bothered to spell them out —
    # optional, and empty for most stays (and for every other kind). Who sleeps
    # where is each participant's `room_id`.
    rooms: Mapped[list[TripItemLodgingRoom]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TripItemLodgingRoom.position",
    )

    @property
    def owner_members(self) -> list[TripMember]:
        """The trip members who own the item."""
        return [row.member for row in self.owners]

    @property
    def area(self) -> Area | None:
        """A transit's area of departure (its start place's), for telling the
        trip where someone leaves from without naming the station. Null for
        other kinds."""
        if self.kind is not TripItemKind.TRANSIT or self.place is None:
            return None
        return self.place.area

    @property
    def end_area(self) -> Area | None:
        """A transit's area of arrival (its end place's). Null for other kinds."""
        if self.kind is not TripItemKind.TRANSIT or self.end_place is None:
            return None
        return self.end_place.area

    @property
    def has_source(self) -> bool:
        """Whether the original it was imported from can still be fetched."""
        return self.source_email_receipt_id is not None or self.source_image_id is not None

    @property
    def display_title(self) -> str:
        """What to call the item: its title, else its place's name, else its kind
        (a place can be unnamed, or deleted out from under the item).

        This is text the server chooses, so it is in the one language the
        server writes in: English, like a notification. That holds for every
        app version, and for a place stored under its native name. An app that
        wants the name in another language builds it from `title` and
        `place.names` itself."""
        if not self.title and self.place is not None and self.place.name:
            return self.place.name_in("en")
        return self.redacted_title

    @property
    def redacted_title(self) -> str:
        """What to call the item to someone who can't see its place (see
        item_visibility): its title, else its kind."""
        return self.title or self.kind.value.capitalize()


class TripItemTransitSegment(UUIDPrimaryKeyMixin, TimestampMixin, LocalTimeSpan, Base):
    """One leg of a transit booking: a single vehicle movement from one place to
    another, its times a LocalTimeSpan like the item's. A leg always has a
    departure; its arrival may be unknown (`ends_at` null). The gap between one
    leg's arrival and the next's departure is a layover, which the itinerary
    derives — it is never stored.
    """

    __tablename__ = "trip_item_transit_segments"
    # What a leg holds, for the code that copies or compares legs.
    FIELDS = (
        "position",
        "starts_at",
        "start_timezone",
        "ends_at",
        "end_timezone",
        "place_id",
        "end_place_id",
        "carrier",
        "flight_number",
        "transit_mode",
        "confirmation_number",
    )
    __table_args__ = (
        *local_time_span_constraints(),
        # Deferred so replacing a booking's legs (delete old, insert new at the
        # same positions) doesn't trip the constraint mid-flush.
        UniqueConstraint(
            "trip_item_id",
            "position",
            name="uq_transit_segment_position",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index("ix_transit_segments_item_position", "trip_item_id", "position"),
    )

    trip_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE")
    )
    # 0-based order of the leg within the booking.
    position: Mapped[int] = mapped_column(SmallInteger)
    # starts_at/ends_at (+ zones, + derived *_utc) come from LocalTimeSpan.
    place_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("places.id", ondelete="SET NULL")
    )
    end_place_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("places.id", ondelete="SET NULL")
    )
    # Operator and service number for the leg, e.g. ("ANA", "NH7").
    carrier: Mapped[str | None] = mapped_column(String(120))
    flight_number: Mapped[str | None] = mapped_column(String(40))
    # This leg's transport mode (never `mixed` — that's an item-level summary).
    transit_mode: Mapped[TransitMode | None] = mapped_column(
        str_enum(TransitMode, "transit_mode")
    )
    # A reference for this leg specifically, when it's ticketed separately from
    # the booking-level confirmation on the item (e.g. a codeshare or a
    # multimodal leg). Usually null — the booking reference lives on the item.
    confirmation_number: Mapped[str | None] = mapped_column(String(120))

    item: Mapped[TripItem] = relationship(back_populates="transit_segments")
    place: Mapped[Place | None] = relationship(foreign_keys=[place_id])
    end_place: Mapped[Place | None] = relationship(foreign_keys=[end_place_id])


class TripItemLodging(TimestampMixin, Base):
    """The details of a stay that only a stay has, one row per lodging item
    (keyed by it). The stay's check-in/check-out are the item's own span, the
    property is the item's place, who's staying are its participants, and its
    rooms (type, guests, who's in each) are the item's optional `rooms`; this
    holds the rest. Every field is optional: a booking states what it states.
    Imported values are the user's to edit — changing them changes the trip,
    not the booking."""

    __tablename__ = "trip_item_lodgings"
    # The editable details, as sent and read through the API's `lodging`.
    FIELDS = ("property_type", "phone", "free_cancellation_until")

    trip_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE"), primary_key=True
    )
    property_type: Mapped[LodgingType | None] = mapped_column(
        str_enum(LodgingType, "lodging_type")
    )
    # As the booking names it, e.g. "Deluxe King, City View".
    # The property's own number, as printed.
    phone: Mapped[str | None] = mapped_column(String(40))
    # Last moment the stay can be cancelled free of charge: a naive wall time
    # read in the stay's check-in zone (the property's), like the item's times.
    free_cancellation_until: Mapped[datetime | None] = mapped_column(LocalDateTime)

    item: Mapped[TripItem] = relationship(back_populates="lodging")


class TripItemLodgingRoom(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One room of a stay, for a booking that spells its rooms out (or someone
    who wants to say who sleeps where). Entirely optional: a stay with no rows
    here is just a stay. Every field is optional too — "Room 1" with nothing
    else is fine. The people in it are the stay's participants whose `room_id`
    points here; the database keeps that pointer within the same stay."""

    __tablename__ = "trip_item_lodging_rooms"
    # The editable fields of a room, as sent and read through the API's `rooms`.
    FIELDS = ("label", "room_number", "room_type", "guests", "confirmation_number")
    __table_args__ = (
        # Deferred so reordering rooms doesn't trip it mid-flush.
        UniqueConstraint(
            "trip_item_id",
            "position",
            name="uq_lodging_room_position",
            deferrable=True,
            initially="DEFERRED",
        ),
        # The target of the participants' (item_id, room_id) foreign key, which
        # is what keeps a participant's room on their own stay.
        UniqueConstraint("trip_item_id", "id", name="uq_lodging_room_item"),
        CheckConstraint("guests IS NULL OR guests >= 1", name="guests_positive"),
    )

    trip_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE")
    )
    # 0-based order of the room within the stay.
    position: Mapped[int] = mapped_column(SmallInteger)
    # What to call it, e.g. "Room 1" or "Kids' room". Null: the client numbers it.
    label: Mapped[str | None] = mapped_column(String(60))
    # The property's number for it, often only known at check-in.
    room_number: Mapped[str | None] = mapped_column(String(40))
    room_type: Mapped[str | None] = mapped_column(String(200))
    guests: Mapped[int | None] = mapped_column(SmallInteger)
    # A reference for this room alone, when it's booked separately from the
    # stay's own confirmation_number. Usually null.
    confirmation_number: Mapped[str | None] = mapped_column(String(120))

    item: Mapped[TripItem] = relationship(back_populates="rooms")

    @property
    def occupant_ids(self) -> list[uuid.UUID]:
        """The trip-member ids of the stay's participants in this room."""
        return [p.member_id for p in self.item.participants if p.room_id == self.id]


register_instant_sync(TripItem, TripItemTransitSegment)


class TripItemParticipant(TimestampMixin, Base):
    """Who an item is for, by trip member, so it can include people with no
    account. There's no implicit "everyone": an item for the whole trip lists
    every member. Participants see the whole item whatever its visibility.

    `status` is an optional RSVP-style answer, kept for later; null means none
    given. Removing someone from the trip takes their rows with them.
    """

    __tablename__ = "trip_item_participants"
    __table_args__ = (
        # A participant's room must be a room of the same stay. Deferred so a
        # rooms edit can reassign people and add/remove rooms in any order;
        # a null room_id satisfies it (MATCH SIMPLE).
        ForeignKeyConstraint(
            ["item_id", "room_id"],
            ["trip_item_lodging_rooms.trip_item_id", "trip_item_lodging_rooms.id"],
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE"), primary_key=True
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_members.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    status: Mapped[RsvpStatus | None] = mapped_column(str_enum(RsvpStatus, "rsvp_status"))
    # Which of the stay's rooms they're in, if anyone has said. Lodging only.
    # Deleting the room just unassigns them (they stay on the stay).
    room_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("trip_item_lodging_rooms.id", ondelete="SET NULL"), index=True
    )

    item: Mapped[TripItem] = relationship(back_populates="participants")
    member: Mapped[TripMember] = relationship()
    room: Mapped[TripItemLodgingRoom | None] = relationship(
        primaryjoin="TripItemParticipant.room_id == TripItemLodgingRoom.id",
        foreign_keys=[room_id],
    )


class TripItemOwner(TimestampMixin, Base):
    """Who an item belongs to, by trip member: the ones who may delete it and
    change its visibility. Whoever adds an item owns it to begin with, whether
    or not they're on it (someone adding a parent's flight owns it without
    being a participant), and an item can have several owners. Removing someone
    from the trip takes their ownership with them."""

    __tablename__ = "trip_item_owners"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE"), primary_key=True
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_members.id", ondelete="CASCADE"), primary_key=True, index=True
    )

    item: Mapped[TripItem] = relationship(back_populates="owners")
    member: Mapped[TripMember] = relationship()
