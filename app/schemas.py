import re
import unicodedata
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_serializer,
    field_validator,
    model_validator,
    StringConstraints,
)

from app import api_versions
from app.models import (
    AppPlatform,
    CreditEntryKind,
    EmailReceiptStatus,
    LodgingType,
    NotificationCategory,
    NotificationChannel,
    PlacePhotoSource,
    PushPlatform,
    RsvpStatus,
    TransitMode,
    TripItemKind,
    TripItemRequirement,
    TripItemSource,
    TripItemVisibility,
    TripRole,
)
from app.services.place_languages import normalise as normalise_language
from app.services.timekeeping import is_valid_timezone


def _valid_timezone(value: str) -> str:
    if not is_valid_timezone(value):
        raise ValueError(f"unknown IANA timezone: {value!r}")
    return value


TimezoneName = Annotated[str, AfterValidator(_valid_timezone)]
Email = Annotated[EmailStr, AfterValidator(str.lower)]
Url = Annotated[str, Field(max_length=2048)]
Tag = Annotated[str, Field(min_length=1, max_length=60)]


DISPLAY_NAME_MAX = 50
LEGAL_NAME_PART_MAX = 60

# Invisible or control characters: direction overrides and zero-width
# characters can disguise a name ("Sun" spelled to look like someone else's)
# or break the layout of anywhere it's shown. The zero-width joiner stays,
# for emoji built of several (family, skin tones).
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp"})
_ZERO_WIDTH_JOINER = "\u200d"
_LINK = re.compile(r"://|\bwww\.", re.IGNORECASE)


def _clean_display_name(value: str) -> str:
    """What people see a person called, by everyone on their trips, in
    notifications and on rosters: trimmed, inner spaces collapsed, at most
    DISPLAY_NAME_MAX characters, with a letter or digit in it. Emoji are
    fine; invisible characters and links aren't, since it's shown to others
    with no say in it."""
    value = " ".join(unicodedata.normalize("NFC", value).split())
    if not value:
        raise ValueError("can't be blank")
    if len(value) > DISPLAY_NAME_MAX:
        raise ValueError(f"at most {DISPLAY_NAME_MAX} characters")
    if any(
        unicodedata.category(ch) in _HIDDEN_CATEGORIES and ch != _ZERO_WIDTH_JOINER
        for ch in value
    ):
        raise ValueError("can't contain invisible or control characters")
    if not any(ch.isalnum() for ch in value):
        raise ValueError("needs at least one letter or digit")
    if _LINK.search(value):
        raise ValueError("can't contain a link")
    return value


DisplayName = Annotated[str, AfterValidator(_clean_display_name)]

# Typographic apostrophes, stored as the plain one airlines print.
_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "`": "'"})
_LEGAL_SEPARATORS = frozenset(" -'")


def _is_latin_letter(ch: str) -> bool:
    return unicodedata.category(ch).startswith("L") and "LATIN" in unicodedata.name(ch, "")


def _clean_legal_name_part(value: str | None) -> str | None:
    """One part of a legal name (first, middle or last), as on the passport's
    Latin-script name: Latin letters, accents included ("José", "Müller"),
    joined by single spaces, hyphens or apostrophes. Nothing else: digits,
    other punctuation and other scripts don't appear on a booking, which
    prints passport names in plain letters (matching folds the accents
    away). Trimmed; blank means none, so a PATCH with "" clears it as null
    does."""
    if value is None:
        return None
    value = " ".join(unicodedata.normalize("NFC", value).translate(_APOSTROPHES).split())
    if not value:
        return None
    if len(value) > LEGAL_NAME_PART_MAX:
        raise ValueError(f"at most {LEGAL_NAME_PART_MAX} characters")
    for i, ch in enumerate(value):
        if ch in _LEGAL_SEPARATORS:
            if i == 0 or i == len(value) - 1 or value[i - 1] in _LEGAL_SEPARATORS:
                raise ValueError(
                    "spaces, hyphens and apostrophes go between letters, one at a time"
                )
        elif not (_is_latin_letter(ch) or (i and unicodedata.combining(ch))):
            raise ValueError(
                "use the Latin letters of the name on your passport, with spaces, "
                f"hyphens or apostrophes (not {ch!r})"
            )
    return value


# One part of a legal name; see `_clean_legal_name_part`.
NamePart = Annotated[str | None, AfterValidator(_clean_legal_name_part)]


class ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- users ---


class UserCreate(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    display_name: DisplayName
    # Their legal name, as on their passport; all optional.
    first_name: NamePart = None
    middle_name: NamePart = None
    last_name: NamePart = None
    avatar_url: Url | None = None


class UserUpdate(BaseModel):
    display_name: DisplayName | None = None
    first_name: NamePart = None
    middle_name: NamePart = None
    last_name: NamePart = None
    avatar_url: Url | None = None


class UserRead(ReadModel):
    id: uuid.UUID
    email: str
    display_name: str
    avatar_url: str | None
    created_at: datetime


class UserPrivateRead(UserRead):
    """An account as its owner (or an admin) sees it: with their legal name,
    which nobody else on a trip gets."""

    first_name: str | None
    middle_name: str | None
    last_name: str | None


class AccountDeletionRequest(BaseModel):
    # Checked again before anything is deleted. No minimum: a wrong guess is a 401.
    password: str = Field(max_length=128)


class TripRef(ReadModel):
    """A trip named in passing: enough to show and link to it."""

    id: uuid.UUID
    title: str
    start_date: date
    end_date: date


class BlockingTrip(TripRef):
    """A trip the account owns that someone else with an account is on. Before
    the account can go, it has to be handed to one of them (POST
    /trips/{id}/owner), they have to be taken off it, or it has to be deleted.
    `reason` is a code for clients to branch on (only "registered_members" so
    far), `message` says the same for a person, and `registered_members` are
    who's in the way, which is also who it can be handed to: organizers first,
    then in roster order."""

    reason: Literal["registered_members"]
    message: str
    registered_members: list["TripMemberRead"]


class DeletedTrip(TripRef):
    """An owned trip that goes with the account. `guests` are the others on it
    (none with an account), who lose the plan with it."""

    guests: list["TripMemberRead"]


class AccountDeletionEligibility(ReadModel):
    """What deleting the account would do, for the confirmation screen."""

    # False while any trip is blocking.
    can_delete: bool
    # Forfeited: credits aren't cashed out (store refunds go through Apple).
    credits_balance_cents: int
    blocking_trips: list[BlockingTrip]
    # Owned trips with nobody else on them, or only guests without an account.
    trips_to_delete: list[DeletedTrip]
    # Trips they're on but don't own: they stay on as a guest without an
    # account (the email and any name the organizer gave them).
    trips_as_guest: list[TripRef]


class AdminUserPage(BaseModel):
    """A page of users for the admin dashboard, newest first, plus the total
    across all pages for the pager."""

    items: list[UserPrivateRead]
    total: int
    limit: int
    offset: int


class AdminTripRead(ReadModel):
    """A trip row for the admin management dashboard: the trip, its owner's
    email, and how many people are on it."""

    id: uuid.UUID
    title: str
    owner_email: str
    start_date: date
    end_date: date
    member_count: int
    created_at: datetime


class AdminTripPage(BaseModel):
    """A page of trips for the admin dashboard, newest first, plus the total
    across all pages for the pager."""

    items: list[AdminTripRead]
    total: int
    limit: int
    offset: int


# --- auth ---


class Credentials(BaseModel):
    email: Email
    # No minimum here: a too-short guess is a failed login, not a 422.
    password: str = Field(max_length=128)


class EmailVerificationRequest(BaseModel):
    email: Email
    code: str = Field(min_length=1, max_length=12)
    # The password they registered with. No minimum: a wrong one is a 400.
    password: str = Field(max_length=128)


class ResendCodeRequest(BaseModel):
    email: Email


class ForgotPasswordRequest(BaseModel):
    email: Email


class PasswordResetRequest(BaseModel):
    # From the emailed link, after "#token=".
    token: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=8, max_length=128)


