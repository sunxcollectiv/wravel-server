"""Working out which trip members an imported booking is for.

Whoever handed us a booking — uploaded the screenshot, forwarded the email — is
not necessarily who it is for: a member forwards a confirmation they were sent
by another member, or uploads a ticket on someone's behalf. So the import stage
looks for the passenger rather than assuming the sender:

  1. The travelers the booking itself names (`ExtractedItem.travelers`), each
     matched to a member by email, then by name.
  2. Email only, when that finds nobody: the senders along the forwarding chain,
     original message first — the first one who is on the trip. The chain ends
     with the forwarder, so on a trip they're on this always finds someone.

The caller falls back to the receipt's owner when both come up empty (an image
that names nobody, or names only people who aren't on the trip).

Matching is against one trip's roster, the same for every kind of item
(transit passengers, lodging guests, the name an activity is booked under).
Issuers print names every which way: family name first or last, middle names
left out or cut to an initial, given names run together ("CHEN/SUNWEI MR"), or
the whole name as one word. So a name is tried against, in turn:

  1. Members' legal names (their account's first, middle and last name), what
     a booking prints. When the booking marks the family name (before a slash
     or comma, or labeled), it has to be their last name; that's the one part
     whose role a booking reliably tells.
  2. Only if no legal name fits: display names (their account's, or for a
     member with no account the name the organizer gave them:
     `TripMember.display_name`).
  3. Only if neither fits: the whole name with its spaces taken out.

With no name at all they can only be matched by email.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any, Literal

from app.models import TripMember

# Titles a ticket prints with a name ("CHEN/SUN MR"); never part of the match.
_TITLES = frozenset({"mr", "mrs", "ms", "miss", "mx", "mstr", "master", "dr", "prof"})
_WORD = re.compile(r"[^\W\d_]+")


def _email(value: Any) -> str | None:
    """Lowercased, as members' and users' emails are stored; None if unusable."""
    if not isinstance(value, str):
        return None
    address = parseaddr(value)[1].strip().lower()  # tolerates "Name <addr>"
    return address if "@" in address else None


# Letters dropping accents doesn't turn into plain ones, the way passports
# write them in plain letters (ICAO 9303). ß is "ss" already once casefolded.
_PLAIN_LETTERS = str.maketrans(
    {"æ": "ae", "œ": "oe", "ø": "o", "þ": "th", "ð": "d", "đ": "d", "ł": "l", "ı": "i", "ĳ": "ij"}
)
# The other way some of these are written: "Müller" as MUELLER, not MULLER.
_SPELLED_OUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "å": "aa", "ø": "oe"})


def _words(name: Any, *, spelled_out: bool = False) -> list[str]:
    """A name's words in plain lowercase letters, in the order written
    (repeats kept), without accents, punctuation or titles: "López" is
    "lopez", and "Müller" is "muller", or "mueller" when `spelled_out`."""
    if not isinstance(name, str):
        return []
    folded = unicodedata.normalize("NFC", name).casefold()
    if spelled_out:
        folded = folded.translate(_SPELLED_OUT)
    plain = "".join(
        ch for ch in unicodedata.normalize("NFKD", folded.translate(_PLAIN_LETTERS))
        if not unicodedata.combining(ch)
    )
    return [w for w in _WORD.findall(plain) if w not in _TITLES]


def name_tokens(name: Any) -> frozenset[str]:
    """A name as a set of words for comparison: case, accents, punctuation,
    word order ("Chen, Sun" / "Sun Chen") and titles all ignored."""
    return frozenset(_words(name))


def _member_emails(member: TripMember) -> set[str]:
    emails = {member.email.lower()}
    if member.user is not None:
        emails.add(member.user.email.lower())
    return emails


def _by_email(members: Sequence[TripMember], email: str | None) -> TripMember | None:
    if email is None:
        return None
    return next((m for m in members if email in _member_emails(m)), None)


Fit = Literal["exact", "partial"]


@dataclass(frozen=True)
class _Legal:
    """An account's legal name as words: first and middle (the given names,
    in order; the first name's words can't be left out, the middle's can), and
    last."""

    given: tuple[str, ...]
    required: int
    last: tuple[str, ...]


def _legal(member: TripMember) -> list[_Legal]:
    """An account's legal name each way a booking may write it in plain
    letters ("Müller" as MULLER or MUELLER); empty with no account or none set."""
    user = member.user
    if user is None:
        return []
    found: list[_Legal] = []
    for spelled_out in (False, True):
        first, middle, last = (
            _words(part, spelled_out=spelled_out)
            for part in (user.first_name, user.middle_name, user.last_name)
        )
        legal = _Legal(given=(*first, *middle), required=len(first), last=tuple(last))
        if (first or middle or last) and legal not in found:
            found.append(legal)
    return found


def _strip_title(word: str, part: str) -> bool:
    """Whether `word` is `part`, or `part` with a title run onto it ("SUNMR")."""
    return word == part or (word.startswith(part) and word[len(part):] in _TITLES)


def _fit_given(booked: Sequence[str], given: Sequence[str], required: int) -> Fit | None:
    """How well a booking's given names fit an account's (first then middle).
    Each booked word has to be one of the account's names, several of them run
    together in order ("SUNWEI" for Sun Wei), or an initial; an initial on
    either side is only a partial fit. The account's first name has to be
    there; a middle name left out is a partial fit. Exact when every name is
    there in full."""
    best: Fit | None = None

    def search(i: int, used: frozenset[int], approximate: bool) -> None:
        nonlocal best
        if best == "exact":
            return
        if i == len(booked):
            if not all(j in used for j in range(required)):
                return
            fit: Fit = "partial" if approximate or len(used) < len(given) else "exact"
            if best is None or fit == "exact":
                best = fit
            return
        word = booked[i]
        for j in range(len(given)):
            if j in used:
                continue
            run = ""
            for k in range(j, len(given)):  # one name, or several run together
                if k in used:
                    break
                run += given[k]
                if len(run) > len(word):
                    break
                if _strip_title(word, run):
                    search(i + 1, used | frozenset(range(j, k + 1)), approximate)
            name = given[j]
            if len(word) == 1 and name.startswith(word):  # an initial on the booking
                search(i + 1, used | {j}, True)
            if len(name) == 1 and len(word) > 1 and word.startswith(name):  # on the account
                search(i + 1, used | {j}, True)

    search(0, frozenset(), False)
    return best


def _without(words: Sequence[str], part: Sequence[str]) -> list[str] | None:
    """`words` with the name `part` taken out: its words one by one, or run
    together as one word. None if it isn't there."""
    rest = list(words)
    if all(w in rest for w in part):
        for w in part:
            rest.remove(w)
        return rest
    joined = "".join(part)
    for w in rest:
        if _strip_title(w, joined):
            rest.remove(w)
            return rest
    return None


