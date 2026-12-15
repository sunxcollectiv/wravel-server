from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Area, Place
from app.services.place_languages import ENGLISH, native_language, normalise

PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
# The Place Photo (New) media endpoint. {photo_name} is a photo resource name
# from Place Details, e.g. "places/<place_id>/photos/<ref>". The endpoint 302s
# to a short-lived googleusercontent.com CDN URL, so this URL is safe to hand to
# a client <img src> but the redirect target must never be stored.
PLACE_PHOTO_MEDIA_URL = "https://places.googleapis.com/v1/{photo_name}/media"
DEFAULT_PHOTO_MAX_WIDTH_PX = 800

# Places API (New) bills by field, so ask only for what a Place stores.
# addressComponents lets us pull out the containing city (see apply_area_from_google).
# photos carries each photo's resource name + authorAttributions, which we must
# display alongside the image.
FIELD_MASK = (
    "id,displayName,formattedAddress,location,timeZone,primaryType,types,"
    "googleMapsUri,addressComponents,photos"
)

# The second Place Details call, in the place's own language (see
# place_languages): only the text that differs by language.
NATIVE_FIELD_MASK = "id,displayName,formattedAddress"

# Text Search (New). Results are Place objects, so the same fields can be asked
# for with a "places." prefix and a result can be cached exactly like a Place
# Details response.
TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
SEARCH_FIELD_MASK = ",".join(f"places.{field}" for field in FIELD_MASK.split(","))
# Finding where an area is needs only its id, center and viewport.
GEOCODE_FIELD_MASK = "places.id,places.location,places.viewport"

# Autocomplete (New). Predictions carry only ids and display text; the place
# itself is fetched with Place Details once the user picks one. Both calls share
# a sessionToken, so Google bills the keystrokes and the pick as one session.
AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
AUTOCOMPLETE_FIELD_MASK = (
    "suggestions.placePrediction.placeId,"
    "suggestions.placePrediction.structuredFormat,"
    "suggestions.placePrediction.text,"
    "suggestions.placePrediction.types,"
    "suggestions.placePrediction.distanceMeters"
)

# Google place types that we store as one category. Google tells a commercial
# airport apart as "airport" or "international_airport"; to us both are just an
# airport, and the seeded airports use that same category. This is an exact
# lookup over Google's published type list, not a substring rule, so anything
# else with "airport" in it would be left alone. "airstrip" and "heliport" are
# deliberately absent: those are mostly private strips and hospital or rooftop
# pads, not somewhere a traveller flies from.
CATEGORY_ALIASES = {"international_airport": "airport"}

# addressComponent types that name the city, best first. postalTown covers UK-style
# places with no locality; adminArea2 is a last resort (county/prefecture).
LOCALITY_TYPES = ("locality", "postal_town", "administrative_area_level_2")


class GooglePlacesError(Exception):
    pass


class GooglePlacesNotConfigured(GooglePlacesError):
    pass


class GooglePlaceNotFound(GooglePlacesError):
    pass


