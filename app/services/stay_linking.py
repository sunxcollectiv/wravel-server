"""Attach a Google place to an imported stay — only when the match is certain.

A stay imported from a confirmation (app.services.place_resolver) has the name
and address the booking printed, and nothing else: no Google id, so no
coordinates or photo. This looks it up with Google Text Search and links it when
exactly one result is the same property.

A wrong link is worse than none: it would show another hotel's photo and send
the traveller's searches to the wrong neighbourhood. So **both** the name and
the address have to agree, each strictly, and the result has to be lodging (a
hotel's bar shares its address and most of its name). Anything short of that,
two results that both fit included, leaves the stay exactly as it was imported.
"""

import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Place, TripItem, TripItemKind, TripItemSource
from app.services.airport_linking import LinkResult, merge_places
from app.services.google_places import (
    GooglePlacesClient,
    apply_area_from_google,
    apply_google_place,
    apply_native_names,
    fetch_native_details,
)

# Share of our address's words that Google's address must also have.
MIN_ADDRESS_OVERLAP = 0.5

# Words that carry no identity. Deliberately short: "suites", "resort",
# "residences", "express" and the like tell apart properties sharing a building.
_GENERIC_NAME_WORDS = frozenset("hotel hotels the a an and of at".split())

# "..., an IHG Hotel", "... by Hilton": the owning group, which one side often
# leaves off. Dropped from both names before they're compared.
_GROUP = re.compile(r"\b(?:an ihg hotel|by (?:ihg|hilton|hyatt|marriott|wyndham|radisson))\b")

_ADDRESS_ABBREVIATIONS = {
    "street": "st", "road": "rd", "avenue": "ave", "boulevard": "blvd", "drive": "dr",
    "lane": "ln", "place": "pl", "square": "sq", "highway": "hwy", "parkway": "pkwy",
    "court": "ct", "north": "n", "south": "s", "east": "e", "west": "w",
}  # fmt: skip


def _fold(text: str) -> str:
    """Lowercase, without accents or apostrophes."""
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    return re.sub(r"['’]", "", bare)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text)


def _address_tokens(address: str) -> list[str]:
    folded = re.sub(r"\b(\d{5})-\d{4}\b", r"\1", _fold(address))  # ZIP+4 to ZIP
    folded = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", folded)  # 48th to 48
    return [_ADDRESS_ABBREVIATIONS.get(token, token) for token in _tokens(folded)]


def _has_digit(token: str) -> bool:
    return any(ch.isdigit() for ch in token)


def _name_words(name: str) -> set[str]:
    return set(_tokens(_GROUP.sub(" ", _fold(name)))) - _GENERIC_NAME_WORDS


def names_agree(ours: str, theirs: str, *, places: set[str]) -> bool:
    """True when the two names have the same distinctive words. A word only one
    of them has is let off if it's one of `places`, the words of the address
    ("Park Hyatt" and "Park Hyatt Bangkok"), as long as they also share a word
    that isn't. "Holiday Inn" and "Holiday Inn Express" don't agree."""
    our_words, their_words = _name_words(ours), _name_words(theirs)
    if not our_words or not their_words:
        return False
    if our_words == their_words:
        return True
    return (our_words ^ their_words) <= places and bool((our_words & their_words) - places)


def _component(candidate: dict[str, Any], kind: str) -> set[str]:
    for component in candidate.get("addressComponents") or []:
        if kind in (component.get("types") or []):
            return set(_address_tokens(component.get("longText") or ""))
    return set()


def addresses_agree(ours: str, candidate: dict[str, Any]) -> bool:
    """True when our address plainly names the candidate's building:

    - every number in ours (house number, postcode) is in Google's address;
    - one of them is more than the postcode, so it's a building, not a district;
    - Google's own house number is in ours;
    - at least half of our words (street, district, city) are in Google's. One
      is enough when the postcode agrees too, since Google may write the street
      and city in another language ("Wireless Road" is "Thanon Witthayu").
    """
    our_tokens = _address_tokens(ours)
    their_tokens = _address_tokens(candidate.get("formattedAddress") or "")
    our_numbers = {token for token in our_tokens if _has_digit(token)}
    if not our_numbers or not our_numbers <= set(their_tokens):
        return False
    postcode = _component(candidate, "postal_code")
    if not our_numbers - postcode:
        return False
    if not {t for t in _component(candidate, "street_number") if _has_digit(t)} <= our_numbers:
        return False

    our_words = {token for token in our_tokens if not _has_digit(token)}
    if not our_words:
        return False
    # Romanised names are spaced differently ("Pathumwan", "Pathum Wan"), so a
    # longer word may also be found with the spaces taken out.
    squashed = "".join(their_tokens)
    found = sum(
        word in their_tokens or (len(word) >= 5 and word in squashed) for word in our_words
    )
    if postcode and postcode <= set(our_tokens):
        return found >= 1
    return found / len(our_words) >= MIN_ADDRESS_OVERLAP