class VerificationSent(BaseModel):
    """A code is on its way to `email`, good until `expires_at`."""

    email: str
    expires_at: datetime


class TokenRead(BaseModel):
    """`token` goes in the `Authorization: Bearer` header of later requests."""

    token: str
    expires_at: datetime
    user: UserPrivateRead


# --- areas (the place-on-the-map a place sits in) ---


class AreaBase(BaseModel):
    kind: str | None = Field(default=None, max_length=60)
    level: int | None = None
    parent_id: uuid.UUID | None = None
    # The cover image and the attribution that must be shown with it. Denormalized
    # onto the area so ordinary reads never touch area_photos. Settable by hand.
    default_photo_url: Url | None = None
    default_photo_attribution: str | None = Field(default=None, max_length=500)
    default_photo_attribution_url: Url | None = None


class AreaCreate(AreaBase):
    name: str = Field(min_length=1, max_length=200)


class AreaUpdate(AreaBase):
    name: str | None = Field(default=None, min_length=1, max_length=200)


class AreaRef(ReadModel):
    """A compact reference to an area, e.g. the country a city sits in, enough
    to label a search result ("Paris · France") without a second request."""

    id: uuid.UUID
    name: str
    kind: str | None


class AreaPhotoRead(ReadModel):
    """A curated area photo. `url` is a hotlink to the provider's CDN (Unsplash);
    `attribution`/`attribution_url` must be shown with the image."""

    id: uuid.UUID
    url: str
    source: str
    attribution: str | None
    attribution_url: str | None
    position: int
    width: int | None
    height: int | None
    color: str | None


class AreaRead(ReadModel):
    id: uuid.UUID
    name: str
    kind: str | None
    level: int | None
    parent_id: uuid.UUID | None
    parent: AreaRef | None = None
    # Just the cover (from the area row); the candidate photos are not loaded on
    # ordinary reads — see AreaDetailRead for those.
    default_photo_url: str | None
    default_photo_attribution: str | None
    default_photo_attribution_url: str | None
    created_at: datetime
    updated_at: datetime


class AreaDetailRead(AreaRead):
    """A single area plus its candidate photos — the admin/detail view. Loading
    `photos` here keeps area_photos off the hot read paths (trip lists, search)."""

    photos: list[AreaPhotoRead] = []


class AdminAreaPage(BaseModel):
    """A page of areas for the admin dashboard, in the same order as the
    client search (best match first with `q`, else alphabetical), plus the
    total across all pages for the pager."""

    items: list[AreaRead]
    total: int
    limit: int
    offset: int


class AreaPhotosRefreshRequest(BaseModel):
    """The area ids a trip flagged as missing photos (its areas_missing_photos)."""

    area_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class AreaPhotosRefreshResponse(BaseModel):
    """Current state of the requested areas, keyed by id, after a best-effort
    fetch — the client patches its cover images by id. Ids that don't match an
    area are omitted."""

    areas: dict[uuid.UUID, AreaRead]


# --- places (specific spots in our catalogue) ---


# A language as we store it: a phone's code for it ("he"), not Google's older
# one ("iw").
LanguageCode = Annotated[str, AfterValidator(normalise_language)]


class PlaceBase(BaseModel):
    category: str | None = Field(default=None, max_length=60)
    # Meaning depends on `category`: the IATA code for an "airport".
    code: str | None = Field(default=None, min_length=1, max_length=20)
    notes: str | None = None
    photo_url: Url | None = None
    address: str | None = Field(default=None, max_length=500)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    timezone: TimezoneName | None = None


class PlaceUpdate(PlaceBase):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    # The language `name` / `address` are in (BCP-47, "ja"). Changing either
    # without saying clears its language.
    name_language: LanguageCode | None = Field(default=None, min_length=2, max_length=35)
    address_language: LanguageCode | None = Field(default=None, min_length=2, max_length=35)
    area_id: uuid.UUID | None = None
    google_place_id: str | None = Field(default=None, min_length=1, max_length=255)


class PlaceCreate(BaseModel):
    """The one thing a client supplies to register a place: a Google place id.
    Everything else is filled in later (enrichment, then review)."""

    google_place_id: str = Field(min_length=1, max_length=255)
    # The autocomplete session the id was picked from, if any (see
    # GET /places/proximity-search/{trip_id}). Passed on to Google so the
    # search and the pick are billed as one session.
    session_token: str | None = Field(default=None, max_length=100)


class PlacePrediction(BaseModel):
    """One autocomplete suggestion. Pick it by sending `google_place_id` (and
    the search's session_token) to POST /places. `source` says where the
    suggestion came from. Today it is always "google", but our own places will
    be mixed in later."""

    source: Literal["google"] = "google"
    google_place_id: str
    name: str
    secondary_text: str | None = None
    types: list[str] = []
    # Straight-line distance from where the search was biased, when it was.
    distance_m: int | None = None


class AreaGeocodeRequest(BaseModel):
    """Which areas to look up on Google. Without `area_ids`, the next `limit`
    areas that have never been geocoded or are due a refresh."""

    area_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)
    limit: int = Field(default=50, ge=1, le=200)
    # Look up the given areas even if their coordinates are recent.
    force: bool = False


class AreaGeocodeResponse(BaseModel):
    geocoded: int
    not_found: int
    failed: int
    # Areas still waiting for a first lookup or a refresh after this batch.
    remaining: int


class PhotoAttribution(ReadModel):
    display_name: str | None
    uri: str | None


class CoverPhoto(ReadModel):
    """A ready-to-load cover photo for a place. `source` says whose it is.

    "google": `url` is good for an <img src> but is ephemeral (embeds the key,
    redirects to a short-lived CDN URL) — never store it or the image. Each
    load is billed. `is_stale` flags a cache past the 30-day cap that should be
    refreshed.

    "wravel": one of our own photos, picked for the place. `url` always serves
    the same image, so the image may be kept on the device. Never stale.

    Either way `attributions`, when there are any, must be shown with the image."""

    url: str
    attributions: list[PhotoAttribution]
    is_stale: bool
    source: Literal["google", "wravel"] = "google"


class PlacePhotoRead(ReadModel):
    """One of our own photos of a place (not Google's). `url` serves the image
    to anyone, with no token, and never changes what it serves. `created_at` is
    when it was uploaded. `source_url` is set exactly when `source_type` is
    "external"; `attribution` is the credit shown with the photo, `note` is for
    staff only."""

    id: uuid.UUID
    place_id: uuid.UUID
    url: str
    source_type: PlacePhotoSource
    source_url: str | None
    uploaded_by_id: uuid.UUID | None
    attribution: str | None
    note: str | None
    width: int
    height: int
    byte_size: int
    is_cover: bool
    created_at: datetime


class PlacePhotoUpdate(BaseModel):
    """Changes to where a photo is said to come from (only the fields sent)."""

    source_type: PlacePhotoSource | None = None
    source_url: Url | None = None
    uploaded_by_id: uuid.UUID | None = None
    attribution: str | None = Field(default=None, max_length=500)
    note: str | None = None


class PlaceCoverPhotoSet(BaseModel):
    """The photo to show for the place; null goes back to Google's."""

    photo_id: uuid.UUID | None