class GooglePlacesClient:
    def __init__(self, api_key: str | None, http: httpx.Client | None = None) -> None:
        self._api_key = api_key
        self._http = http or httpx.Client(timeout=10)

    def fetch_place(
        self,
        place_id: str,
        *,
        session_token: str | None = None,
        language: str = ENGLISH,
        field_mask: str = FIELD_MASK,
    ) -> dict[str, Any]:
        """Place Details, with its text in `language` (Google answers in the
        closest language it has, and `displayName.languageCode` says which).
        Pass the autocomplete `session_token` when this is the pick that ends
        a search, so the session is billed as one."""
        if not self._api_key:
            raise GooglePlacesNotConfigured("GOOGLE_MAPS_API_KEY is not set")
        params = {"languageCode": language}
        if session_token:
            params["sessionToken"] = session_token
        try:
            response = self._http.get(
                PLACE_DETAILS_URL.format(place_id=place_id),
                params=params,
                headers={"X-Goog-Api-Key": self._api_key, "X-Goog-FieldMask": field_mask},
            )
        except httpx.HTTPError as exc:
            raise GooglePlacesError(f"Google Places request failed: {exc}") from exc
        # Google answers 400 for a malformed id and 404 for an unknown one.
        if response.status_code in (400, 404):
            raise GooglePlaceNotFound(place_id)
        if response.status_code != 200:
            raise GooglePlacesError(f"Google Places returned {response.status_code}")
        return response.json()

    def search_text(
        self,
        query: str,
        *,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_m: float = 20_000,
        included_type: str | None = None,
        max_results: int = 5,
    ) -> list[dict[str, Any]]:
        """Free-text search, best match first. Each result has the same shape as
        `fetch_place` returns. With coordinates, results near them are preferred
        (a bias, not a filter); `included_type` likewise prefers that place type."""
        if not self._api_key:
            raise GooglePlacesNotConfigured("GOOGLE_MAPS_API_KEY is not set")
        body: dict[str, Any] = {
            "textQuery": query,
            "pageSize": max_results,
            "languageCode": "en",
        }
        if included_type:
            body["includedType"] = included_type
        if latitude is not None and longitude is not None:
            body["locationBias"] = {
                "circle": {
                    "center": {"latitude": latitude, "longitude": longitude},
                    "radius": radius_m,
                }
            }
        try:
            response = self._http.post(
                TEXT_SEARCH_URL,
                json=body,
                headers={"X-Goog-Api-Key": self._api_key, "X-Goog-FieldMask": SEARCH_FIELD_MASK},
            )
        except httpx.HTTPError as exc:
            raise GooglePlacesError(f"Google Places request failed: {exc}") from exc
        if response.status_code != 200:
            raise GooglePlacesError(f"Google Places returned {response.status_code}")
        return response.json().get("places") or []

    def geocode(self, query: str) -> dict[str, Any] | None:
        """The best match for a place name ("Kyoto, Japan"), with just its
        `id`, `location` and `viewport`; None when Google finds nothing."""
        if not self._api_key:
            raise GooglePlacesNotConfigured("GOOGLE_MAPS_API_KEY is not set")
        try:
            response = self._http.post(
                TEXT_SEARCH_URL,
                json={"textQuery": query, "pageSize": 1, "languageCode": "en"},
                headers={"X-Goog-Api-Key": self._api_key, "X-Goog-FieldMask": GEOCODE_FIELD_MASK},
            )
        except httpx.HTTPError as exc:
            raise GooglePlacesError(f"Google Places request failed: {exc}") from exc
        if response.status_code != 200:
            raise GooglePlacesError(f"Google Places returned {response.status_code}")
        found = response.json().get("places") or []
        return found[0] if found else None

    def autocomplete(
        self,
        text: str,
        *,
        location_bias: dict[str, Any] | None = None,
        origin: dict[str, float] | None = None,
        session_token: str | None = None,
        included_primary_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Place predictions for what the user has typed so far, best first:
        each is Google's `placePrediction` (placeId, text, structuredFormat,
        types, distanceMeters). `location_bias` is Google's circle or
        rectangle shape. It is a preference, never a filter: this client sends
        no locationRestriction or includedRegionCodes, so a place the user
        names outright is still found wherever it is. `origin` makes Google
        report each prediction's distanceMeters from it."""
        if not self._api_key:
            raise GooglePlacesNotConfigured("GOOGLE_MAPS_API_KEY is not set")
        body: dict[str, Any] = {"input": text, "languageCode": "en"}
        if location_bias:
            body["locationBias"] = location_bias
        if origin:
            body["origin"] = origin
        if session_token:
            body["sessionToken"] = session_token
        if included_primary_types:
            body["includedPrimaryTypes"] = included_primary_types
        try:
            response = self._http.post(
                AUTOCOMPLETE_URL,
                json=body,
                headers={
                    "X-Goog-Api-Key": self._api_key,
                    "X-Goog-FieldMask": AUTOCOMPLETE_FIELD_MASK,
                },
            )
        except httpx.HTTPError as exc:
            raise GooglePlacesError(f"Google Places request failed: {exc}") from exc
        if response.status_code != 200:
            raise GooglePlacesError(f"Google Places returned {response.status_code}")
        suggestions = response.json().get("suggestions") or []
        return [s["placePrediction"] for s in suggestions if s.get("placePrediction")]