def _surname_conflicts(legal: Sequence[_Legal], surname: Sequence[str]) -> bool:
    """The booking marks a family name, and it isn't this account's last name
    (written any of the ways it can be)."""
    lasts = {"".join(spelling.last) for spelling in legal if spelling.last}
    return bool(surname and lasts) and "".join(surname) not in lasts


def _legal_fit(member: TripMember, words: Sequence[str], surname: Sequence[str]) -> Fit | None:
    """How well a booked name fits a member's legal name. A family name the
    booking marks has to be their last name; without one, their last name
    has to be somewhere in it. Their given names have to account for the
    rest (see `_fit_given`)."""
    spellings = _legal(member)
    if _surname_conflicts(spellings, surname):
        return None
    fits = {_fit_legal(legal, words, surname) for legal in spellings}
    return "exact" if "exact" in fits else "partial" if "partial" in fits else None


def _fit_legal(legal: _Legal, words: Sequence[str], surname: Sequence[str]) -> Fit | None:
    """`_legal_fit` for one way of writing their legal name."""
    if surname and legal.last and "".join(surname) != "".join(legal.last):
        return None
    rest = list(words)
    if legal.last:
        found = _without(words, surname or legal.last)
        if found is None and not surname:
            return None
        # A marked family name may be given only on its own, not in the name.
        rest = found if found is not None else rest
    if not rest:
        return None if legal.given else "exact"
    return _fit_given(rest, legal.given, legal.required)