class PlaceRead(ReadModel):
    """`name` and `address` are in the place's own language when we know it
    ("ホテル奏 新宿"); `name_language` / `address_language` say which (BCP-47,
    null when unknown), and `names` / `addresses` hold every language we have,
    by code, the native one included: {"en": "Hotel Kanade Shinjuku", "ja":
    "ホテル奏 新宿"}. That is the contract from API version 2026-12-11
    (api_versions.NATIVE_PLACE_NAMES). An app older than that gets the English
    name and address in `name` and `address`, as it always did."""

    id: uuid.UUID
    name: str | None
    name_language: str | None = None
    names: dict[str, str] = {}
    category: str | None
    code: str | None
    notes: str | None
    photo_url: str | None
    address: str | None
    address_language: str | None = None
    addresses: dict[str, str] = {}
    latitude: float | None
    longitude: float | None
    timezone: str | None
    area_id: uuid.UUID | None
    area: AreaRead | None
    google_place_id: str | None
    # The raw google_data blob is intentionally not exposed; cover_photo is the
    # supported way to get a venue image (see services.google_places).
    cover_photo: CoverPhoto | None
    google_fetched_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @field_validator("names", "addresses", mode="before")
    @classmethod
    def _none_is_empty(cls, value: Any) -> Any:
        return {} if value is None else value

    @model_validator(mode="after")
    def _english_for_older_apps(self) -> Self:
        if api_versions.current() >= api_versions.NATIVE_PLACE_NAMES:
            return self
        # Only a name known to be in another language is swapped. One whose
        # language we don't know (typed, or printed on a booking) is ours, and
        # goes out as it is, to every app.
        for field, known in (("name", self.names), ("address", self.addresses)):
            english = known.get("en")
            if english and getattr(self, f"{field}_language") not in (None, "en"):
                setattr(self, field, english)
                setattr(self, f"{field}_language", "en")
        return self



class PlaceUsage(BaseModel):
    """How much a place is used, counted from the trips as they stand. An
    active trip is one that hasn't ended yet."""

    trip_count: int = 0
    # People across those trips; someone on two of them counts twice.
    member_count: int = 0
    active_trip_count: int = 0
    active_member_count: int = 0


class AdminPlaceRead(PlaceRead):
    """A place as the management console lists it: with how much it is used."""

    usage: PlaceUsage = PlaceUsage()


class PlacesRefreshRequest(BaseModel):
    """The ids the itinerary flagged as stale (its `stale_place_ids`)."""

    place_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    # Override the staleness threshold for this request: refresh any place whose
    # cache is older than this many days. 0 forces a refresh of every id given;
    # omit to use the server default (google_cache_refresh_days).
    refresh_after_days: int | None = Field(default=None, ge=0)


class PlacesRefreshResponse(BaseModel):
    """Current state of the requested places, keyed by id, after a best-effort
    refresh — the client patches its cards (and their cover photos) by id."""

    places: dict[uuid.UUID, PlaceRead]


# --- trips ---


class TripMemberCreate(BaseModel):
    """A person on the trip, by email. They needn't have an account: the row is
    linked to one as soon as it exists.

    `name` is what to call them until they have an account, whose own name
    then takes over. On a roster PATCH, leave it out to keep the name they
    have; null clears it."""

    email: Email
    name: DisplayName | None = None
    role: TripRole = TripRole.MEMBER


def _unique_emails(members: list[TripMemberCreate] | None) -> list[TripMemberCreate] | None:
    if members is not None and len({m.email for m in members}) != len(members):
        raise ValueError("each email may appear only once")
    return members


TripMembersIn = Annotated[list[TripMemberCreate], AfterValidator(_unique_emails)]


class TripMemberUpdate(BaseModel):
    """Edit one person on the roster. Leave a field out to keep it. A null
    `name` clears it; `role` can't be null. Their email can't change here."""

    name: DisplayName | None = None
    role: TripRole | None = None


class TripMemberRead(ReadModel):
    id: uuid.UUID
    email: str
    # What to call them: their account's display name once linked, else the
    # name the organizer gave them. Null when there's neither.
    display_name: str | None
    # Null while no account has this email.
    user: UserRead | None
    role: TripRole
    created_at: datetime


class OwnershipTransfer(BaseModel):
    # A member of the trip with an account.
    member_id: uuid.UUID


class TripCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    start_date: date
    end_date: date
    cover_image_url: Url | None = None
    # Seeds every day of the trip with this zone; each day can be edited after.
    timezone: TimezoneName | None = None
    # Areas (countries/cities) this trip covers. Deduped; unknown ids 404.
    area_ids: list[uuid.UUID] = Field(default_factory=list)
    # People to add besides the creator, who is always on as an organizer.
    members: TripMembersIn = Field(default_factory=list)
    # Make this trip an extension of one the caller is on: a full trip of
    # its own (own roster, days, items, bill) that joins the parent's group,
    # or starts one. Its dates are free. 404 if the caller isn't on the parent.
    extends_trip_id: uuid.UUID | None = None
    # The charge POST /trips/quote showed the user. If the server would now
    # charge something else, the trip isn't created (409) so nobody pays a
    # price they didn't see.
    expected_price_cents: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _dates_ordered(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self


class TripUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    cover_image_url: Url | None = None
    # Omit to leave areas untouched; a list (even empty) replaces the whole set.
    area_ids: list[uuid.UUID] | None = None
    # Omit to leave the roster untouched; a list replaces it, matched by email:
    # listed people keep their row (role updated), new ones are added, and
    # anyone missing is removed with their personal items and RSVPs. The owner
    # is always kept, as an organizer, whether listed or not.
    members: TripMembersIn | None = None
    # Tell the trip's other members what changed: in their inbox, and as a
    # push if they allow it. Nothing is sent if the edit changes nothing.
    notify_members: bool = False
    # The charge POST /trips/{id}/quote showed the user; 409 if it differs now.
    expected_price_cents: int | None = Field(default=None, ge=0)


class TripRead(ReadModel):
    id: uuid.UUID
    owner_id: uuid.UUID
    title: str
    description: str | None
    start_date: date
    end_date: date
    cover_image_url: str | None
    # Set when this trip is linked to others. `group_id` is the cluster it
    # belongs to; `extends_trip_id` is the trip it was created by extending
    # (null if that trip has since been deleted). Both null for a standalone
    # trip. Read-only here: links are made by extending a trip.
    group_id: uuid.UUID | None = None
    extends_trip_id: uuid.UUID | None = None
    # What the trip costs today, for its length and roster under the rate
    # table it was created with. Not what has been paid for it: see /credits.
    price_cents: int
    # That rate table's key: GET /pricing/schedule?key=... gives its brackets,
    # for pricing an edit locally. New trips get the current one.
    price_schedule: str
    # The last chance to change the trip: 24h into day 1, read in the zone the
    # trip starts in (UTC-12 if it has none). Refunds stop here too, and the
    # start date can no longer change. Moves only when the dates, or the zones
    # or place of the first or last day, change, and never once it has passed.
    # In a trip list entry it is the lead trip's own, like price_cents.
    locks_at: datetime
    # Resolved from the stored area_ids, in order; ids that no longer match an
    # area are dropped (and pruned from storage) so none surface as blanks.
    areas: list[AreaRead] = Field(default_factory=list)
    # The subset of `areas` that have no photo yet. Render the trip now, then —
    # if this is non-empty — call POST /areas/refresh-photos with these ids to
    # fetch covers and patch them in. (Two-step, like places' stale_place_ids.)
    areas_missing_photos: list[uuid.UUID] = Field(default_factory=list)
    # Everyone on the trip, owner included, in the order they were added.
    members: list[TripMemberRead]
    created_at: datetime
    updated_at: datetime


class TripListEntry(TripRead):
    """One card in the caller's trip list: a trip, plus the caller's other
    trips in its group nested under it. The lead trip is the one none of the
    others were extended from (the earliest, if links were broken).

    Here `start_date`/`end_date` span the caller's whole journey, this trip
    and its extensions together, not the lead trip's own dates; those come
    from GET /trips/{id}. Each extension keeps its own.

    `price_cents` is the lead trip's own price; extensions carry theirs.
    """

    # The caller's other trips in this trip's group (its extensions, and
    # trips extended off those), by start date. Empty for a standalone trip.
    extensions: list[TripRead] = Field(default_factory=list)


class TripDayUpdate(BaseModel):
    """Days are made and removed with the trip's dates; this edits one."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    # First entry is the default zone for items added to the day.
    timezones: list[TimezoneName] | None = Field(default=None, max_length=8)
    place_id: uuid.UUID | None = None

    @field_validator("timezones")
    @classmethod
    def _dedupe(cls, zones: list[str] | None) -> list[str] | None:
        return list(dict.fromkeys(zones)) if zones is not None else None


class TripDayRead(ReadModel):
    date: date
    day_number: int
    name: str | None
    timezones: list[str]
    place: PlaceRead | None
    created_at: datetime
    updated_at: datetime


# --- trip items ---


class ParticipantSet(BaseModel):
    """One person an item is for. `status` is an optional RSVP-style answer;
    leave it out to keep whatever they had (none, for someone new)."""

    member_id: uuid.UUID
    status: RsvpStatus | None = None


def _unique_members(participants: list[ParticipantSet] | None) -> list[ParticipantSet] | None:
    if participants is not None and len({p.member_id for p in participants}) != len(
        participants
    ):
        raise ValueError("each member may appear only once")
    return participants


ParticipantsIn = Annotated[list[ParticipantSet], AfterValidator(_unique_members)]


class TransitSegmentCreate(BaseModel):
    """One leg of a transit booking. Times follow the same rules as an item's
    ends (see TripItemCreate); the server settles zones per leg."""

    starts_at: datetime
    start_timezone: TimezoneName | None = None
    ends_at: datetime | None = None
    end_timezone: TimezoneName | None = None
    place_id: uuid.UUID | None = None
    end_place_id: uuid.UUID | None = None
    carrier: str | None = Field(default=None, max_length=120)
    flight_number: str | None = Field(default=None, max_length=40)
    transit_mode: TransitMode | None = None
    confirmation_number: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.ends_at is None and self.end_timezone is not None:
            raise ValueError("end_timezone needs an ends_at")
        if self.transit_mode is TransitMode.MIXED:
            raise ValueError("'mixed' is an item-level summary, not a leg mode")
        return self


class LodgingDetails(BaseModel):
    """A stay's details beyond its check-in/check-out (the item's times),
    property (the item's place), people (its participants) and rooms (its
    optional `rooms`). Lodging items only; every field optional. On a PATCH the
    object replaces the stored details whole, and null clears them."""

    model_config = ConfigDict(extra="forbid")

    property_type: LodgingType | None = None
    phone: str | None = Field(default=None, min_length=1, max_length=40)
    # Wall time at the property (the stay's check-in zone). An aware value is
    # converted into that zone, so it needs the stay to have one.
    free_cancellation_until: datetime | None = None


def _unique_occupants(occupants: list[uuid.UUID]) -> list[uuid.UUID]:
    if len(set(occupants)) != len(occupants):
        raise ValueError("each member may appear only once")
    return occupants


class LodgingRoomSet(BaseModel):
    """One room of a stay, as sent. Send `id` to keep an existing room (its
    assignments are rewritten from `occupants` either way); leave it out for a
    new one. Every field is optional."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID | None = None
    label: str | None = Field(default=None, min_length=1, max_length=60)
    room_number: str | None = Field(default=None, min_length=1, max_length=40)
    room_type: str | None = Field(default=None, min_length=1, max_length=200)
    guests: int | None = Field(default=None, ge=1, le=999)
    confirmation_number: str | None = Field(default=None, min_length=1, max_length=120)
    # Trip-member ids of who's in it. Anyone listed who isn't a participant
    # yet becomes one. A member can be in only one room of a stay.
    occupants: Annotated[list[uuid.UUID], AfterValidator(_unique_occupants)] = Field(
        default_factory=list
    )


def _rooms_consistent(rooms: list[LodgingRoomSet] | None) -> list[LodgingRoomSet] | None:
    if rooms is None:
        return rooms
    ids = [room.id for room in rooms if room.id is not None]
    if len(set(ids)) != len(ids):
        raise ValueError("each room may appear only once")
    members = [member for room in rooms for member in room.occupants]
    if len(set(members)) != len(members):
        raise ValueError("a member can be in only one room")
    return rooms


RoomsIn = Annotated[list[LodgingRoomSet], Field(max_length=50), AfterValidator(_rooms_consistent)]


class TripItemCreate(BaseModel):
    kind: TripItemKind
    # How much the participants are expected to be there; a label only.
    requirement: TripItemRequirement | None = None
    # What people who aren't participants see. Participants always see it all.
    # Left out, an activity is open and a stay or a transit closed; only an
    # activity can be open.
    visibility: TripItemVisibility | None = None
    # Needed unless the item has a place (for a segmented transit, its first
    # leg's), whose name then stands in for it.
    title: str | None = Field(default=None, min_length=1, max_length=200)
    notes: str | None = None
    confirmation_number: str | None = Field(default=None, max_length=120)
    # The agent's/booking site's reference when booked through one; shared by
    # every item that booking covers.
    booking_number: str | None = Field(default=None, max_length=120)
    # Transit only, and only for a plain hop — a segmented transit's mode is
    # derived from its legs (see the validator). `mixed` is derived, never sent.
    transit_mode: TransitMode | None = None
    tags: list[Tag] = Field(default_factory=list)
    # Local wall time at each end, with the zone it's read in when known: from
    # the request, else the place at that end (the arrival falls back to the
    # departure's zone). With neither the time floats: kept as written, no
    # instant. A naive value is taken as is; an aware one is converted into the
    # zone, so it needs one. Ordering is checked in the route once zones are
    # settled. A multi-leg transit sets these on its `segments` instead, and the
    # item's own span is taken from the first and last leg.
    starts_at: datetime | None = None
    start_timezone: TimezoneName | None = None
    ends_at: datetime | None = None
    end_timezone: TimezoneName | None = None
    image_url: Url | None = None
    place_id: uuid.UUID | None = None
    end_place_id: uuid.UUID | None = None
    # Transit only. Omit for a plain hop (the item's own ends are the one leg);
    # supply two or more to spell out layovers.
    segments: list[TransitSegmentCreate] | None = None
    # Lodging only: the stay's room, guests, cancellation deadline, etc.
    lodging: LodgingDetails | None = None
    # Lodging only, optional: the rooms one by one and who's in each.
    rooms: RoomsIn | None = None
    # Who the item is for, by trip member. Nobody is implied: an item for the
    # whole trip lists every member. Omit to make it just for the creator.
    participants: ParticipantsIn | None = None
    # Tell the trip's other members about it, as far as they can see the item
    # (see app.services.item_notifications): in their inbox, and as a push if
    # they allow it.
    notify_members: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.transit_mode is TransitMode.MIXED:
            raise ValueError("'mixed' is derived from the legs, not set directly")
        if self.transit_mode is not None and self.kind is not TripItemKind.TRANSIT:
            raise ValueError("only transit items have a transit_mode")
        if self.lodging is not None and self.kind is not TripItemKind.LODGING:
            raise ValueError("only lodging items have lodging details")
        if self.rooms and self.kind is not TripItemKind.LODGING:
            raise ValueError("only lodging items have rooms")
        if self.rooms and any(room.id is not None for room in self.rooms):
            raise ValueError("a new item's rooms are new: leave out their ids")
        if self.segments is not None:
            if self.kind is not TripItemKind.TRANSIT:
                raise ValueError("only transit items have segments")
            if not self.segments:
                raise ValueError("a transit item needs at least one segment")
            if any(
                value is not None
                for value in (
                    self.starts_at,
                    self.ends_at,
                    self.start_timezone,
                    self.end_timezone,
                    self.place_id,
                    self.end_place_id,
                    self.transit_mode,
                )
            ):
                raise ValueError(
                    "set a segmented transit's times, places, and mode on its segments, not the item"
                )
        else:
            if self.starts_at is None:
                raise ValueError("starts_at is required")
            if self.ends_at is None and self.end_timezone is not None:
                raise ValueError("end_timezone needs an ends_at")
        return self