def get_google_places_client() -> GooglePlacesClient:
    return GooglePlacesClient(get_settings().google_maps_api_key)


def _refresh_cutoff(now: datetime | None, after_days: int | None) -> datetime:
    after_days = after_days if after_days is not None else get_settings().google_cache_refresh_days
    return (now or datetime.now(UTC)) - timedelta(days=after_days)


def place_needs_refresh(
    place: Place, *, now: datetime | None = None, after_days: int | None = None
) -> bool:
    """True when a place has never been enriched or its cache is old enough to
    renew proactively (before the hard 30-day cap). The single definition of
    "stale" shared by the itinerary flag, the refresh endpoint, and the script."""
    if place.google_data is None or place.google_fetched_at is None:
        return True
    return place.google_fetched_at < _refresh_cutoff(now, after_days)


def area_geo_is_current(area: Area, *, now: datetime | None = None) -> bool:
    """Whether the area's coordinates may still be used: fetched within Google's
    30-day caching limit."""
    if area.geo_fetched_at is None:
        return False
    max_age = timedelta(days=get_settings().google_photo_max_age_days)
    return area.geo_fetched_at >= (now or datetime.now(UTC)) - max_age


def area_geocode_query(area: Area) -> str:
    """What to ask Google for an area: its name, with its parent's to tell
    apart same-named places ("Cambridge, United Kingdom")."""
    return f"{area.name}, {area.parent.name}" if area.parent is not None else area.name


def apply_area_geo(area: Area, found: dict[str, Any] | None, *, now: datetime) -> None:
    """Store a geocode answer on the area. A miss clears the coordinates but is
    still stamped, so the area isn't asked about again until it's due."""
    location = (found or {}).get("location") or {}
    area.latitude = location.get("latitude")
    area.longitude = location.get("longitude")
    area.viewport = (found or {}).get("viewport")
    area.google_place_id = (found or {}).get("id")
    area.geo_fetched_at = now


def simplify_category(primary_type: str | None) -> str | None:
    """The category we store for a Google primaryType (see CATEGORY_ALIASES)."""
    return CATEGORY_ALIASES.get(primary_type, primary_type) if primary_type else None


# The column holding each field's text by language.
_BY_LANGUAGE = {"name": "names", "address": "addresses"}


def _record_text(place: Place, field: str, language: str, text: str) -> bool:
    """Keep Google's `text` for `field` ("name" or "address") in `language`,
    in place.names / place.addresses. Returns whether the place's own value
    for that field is Google's to replace: empty, or one Google gave us before
    (so not something a person typed or a booking printed)."""
    by_language = _BY_LANGUAGE[field]
    known = dict(getattr(place, by_language) or {})
    current = getattr(place, field)
    from_google = current is None or current in known.values()
    known[language] = text
    setattr(place, by_language, known)
    return from_google


def _apply_text(place: Place, details: dict[str, Any], language: str, *, native: bool) -> None:
    """Record the name and address of a Place Details answer asked for in
    `language`. The place's own name and address take Google's when they are
    empty, when this is the `native` answer replacing an earlier Google one,
    or when Google has changed its text in the language they are already in."""
    display = details.get("displayName") or {}
    language = normalise(language)
    found = (
        ("name", display.get("text"), normalise(display.get("languageCode") or language)),
        ("address", details.get("formattedAddress"), language),
    )
    for field, value, spoken in found:
        if not value:
            continue
        from_google = _record_text(place, field, spoken, value)
        empty = getattr(place, field) is None
        same_language = getattr(place, f"{field}_language") == spoken
        if empty or (from_google and (native or same_language)):
            setattr(place, field, value)
            setattr(place, f"{field}_language", spoken)