def _display_words(member: TripMember) -> list[str]:
    return _words(member.display_name)


def _display_fit(member: TripMember, words: Sequence[str], surname: Sequence[str]) -> Fit | None:
    """How well a booked name fits a member's display name: the same words in
    any order, or one wholly inside the other (a profile that's just a first
    name). Never for someone whose legal last name the booking contradicts."""
    if _surname_conflicts(_legal(member), surname):
        return None
    have, wanted = frozenset(_display_words(member)), frozenset(words)
    if not have:
        return None
    if have == wanted:
        return "exact"
    return "partial" if have < wanted or wanted < have else None


def _run_together_fit(member: TripMember, words: Sequence[str], surname: Sequence[str]) -> Fit | None:
    """The last resort: the whole booked name as one string of letters
    ("CHENSUNWEIMR") against the member's names run together, given names
    then last name or the other way round, with or without the middle name;
    or their display name, the same."""
    spellings_of_legal = _legal(member)
    if _surname_conflicts(spellings_of_legal, surname):
        return None
    booked = "".join(words)
    if not booked:
        return None
    spellings: set[str] = set()
    for legal in spellings_of_legal:
        first = "".join(legal.given[: legal.required])
        for given in ("".join(legal.given), first):
            spellings |= {given + "".join(legal.last), "".join(legal.last) + given}
    shown = _display_words(member)
    if shown:
        spellings |= {"".join(shown), "".join(shown[-1:] + shown[:-1])}
    return "exact" if any(s and _strip_title(booked, s) for s in spellings) else None


# The ways a name is tried, in order: the next only when the one before fits
# nobody at all.
_FITS: tuple[Callable[[TripMember, Sequence[str], Sequence[str]], Fit | None], ...] = (
    _legal_fit, _display_fit, _run_together_fit,
)


def _by_name(
    members: Sequence[TripMember], name: Any, surname: Any = None
) -> TripMember | None:
    """The one member who goes by this name. Their legal name is tried first,
    being what a booking prints; only if no member's fits at all, display
    names; and last, the name with every space taken out, for bookings that
    run it all together. Within each, an exact fit beats a partial one. Only
    ever a single member: if two fit equally well (two "Alex"es and a ticket
    for "Alex Kim"), nobody is picked, without going on to the next way,
    since a wrong guess puts one person's booking on another."""
    words = _words(name)
    if not words:
        return None
    family = _words(surname)
    for fit_of in _FITS:
        fits = {"exact": [], "partial": []}
        for member in members:
            fit = fit_of(member, words, family)
            if fit is not None:
                fits[fit].append(member)
        for found in (fits["exact"], fits["partial"]):
            if found:
                return found[0] if len(found) == 1 else None
    return None


def match_travelers(
    members: Sequence[TripMember], travelers: Iterable[Any]
) -> list[TripMember]:
    """The members among a booking's named travelers, in the booking's order.
    Each traveler goes by their email if it's a member's, else by their name."""
    matched: dict[Any, TripMember] = {}
    for traveler in travelers or []:
        if not isinstance(traveler, dict):
            continue
        member = _by_email(members, _email(traveler.get("email"))) or _by_name(
            members, traveler.get("name"), traveler.get("surname")
        )
        if member is not None:
            matched.setdefault(member.id, member)
    return list(matched.values())


def match_sender(members: Sequence[TripMember], chain: Iterable[Any]) -> TripMember | None:
    """The first sender along a forwarding chain (original message first) who is
    on the trip: the member the confirmation was first in the hands of."""
    for address in chain or []:
        member = _by_email(members, _email(address))
        if member is not None:
            return member
    return None