class TripItemUpdate(BaseModel):
    """Every field from TripItemCreate, all optional. Unknown keys are a 422
    rather than a silent no-op."""

    model_config = ConfigDict(extra="forbid")

    kind: TripItemKind | None = None
    requirement: TripItemRequirement | None = None
    visibility: TripItemVisibility | None = None
    # null drops the title, as long as the item keeps a place.
    title: str | None = Field(default=None, min_length=1, max_length=200)
    notes: str | None = None
    confirmation_number: str | None = Field(default=None, max_length=120)
    booking_number: str | None = Field(default=None, max_length=120)
    transit_mode: TransitMode | None = None
    tags: list[Tag] | None = None
    starts_at: datetime | None = None
    start_timezone: TimezoneName | None = None
    ends_at: datetime | None = None
    end_timezone: TimezoneName | None = None
    image_url: Url | None = None
    place_id: uuid.UUID | None = None
    end_place_id: uuid.UUID | None = None
    # Replaces the whole leg list when present; only valid on a transit item.
    segments: list[TransitSegmentCreate] | None = None
    # Replaces the stay's details when present (null clears them); only valid
    # on a lodging item. Changing the kind away from lodging drops them.
    lodging: LodgingDetails | None = None
    # Replaces the stay's rooms and who's in each when present ([] or null
    # clears them; rooms sent with an `id` are kept and updated). Leave it out
    # and the rooms are untouched. Changing the kind away from lodging drops
    # them.
    rooms: RoomsIn | None = None
    # Replaces who the item is for when present: members left out are dropped,
    # listed ones keep their answer unless a new status is sent.
    participants: ParticipantsIn | None = None
    # Replaces who owns the item when present: trip members with an account,
    # at least one. Only an owner may change it (to share the item with a
    # co-owner, hand it over, or step down leaving another).
    owner_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)
    # Tell the trip's other members what changed, as with TripItemCreate.
    # Nothing is sent if the edit changes nothing.
    notify_members: bool = False


class ParticipantRead(ReadModel):
    member: TripMemberRead
    status: RsvpStatus | None
    # Which of the stay's `rooms` they're in; null when not said (and always
    # for other kinds).
    room_id: uuid.UUID | None = None
    updated_at: datetime


class RsvpUpdate(BaseModel):
    status: RsvpStatus


class TimeSpanRead(ReadModel):
    """The read side of a models.LocalTimeSpan: wall time at each end (no offset
    in the JSON) with the zone it's read in when known — no zone means a floating
    time, shown as written — plus the same moments as instants for the zoned
    ends, null for floating ones."""

    starts_at: datetime
    start_timezone: str | None
    ends_at: datetime | None
    end_timezone: str | None
    starts_at_utc: datetime | None
    ends_at_utc: datetime | None

    @field_serializer("starts_at_utc", "ends_at_utc")
    def _in_utc(self, value: datetime | None) -> datetime | None:
        # The driver hands back instants in the session's zone; always say Z.
        return value.astimezone(UTC) if value is not None else None


class TransitSegmentRead(TimeSpanRead):
    id: uuid.UUID
    position: int
    place: PlaceRead | None
    end_place: PlaceRead | None
    carrier: str | None
    flight_number: str | None
    transit_mode: TransitMode | None
    confirmation_number: str | None


class LodgingRead(ReadModel):
    property_type: LodgingType | None
    phone: str | None
    free_cancellation_until: datetime | None


class LodgingRoomRead(ReadModel):
    id: uuid.UUID
    position: int
    label: str | None
    room_number: str | None
    room_type: str | None
    guests: int | None
    confirmation_number: str | None
    # Trip-member ids of who's in it (match against `participants[].member.id`).
    occupants: list[uuid.UUID] = Field(validation_alias="occupant_ids")


class TripItemRead(TimeSpanRead):
    id: uuid.UUID
    trip_id: uuid.UUID
    kind: TripItemKind
    visibility: TripItemVisibility
    # True when the item is closed and the caller is neither on it nor an
    # owner: they get its outline and every other detail below is blanked. The
    # outline is the kind, title, times and `participants`; a stay's also
    # keeps `place`, a transit's `area` and `end_area`
    # (see app.services.item_visibility).
    redacted: bool = False
    # What the caller may do to it. Always false on a redacted item.
    can_edit: bool = False
    can_delete: bool = False
    can_change_visibility: bool = False
    requirement: TripItemRequirement | None
    # As written; null when the item goes by its place.
    title: str | None
    # What to show as its name: the title, else the place's name, else the kind
    # ("Activity"). On a redacted item, whose place is hidden, it skips the place.
    # Always in English, for every app version: for the place's name in another
    # language, use `title` and `place.names`.
    display_title: str
    notes: str | None
    # The provider's own reference (the hotel's, the airline's PNR).
    confirmation_number: str | None
    # The agent's/booking site's reference, when booked through one.
    booking_number: str | None
    transit_mode: TransitMode | None
    tags: list[str]
    image_url: str | None
    place: PlaceRead | None
    end_place: PlaceRead | None
    # A transit booking's legs in order (the item's own ends are the first leg's
    # departure and the last leg's arrival); empty for every other kind.
    segments: list[TransitSegmentRead] = Field(
        default_factory=list, validation_alias="transit_segments", serialization_alias="segments"
    )
    # A stay's details; null for every other kind, and for a stay with none.
    lodging: LodgingRead | None = None
    # A stay's rooms in order, when anyone has spelled them out; usually empty.
    rooms: list[LodgingRoomRead] = Field(default_factory=list)
    created_by: UserRead | None
    # Where it came from: entered by hand, or imported from an email or a
    # screenshot. Fixed at creation.
    source: TripItemSource
    # Whether the original it was imported from can be fetched, by its
    # participants, from GET .../items/{id}/source.
    has_source: bool
    # The last time someone changed the booking itself (not who's on it, its
    # visibility or notes), and who. On an imported item, set means it no
    # longer matches exactly what the booking said. Null if never.
    edited_at: datetime | None
    edited_by: UserRead | None
    # Who the item is for. Callers find their own entry by member.user.id. On
    # a redacted item, who without their answers or rooms.
    participants: list[ParticipantRead]
    # The trip members it belongs to: who may delete it and change its
    # visibility. An owner needn't be a participant.
    owners: list[TripMemberRead] = Field(
        default_factory=list, validation_alias="owner_members", serialization_alias="owners"
    )
    # Transit only: the areas it leaves from and arrives in (its places'
    # areas). All a redacted transit says of where.
    area: AreaRead | None = None
    end_area: AreaRead | None = None
    created_at: datetime
    updated_at: datetime


# --- itinerary (the day-by-day view) ---


class LodgingStay(BaseModel):
    """A lodging item as it applies to one day, for the bar at the top of the day."""

    item: TripItemRead
    phase: Literal["check_in", "staying", "check_out"]