def apply_google_place(place: Place, details: dict[str, Any]) -> None:
    """Refresh the Google cache on a place and fill in anything we don't have.
    `details` is the English answer; the place's native name comes from a
    second one (see apply_native_names).

    Google's values never overwrite columns that already hold our own data —
    except a seeded airport's placeholder address, which isn't really data.
    """
    # A seeded airport's "City, Country" placeholder is ours only nominally:
    # Google's real address replaces it (an address someone typed is kept).
    # Imported lazily: the seed list is large and the seeds import the models.
    from app.seeds.airports import has_seeded_address

    if details.get("formattedAddress") and has_seeded_address(place):
        place.address = details["formattedAddress"]
        place.address_language = ENGLISH

    _apply_text(place, details, ENGLISH, native=False)

    place.google_data = details
    place.google_fetched_at = datetime.now(UTC)

    coords = details.get("location") or {}
    fallbacks = {
        "latitude": coords.get("latitude"),
        "longitude": coords.get("longitude"),
        "timezone": (details.get("timeZone") or {}).get("id"),
        "category": simplify_category(details.get("primaryType")),
    }
    for field, value in fallbacks.items():
        if getattr(place, field, None) is None and value is not None:
            setattr(place, field, value)


def apply_native_names(place: Place, details: dict[str, Any], language: str) -> None:
    """Put the place under its native name and address, from a Place Details
    answer asked for in `language`, the language of the country it is in. A
    name or address that isn't Google's (typed by someone, printed on a
    booking) is left alone; Google's is still kept in names / addresses."""
    _apply_text(place, details, language, native=True)


def missing_native_language(place: Place) -> str | None:
    """The language (Google's code) this place's native name and address have
    still to be fetched in, going by its cached Google data; None when there
    is nothing to fetch: it isn't a Google place with data, it is in an
    English-named country, or we already have that language."""
    if place.google_place_id is None or not place.google_data:
        return None
    language = native_language(place.google_data)
    if language == ENGLISH:
        return None
    stored = normalise(language)
    if stored in (place.names or {}) or stored in (place.addresses or {}):
        return None
    return language


def fetch_native_details(
    client: GooglePlacesClient, google_place_id: str, details: dict[str, Any]
) -> tuple[dict[str, Any], str] | None:
    """Ask Google for a place again, in the language of the country the
    English `details` put it in. Returns that answer and the language asked
    for, to hand to apply_native_names; None when the country is an
    English-named one (no call is made) or Google can't answer. Best-effort:
    a place that gets None keeps what it has until its next refresh."""
    language = native_language(details)
    if language == ENGLISH:
        return None
    try:
        native = client.fetch_place(
            google_place_id, language=language, field_mask=NATIVE_FIELD_MASK
        )
    except GooglePlacesError:
        return None
    return native, language


def fetch_native_names(
    client: GooglePlacesClient, place: Place, details: dict[str, Any]
) -> None:
    """After apply_google_place with the English `details`: ask Google again in
    the place's own language and apply that (see fetch_native_details)."""
    if place.google_place_id is None:
        return
    found = fetch_native_details(client, place.google_place_id, details)
    if found is not None:
        apply_native_names(place, *found)


def _component(details: dict[str, Any], *types: str) -> str | None:
    """First address component whose types include any of `types`, by `types` order."""
    components = details.get("addressComponents") or []
    for wanted in types:
        for component in components:
            if wanted in (component.get("types") or []):
                return component.get("longText")
    return None


