"""Dated API versions: the response contracts the server can speak.

An app pins the contract it was built against by sending its date in
`X-Wravel-API-Version` (e.g. `2026-12-07`), the way Stripe and GitHub do. It
gets every change dated on or before that, and none after. Apps released
before the header existed send nothing and get `ORIGINAL`, the contract from
before any dated change.

Add a date here only when an existing response changes meaning in a way older
apps would misread. Adding a field doesn't count: apps ignore keys they don't
know. Gate the change with `version >= <its date>`.

An endpoint that needs the version takes `ApiVersion` (app/api/deps.py). A
response schema nested in many endpoints, such as a place, reads `current()`
here, which every request sets.
"""

from contextvars import ContextVar
from datetime import date

# What an app gets when it sends no version: the contract before any dated change.
ORIGINAL = date.min

# The itinerary sends a `departure` per transit leg, not just the first, and
# names each transit entry's leg with `segment_id`.
PER_LEG_DEPARTURES = date(2026, 12, 7)

# Asking for an open stay or transit is refused (422): only an activity can be
# open. Apps from before this offered "open" for every kind, and made it the
# default for a new item, so from them it is quietly stored as closed instead.
# What anyone may see or do doesn't depend on the version: those rules hold
# for every app.
OPEN_ONLY_ACTIVITIES = date(2026, 12, 9)

# A place's `name` and `address` are in the place's own language ("ホテル奏 新宿"),
# with `name_language` / `address_language` saying which, and the other
# languages we have in `names` / `addresses` ({"en": "Hotel Kanade Shinjuku"}).
# Apps from before this show `name` as it comes and expect English there, so
# they keep getting the English one.
NATIVE_PLACE_NAMES = date(2026, 12, 11)

# The version of the request being answered. Outside a request (a script, a
# background job) it is ORIGINAL.
_current: ContextVar[date] = ContextVar("api_version", default=ORIGINAL)


def current() -> date:
    return _current.get()


def set_current(version: date) -> None:
    _current.set(version)