class ItineraryEntry(BaseModel):
    """A trip item at one spot in a day's timeline. An item with distinct ends is
    split into one entry per end: `phase` says which this stands for —
    `departure`/`arrival` for transit, `check_in`/`check_out` for lodging — and
    the client leans on that end's time and place. From API version
    2026-12-07 (see app.api_versions), a multi-leg transit gets a `departure`
    per leg, each naming its leg by
    `segment_id`; before that, one `departure` and no `segment_id`. It also
    gets a server-made `layover` entry per stop between its legs, carrying the
    airport it waits at and how long, the same way lodging gets a `check_out`
    card. `phase` is null for everything else."""

    item: TripItemRead
    phase: Literal["departure", "arrival", "check_in", "check_out", "layover"] | None = None
    # On a transit entry, the leg (one of `item.segments`) it is about: for a
    # `departure` the leg that leaves (every leg gets one), for a `layover` the
    # leg that lands at the stop, for an `arrival` the last leg. Null for
    # anything else, and always before API version 2026-12-07.
    segment_id: uuid.UUID | None = None
    # Set only on a `layover` entry: where you wait and for how many minutes.
    layover_place: PlaceRead | None = None
    layover_minutes: int | None = None
    # The layover's IANA zone — the arriving leg's end zone when it agrees with the
    # departing leg's start zone (you land and take off at the same airport). Comes
    # straight from the segment zones, so it's available even when the layover has
    # no resolved place (the mail/image-import case). Null if the two disagree or
    # either is unset.
    layover_timezone: str | None = None


class ItineraryDay(BaseModel):
    date: date
    # Counted from the first day of the caller's journey: the earliest start
    # among the trips merged into the itinerary.
    day_number: int
    # The trip this date belongs to. Where two of the caller's trips share
    # it, the parent (the one the other was extended from). Null for a date
    # none of them covers, e.g. one widened to show an item outside the trip.
    trip_id: uuid.UUID | None
    # Every one of the caller's trips covering the date; more than one is an
    # overlap. Each item names its own trip by `item.trip_id`.
    trip_ids: list[uuid.UUID]
    # A date between the caller's trips with nothing on it: none of them
    # covers it and it has no items or lodging. Kept as a day so numbering
    # and dates stay continuous; clients show it as a break, not a page.
    # A date outside the trips that does have something on it (say, a
    # flight the day before) is not a gap.
    is_gap: bool
    lodging: list[LodgingStay]
    items: list[ItineraryEntry]


class Itinerary(BaseModel):
    """The caller's merged day-by-day view of a trip and every other trip in
    its group they're on: the same days whichever of those trips is asked for."""

    # The trip asked for.
    trip: TripRead
    # Every trip merged into this view, by start date (just `trip` when it
    # stands alone).
    trips: list[TripRead]
    days: list[ItineraryDay]
    # Deduped ids of places in this trip whose cached Google data is missing or
    # due a refresh. The client renders the itinerary immediately, then (only if
    # this is non-empty) calls POST /places/refresh with these ids to fill in
    # fresh data and cover photos. Empty when everything is current.
    stale_place_ids: list[uuid.UUID]


# --- mail processing (received email -> trip items) ---


class ReceivedMailRead(ReadModel):
    """A stored received-email receipt. `raw` holds the original message
    (`text`, `html`, and the forwarding chain's `senders`) once fetched by id
    (null for list-only rows); `user_id`/`extracted`/`extracted_at`
    are filled by the extract stage (null until then)."""

    id: uuid.UUID
    resend_email_id: str
    status: EmailReceiptStatus
    from_address: str | None
    subject: str | None
    message_id: str | None
    received_at: datetime | None
    created_at: datetime
    user_id: uuid.UUID | None = None
    trip_id: uuid.UUID | None = None
    extracted_at: datetime | None = None
    raw: dict[str, Any] | None = None
    extracted: dict[str, Any] | None = None
    failures: list[dict[str, Any]] = Field(default_factory=list)


class ImageReceiptRead(ReadModel):
    """A stored uploaded image's metadata (the bytes themselves aren't returned).
    `extracted`/`extracted_at`/`trip_id` are filled by the later extract/import
    stages (null until then)."""

    id: uuid.UUID
    user_id: uuid.UUID | None = None
    trip_id: uuid.UUID | None = None
    status: EmailReceiptStatus
    content_type: str
    filename: str | None
    byte_size: int
    sha256: str
    created_at: datetime
    extracted_at: datetime | None = None
    extracted: dict[str, Any] | None = None
    failures: list[dict[str, Any]] = Field(default_factory=list)


class AdminImageReceiptRead(ImageReceiptRead):
    """An image receipt as the admin list shows it: the receipt plus the
    uploader's email (null for admin dev uploads, which have no uploader)."""

    user_email: str | None = None


class AdminImagePage(BaseModel):
    """A page of received images for the admin dashboard, newest first, plus
    the total across all pages for the pager."""

    items: list[AdminImageReceiptRead]
    total: int
    limit: int
    offset: int


class ImportResult(ReadModel):
    """The outcome of importing one receipt: `placed` (into `trip_id`,
    `item_count` items created), `no_match` (left `extracted`: none of the
    owner's trips fits its dates), or `skipped` (the receipt wasn't in an
    importable state)."""

    receipt: ReceivedMailRead
    outcome: Literal["placed", "no_match", "skipped"]
    trip_id: uuid.UUID | None = None
    item_count: int = 0


class ImageImportResult(ReadModel):
    """The outcome of importing one uploaded image — same shape as `ImportResult`,
    but `receipt` is the image's metadata rather than an email's."""

    receipt: ImageReceiptRead
    outcome: Literal["placed", "no_match", "skipped"]
    trip_id: uuid.UUID | None = None
    item_count: int = 0


# --- pricing & credits ---


class BracketRead(BaseModel):
    # Trip days in `trip_brackets`, extra member-days in `member_brackets`.
    first_day: int
    # Null: open-ended ("day 31 and beyond").
    last_day: int | None
    cents_per_day: int


class PricingScheduleRead(BaseModel):
    """The rate tables, for showing how pricing works. A trip day is charged
    at the rate of the bracket it falls in; that covers up to
    `included_members` people. People beyond are charged by the member-day
    (one extra person for one day): all the trip's extra member-days
    together, each at the rate of the `member_brackets` bracket it falls in."""

    key: str
    included_members: int
    trip_brackets: list[BracketRead]
    member_brackets: list[BracketRead]


class BracketLineRead(BaseModel):
    """One row of a price breakdown: the days that fell in one bracket. In
    `member_lines` the days are extra member-days, and `cents` is already
    the total for everyone (not per person)."""

    first_day: int
    last_day: int
    days: int
    cents_per_day: int
    cents: int


class TripQuote(BaseModel):
    """What a create or edit would cost. `price_cents` is what the caller
    would be charged (0 if nothing is due); send it back as
    `expected_price_cents` with the write. `refund_cents` is what would go
    back to the trip's owner instead, if the edit lowers the price inside
    the refund window. Once the trip has locked, `refund_window_open` is
    false and nothing comes back: an edit that lowers `owed_cents` below
    `paid_cents` leaves the difference on the trip, to cover what's added
    later. That's the client's cue to warn before the edit is made."""

    schedule: str
    days: int
    members: int
    extra_members: int
    owed_cents: int
    paid_cents: int
    price_cents: int
    refund_cents: int
    refund_window_open: bool
    trip_lines: list[BracketLineRead]
    member_lines: list[BracketLineRead]
    balance_cents: int
    shortfall_cents: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def member_days(self) -> int:
        """extra_members × days: what `member_lines` breaks down."""
        return self.extra_members * self.days


class CreditPartyRead(ReadModel):
    """Someone else's side of a ledger row (or the reader's own: compare ids)."""

    id: uuid.UUID
    display_name: str