def _name(candidate: dict[str, Any]) -> str:
    return (candidate.get("displayName") or {}).get("text") or ""


def _is_lodging(candidate: dict[str, Any]) -> bool:
    return "lodging" in {candidate.get("primaryType"), *(candidate.get("types") or [])}


def choose_match(
    place: Place, candidates: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str]:
    """The one candidate that is certainly this stay, or None, plus the reason
    either way."""
    if not place.name or not place.address:
        return None, "needs both a name and an address"
    matches = []
    for candidate in candidates:
        if not candidate.get("id") or not _is_lodging(candidate):
            continue
        if "latitude" not in (candidate.get("location") or {}):
            continue
        words = set(_address_tokens(place.address)) | set(
            _address_tokens(candidate.get("formattedAddress") or "")
        )
        if names_agree(place.name, _name(candidate), places=words) and addresses_agree(
            place.address, candidate
        ):
            matches.append(candidate)
    if len(matches) == 1:
        return matches[0], "name and address match"
    if matches:
        return None, "ambiguous: " + " / ".join(_name(match) for match in matches)
    return None, f"no name and address match among {len(candidates)} result(s)"


def linkable_stays(session: Session, places: list[Place]) -> set[Any]:
    """Ids of those `places` that are imported stays not yet looked up. A place
    is looked up once: `google_fetched_at` without a `google_place_id` means
    Google was asked and nothing was a certain match."""
    waiting = [
        place.id
        for place in places
        if place.google_place_id is None
        and place.google_fetched_at is None
        and place.code is None
        and place.name
        and place.address
    ]
    if not waiting:
        return set()
    return set(
        session.scalars(
            select(TripItem.place_id).where(
                TripItem.place_id.in_(waiting),
                TripItem.kind == TripItemKind.LODGING,
                TripItem.source.in_((TripItemSource.EMAIL, TripItemSource.IMAGE)),
            )
        )
    )


def _have_google_place(session: Session, google_place_id: str) -> bool:
    return (
        session.scalar(select(Place.id).where(Place.google_place_id == google_place_id))
        is not None
    )


def link_stay(
    session: Session, client: GooglePlacesClient, place: Place
) -> tuple[Place | None, LinkResult]:
    """Search Google for this stay and link it if the match is certain. Returns
    the place to use from here on: the same one, or, when another of our places
    already holds that Google id, that one, with the stay merged into it and
    deleted. None if the stay was removed meanwhile. Changes are left
    uncommitted. Raises GooglePlacesError if the search itself fails."""
    place_id = place.id
    candidates = client.search_text(f"{place.name}, {place.address}")
    match, reason = choose_match(place, candidates)
    # The search answers in English. The name and address in the place's own
    # language take a second request, made here, before the row is locked,
    # and not at all when we already have this Google place.
    native = None
    if match is not None and not _have_google_place(session, match["id"]):
        native = fetch_native_details(client, match["id"], match)

    # Someone else opening the trip may have linked or merged it while we asked.
    locked = session.get(Place, place_id, with_for_update=True, populate_existing=True)
    if locked is None:
        return None, LinkResult(False, "removed meanwhile")
    if locked.google_place_id is not None:
        return locked, LinkResult(False, "linked meanwhile", locked.google_place_id)
    if match is None:
        locked.google_fetched_at = datetime.now(UTC)
        return locked, LinkResult(False, reason)

    keeper = session.scalar(select(Place).where(Place.google_place_id == match["id"]))
    if keeper is not None:
        merge_places(session, locked, keeper)
        return keeper, LinkResult(
            True, f"merged; {reason}", match["id"], _name(match), merged_into=keeper.id
        )
    locked.google_place_id = match["id"]
    # Fills what's empty (coordinates, category); our name and address stay as
    # the booking printed them.
    apply_google_place(locked, match)
    if native is not None:
        # Kept beside what the booking printed, in names / addresses.
        apply_native_names(locked, *native)
    apply_area_from_google(session, locked, match)
    return locked, LinkResult(True, reason, match["id"], _name(match))