def apply_area_from_google(session: Session, place: Place, details: dict[str, Any]) -> None:
    """Point `place` at the area it sits in, get-or-creating that area. A no-op
    when the place already has an area or is itself a city. Parses the
    already-fetched Place Details response — no extra API call.

    Areas are deduped by name alone for now; same-named cities would share one.
    """
    if place.area_id is not None:
        return
    place_types = set(details.get("types") or [])
    if details.get("primaryType"):
        place_types.add(details["primaryType"])
    if place_types.intersection(LOCALITY_TYPES):
        return  # the place is itself a city; it has no parent city to point at

    city = _component(details, *LOCALITY_TYPES)
    # `city` is from the English answer, so it is compared with the English name.
    name = place.name_in(ENGLISH)
    if not city or (name and city.casefold() == name.casefold()):
        return

    area = session.scalar(select(Area).where(func.lower(Area.name) == city.lower()))
    if area is None:
        area = Area(name=city)
        session.add(area)
    place.area = area


@dataclass(frozen=True)
class PhotoAttribution:
    """Credit Google requires us to show next to a place photo."""

    display_name: str | None
    uri: str | None


@dataclass(frozen=True)
class ResolvedPhoto:
    url: str  # ready for an <img src>; Google's redirects to its CDN at load time
    name: str  # the photo resource name this resolved to
    attributions: list[PhotoAttribution]
    is_stale: bool  # cache older than the 30-day cap; refresh before trusting
    # Whose photo it is: "google", or "wravel" for one of our own
    # (services.place_photos), which may be kept and is never stale.
    source: str = "google"


def build_photo_url(
    photo_name: str, *, api_key: str, max_width_px: int = DEFAULT_PHOTO_MAX_WIDTH_PX
) -> str:
    """Turn a photo resource name into a loadable Place Photo media URL.

    The API key rides in the URL, so restrict the key (HTTP-referrer or a
    server-side proxy) before exposing this to a browser.
    """
    query = urlencode({"maxWidthPx": max_width_px, "key": api_key})
    return f"{PLACE_PHOTO_MEDIA_URL.format(photo_name=photo_name)}?{query}"


def _pick_photo(photos: list[dict[str, Any]], prefer_name: str | None) -> dict[str, Any] | None:
    """The chosen cover if its reference still exists, else the first photo.

    Google doesn't guarantee a photo survives a refresh, so a vanished selection
    falls back rather than erroring.
    """
    if prefer_name:
        for photo in photos:
            if photo.get("name") == prefer_name:
                return photo
    return photos[0] if photos else None


def _cache_is_stale(fetched_at: datetime | None, now: datetime) -> bool:
    if fetched_at is None:
        return True
    max_age = timedelta(days=get_settings().google_photo_max_age_days)
    return now - fetched_at > max_age


def resolve_cover_photo(
    place: Place,
    *,
    prefer_name: str | None = None,
    max_width_px: int = DEFAULT_PHOTO_MAX_WIDTH_PX,
    api_key: str | None = None,
    now: datetime | None = None,
) -> ResolvedPhoto | None:
    """Build a ready-to-load cover photo URL from a place's cached Google data.

    Reads photo references out of `place.google_data` (no API call), picks the
    preferred photo or the first one, and emits a media URL plus the attributions
    to display. Returns None when the place has no cached photos. `prefer_name`
    is the caller's stored cover selection, if any; `is_stale` on the result
    signals the cache is past the 30-day cap and the place should be refreshed.
    """
    photos = (place.google_data or {}).get("photos") or []
    chosen = _pick_photo(photos, prefer_name)
    if chosen is None or not chosen.get("name"):
        return None

    # Only a place that actually has a photo needs the key, so the no-photo case
    # (by far the common one) resolves to None even when Google isn't configured.
    api_key = api_key or get_settings().google_maps_api_key
    if not api_key:
        raise GooglePlacesNotConfigured("GOOGLE_MAPS_API_KEY is not set")

    return ResolvedPhoto(
        url=build_photo_url(chosen["name"], api_key=api_key, max_width_px=max_width_px),
        name=chosen["name"],
        attributions=[
            PhotoAttribution(a.get("displayName"), a.get("uri"))
            for a in (chosen.get("authorAttributions") or [])
        ],
        is_stale=_cache_is_stale(place.google_fetched_at, now or datetime.now(UTC)),
    )