class CreditEntryRead(ReadModel):
    id: uuid.UUID
    kind: CreditEntryKind
    # Positive when credits came in, negative when spent.
    amount_cents: int
    # The balance right after this row.
    balance_after_cents: int
    # Null for grants and purchases. Kept after the trip is deleted.
    trip_id: uuid.UUID | None
    # The trip as it is now, for linking to it: null once it's deleted or
    # the reader is no longer on it (`title` still says what it was).
    trip: TripRef | None
    # On a refund: the charge it gives back, and who paid that charge. Refunds
    # all go to the trip's owner, so it may have been someone else's payment.
    refund_of_id: uuid.UUID | None
    refund_of_payer: CreditPartyRead | None
    # On a charge: how much of it has been refunded so far, and to whom
    # (the trip's owner, who isn't necessarily the payer).
    refunded_cents: int
    refunded_to: list[CreditPartyRead]
    description: str | None
    created_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def title(self) -> str:
        """A line for the ledger: "Unlocked Lisbon", "Refund: Lisbon"."""
        match self.kind:
            case CreditEntryKind.GRANT:
                return self.description or "Credits added"
            case CreditEntryKind.PURCHASE:
                return "Credits purchased"
            case CreditEntryKind.TRIP_CHARGE:
                return f"Unlocked {self.description}" if self.description else "Unlocked a trip"
            case CreditEntryKind.TRIP_REFUND:
                return f"Refund: {self.description}" if self.description else "Refund"


class CreditsRead(BaseModel):
    """The balance, and a page of the ledger, newest first. Pass
    `next_cursor` as `before` for the next page; null when there's no more."""

    balance_cents: int
    entries: list[CreditEntryRead]
    next_cursor: uuid.UUID | None


class AppStorePurchaseCreate(BaseModel):
    """A completed App Store purchase of credits, as StoreKit signed it
    (`VerificationResult.jwsRepresentation`)."""

    signed_transaction: str = Field(min_length=1, max_length=16_384)


class PlayPurchaseCreate(BaseModel):
    """A completed Google Play purchase of credits: the product bought and
    the purchase's token (`Purchase.getPurchaseToken()`)."""

    platform: Literal["android"]
    product_id: str = Field(min_length=1, max_length=200)
    purchase_token: str = Field(min_length=1, max_length=2_048)


# The iOS app sends no platform, so it can't be a discriminator: each body
# matches the one shape whose required fields it has.
CreditPurchaseCreate = AppStorePurchaseCreate | PlayPurchaseCreate


class CreditGrant(BaseModel):
    """Credits for one person, by id or email (exactly one)."""

    user_id: uuid.UUID | None = None
    email: Email | None = None
    amount_cents: int = Field(gt=0, le=10_000_000)
    # Shown to them in their ledger.
    description: str | None = Field(default=None, max_length=200)
    # A receipt or reference, if any; the same one can't be granted twice.
    external_id: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _one_recipient(self) -> Self:
        if (self.user_id is None) == (self.email is None):
            raise ValueError("give exactly one of user_id or email")
        return self


class CreditGrantResult(BaseModel):
    entry: CreditEntryRead
    balance_cents: int


# --- notifications ---


class NotificationRead(ReadModel):
    """One inbox entry. `type` says what happened (e.g. "trip_item.updated") and
    `data` carries what the client needs to render and deep-link it; the trip
    and item ids go null if those are deleted, leaving the text as written.
    `announcement_id` is set on broadcasts. Ordered by `visible_at`, which is
    when it arrived in the inbox."""

    id: uuid.UUID
    category: NotificationCategory
    type: str
    title: str
    body: str | None
    data: dict[str, Any]
    actor: UserRead | None
    trip_id: uuid.UUID | None
    trip_item_id: uuid.UUID | None
    announcement_id: uuid.UUID | None
    visible_at: datetime
    expires_at: datetime | None
    read_at: datetime | None
    created_at: datetime

    @computed_field
    @property
    def read(self) -> bool:
        return self.read_at is not None


class AdminNotificationRead(NotificationRead):
    """A notification as the admin log shows it: whose inbox it's in, plus
    `archived_at` (dismissed). Every row is listed, including ones not yet
    due (`visible_at` in the future), expired and dismissed ones."""

    recipient: UserRead
    archived_at: datetime | None


class AdminNotificationPage(BaseModel):
    """A page of the admin notification log, newest first, plus the total
    across all pages for the pager."""

    items: list[AdminNotificationRead]
    total: int
    limit: int
    offset: int


class NotificationPage(BaseModel):
    """A page of the inbox, newest first. Pass `next_cursor` as `before` for
    the next one; null when there's no more."""

    items: list[NotificationRead]
    next_cursor: uuid.UUID | None


class UnreadCount(BaseModel):
    count: int


class NotificationSend(BaseModel):
    """A notification sent by hand to particular accounts, by id or email (or
    both). It isn't from anyone: no actor, so sending one to yourself works.
    `visible_at` schedules it; `dedupe_key` rewrites an earlier send under the
    same key instead of adding another."""

    user_ids: list[uuid.UUID] = Field(default_factory=list)
    emails: list[Email] = Field(default_factory=list)
    category: NotificationCategory
    type: str = Field(default="message", min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    body: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    trip_id: uuid.UUID | None = None
    trip_item_id: uuid.UUID | None = None
    visible_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    dedupe_key: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _has_recipients(self) -> Self:
        if not self.user_ids and not self.emails:
            raise ValueError("name at least one recipient in user_ids or emails")
        return self


class NotificationSendResult(BaseModel):
    """`recipients` accounts were named; `sent` of them got it (the rest have
    the category switched off)."""

    recipients: int
    sent: int


class NotificationPreferenceSet(BaseModel):
    category: NotificationCategory
    channel: NotificationChannel
    enabled: bool


class NotificationPreferenceRead(NotificationPreferenceSet):
    # Fixed on: sending it disabled is refused.
    locked: bool


class PushDeviceCreate(BaseModel):
    platform: PushPlatform
    token: str = Field(min_length=1, max_length=4096)
    app_version: str | None = Field(default=None, max_length=40)
    locale: str | None = Field(default=None, max_length=35)
    timezone: TimezoneName | None = None


class PushDeviceRead(ReadModel):
    id: uuid.UUID
    platform: PushPlatform
    app_version: str | None
    locale: str | None
    timezone: str | None
    last_seen_at: datetime
    created_at: datetime


BroadcastCategory = Literal[NotificationCategory.ANNOUNCEMENT, NotificationCategory.PROMOTION]


class AnnouncementCreate(BaseModel):
    """A broadcast to every user. It shows from `starts_at` (now when omitted)
    until `ends_at` (open-ended when omitted), including for people who sign
    up meanwhile. `type` defaults to the category."""

    category: BroadcastCategory
    type: str | None = Field(default=None, min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    body: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _window(self) -> Self:
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class AnnouncementUpdate(BaseModel):
    """Edits reach copies already in inboxes. Set `ends_at` to now to take one
    down while keeping it on record."""

    category: BroadcastCategory | None = None
    type: str | None = Field(default=None, min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = None
    data: dict[str, Any] | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None


class AnnouncementRead(ReadModel):
    id: uuid.UUID
    category: NotificationCategory
    type: str
    title: str
    body: str | None
    data: dict[str, Any]
    starts_at: datetime
    ends_at: datetime | None
    created_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class MemberRemovalRequest(BaseModel):
    # The members who'd come off the trip: one for a removal or for leaving,
    # several for a roster edit that drops them together.
    member_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class MemberRemovalPreview(BaseModel):
    """What removing members would do to the trip's items."""

    # Items that would be deleted, because nobody would be left on them, as
    # the caller sees them today.
    deleted_items: list[TripItemRead]
    # Private items that would be deleted too, which the caller can't see.
    private_deleted_count: int
    # Items that would stay and pass to a new owner.
    reassigned_count: int


# --- app releases ---


class AppReleaseNotes(BaseModel):
    version: str
    released: date
    # What changed in it, one line each, written for people.
    changes: list[str]


class AppStatus(BaseModel):
    """Where the calling app stands against the store (app/app_releases.py)."""

    # current: nothing newer. update_available: there is a newer release, and
    # this one still works. update_required: this version is no longer served;
    # every other call answers 426 with this same body under `upgrade`.
    status: Literal["current", "update_available", "update_required"]
    platform: Literal["ios", "android"]
    # The version the app said it is.
    version: str
    latest_version: str | None
    # The oldest version still served, when older ones have been retired.
    minimum_version: str | None
    # Why this version is turned away: its block, or else the cutoff. Only
    # with update_required.
    reason: str | None
    # The app's store page. None on iOS until the App Store id is configured;
    # the app knows its own page anyway.
    store_url: str | None
    # Every release after the app's own, newest first.
    releases: list[AppReleaseNotes]


def _app_version(value: str) -> str:
    from app.app_releases import canonical_version

    try:
        return canonical_version(value)
    except ValueError:
        raise ValueError("must be numbers separated by dots, like 1.4") from None


# Stored the one way ("1.4.0" is "1.4"), so each version is listed once.
AppVersion = Annotated[str, Field(min_length=1, max_length=20), AfterValidator(_app_version)]
ChangeLine = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class AppReleaseCreate(BaseModel):
    """A store version people can now get. Add it once the store serves it,
    not when it's submitted."""

    platform: AppPlatform
    version: AppVersion
    # The day the store started serving it.
    released: date
    # What changed, one line each, as people should read it.
    changes: list[ChangeLine] = Field(min_length=1, max_length=30)


class AppReleaseUpdate(BaseModel):
    """Fixing a release's date or its notes. Its platform and version stay:
    delete it and add the right one instead."""

    released: date | None = None
    changes: list[ChangeLine] | None = Field(default=None, min_length=1, max_length=30)


class AppReleaseRead(ReadModel):
    id: uuid.UUID
    platform: AppPlatform
    version: str
    released: date
    changes: list[str]
    # Set: this exact version is turned away, and this is why.
    blocked_reason: str | None
    created_at: datetime
    updated_at: datetime


class AppReleaseBlock(BaseModel):
    # Why this version is turned away, as people should read it.
    reason: str = Field(min_length=1, max_length=500)


class AppReleaseImpact(BaseModel):
    """Who blocking a release turns away: people who opened the app in the
    last 30 days, each by the newest version among their devices. Judged from
    push registrations, so only people who allow notifications are known:
    a lower bound."""

    platform: AppPlatform
    version: str
    people_turned_away: int
    people_total: int


class AppCutoffSet(BaseModel):
    # The oldest version still served: a listed release of the platform.
    minimum_version: AppVersion
    # Why older versions aren't served, as people should read it.
    reason: str = Field(min_length=1, max_length=500)


class AppCutoffRead(ReadModel):
    platform: AppPlatform
    minimum_version: str
    reason: str
    created_at: datetime
    updated_at: datetime


class AppCutoffImpact(BaseModel):
    """Who a cutoff turns away: people who opened the app in the last 30
    days, each by the newest version among their devices. Judged from push
    registrations, so only people who allow notifications are known: a lower
    bound. Devices that never said their version count as 1.0."""

    platform: AppPlatform
    minimum_version: str
    people_turned_away: int
    people_total: int


class AppPlatformReleases(BaseModel):
    platform: AppPlatform
    # Newest first.
    releases: list[AppReleaseRead]
    # None: every version is served.
    cutoff: AppCutoffRead | None
    # Who the cutoff turns away now. None without one.
    impact: AppCutoffImpact | None
    store_url: str | None


# --- terms and conditions ---


class TermsVersionSummary(ReadModel):
    """A version without its text, for the history. `effective_at` is what
    identifies it: it is in force from then until the next version's."""

    id: uuid.UUID
    effective_at: datetime
    title: str


class TermsVersionRead(TermsVersionSummary):
    # Markdown.
    body: str


class TermsVersionCreate(BaseModel):
    """A new version. `effective_at` (now when omitted) can't be in the past:
    that would change what people who signed up since agreed to."""

    effective_at: AwareDatetime | None = None
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1)


class TermsVersionUpdate(BaseModel):
    """Only a version that hasn't taken effect yet can be edited."""

    effective_at: AwareDatetime | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, min_length=1)


class TermsVersionAdminRead(TermsVersionRead):
    created_at: datetime
    updated_at: datetime


# --- support email (a Resend inbox; app/api/support.py) ---

SupportFolder = Literal["inbox", "archive", "spam", "trash", "sent"]


class SupportLabel(BaseModel):
    id: str
    name: str
    color: str  # "#RRGGBB"


class SupportCustomer(BaseModel):
    """Who the conversation is with: the sender of a thread a customer
    started, the recipient of one staff started."""

    address: str | None
    name: str | None
    # The verified account with that address, when there is one.
    user_id: uuid.UUID | None


class SupportThreadSummary(BaseModel):
    """A thread as the inbox lists it."""

    id: str
    subject: str | None
    folder: SupportFolder
    # False while any message in it is unread.
    read: bool
    email_count: int
    has_attachment: bool
    # When it last had a message, either way.
    last_activity_at: datetime
    customer: SupportCustomer
    labels: list[SupportLabel]


class SupportThreadPage(BaseModel):
    """Most recently active first. While `has_more`, pass `next_after` as
    `after` for the next page."""

    items: list[SupportThreadSummary]
    has_more: bool
    next_after: str | None


class SupportAttachment(BaseModel):
    id: str
    filename: str | None
    size: int | None  # bytes


class SupportMessageRead(BaseModel):
    """One email in a thread. `html` is safe to show: cleaned of scripts,
    styles, forms, frames and images on the way through. A message with no
    `html` has only `text`."""

    id: str
    direction: Literal["inbound", "outbound"]
    from_: str = Field(serialization_alias="from")
    to: list[str]
    cc: list[str]
    reply_to: list[str]
    subject: str | None
    text: str | None
    html: str | None
    attachments: list[SupportAttachment]
    read: bool
    # When it arrived, or was sent.
    received_at: datetime


class SupportThreadRead(BaseModel):
    id: str
    subject: str | None
    folder: SupportFolder
    read: bool
    customer: SupportCustomer
    labels: list[SupportLabel]
    # Oldest first.
    messages: list[SupportMessageRead]


class SupportCounts(BaseModel):
    """For the console's badge."""

    # Threads in the inbox folder with an unread message.
    unread: int
    drafts: int


_SupportCc = Annotated[list[EmailStr], Field(default_factory=list, max_length=10)]
# The console makes one per message it sends, and sends it again with a retry,
# so a send that timed out but went through isn't sent twice.
_IdempotencyKey = Annotated[str | None, Field(default=None, min_length=1, max_length=256)]


class SupportReplyCreate(BaseModel):
    """A reply, in Markdown: lists, bold, italics, links, headings, quotes."""

    body: str = Field(min_length=1, max_length=100_000)
    cc: _SupportCc
    # Move the thread to the archive once it's sent (done with it).
    archive: bool = False
    idempotency_key: _IdempotencyKey


class SupportThreadCreate(BaseModel):
    """Writing to a customer first. The body is Markdown, as a reply's."""

    to: EmailStr
    subject: str = Field(min_length=1, max_length=1000, pattern=r"^[^\r\n]+$")
    body: str = Field(min_length=1, max_length=100_000)
    cc: _SupportCc
    idempotency_key: _IdempotencyKey


class SupportSent(BaseModel):
    # Resend's id for the email sent.
    email_id: str


class SupportThreadUpdate(BaseModel):
    # true marks every message read; false marks the thread unread.
    read: bool | None = None
    # "archive" to close it, "inbox" to reopen it; "sent" can't be set.
    folder: Literal["inbox", "archive", "spam", "trash"] | None = None


class SupportPreviewRequest(BaseModel):
    body: str = Field(max_length=100_000)


class SupportPreview(BaseModel):
    # The HTML part the Markdown would be sent as.
    html: str
