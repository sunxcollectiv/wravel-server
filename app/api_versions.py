"""Dated API versions: the response contracts the server can speak.

An app pins the contract it was built against by sending its date in
`X-Wravel-API-Version` (e.g. `2026-12-07`), the way Stripe and GitHub do. It
gets every change dated on or before that, and none after. Apps released
before the header existed send nothing and get `ORIGINAL`, the contract from
before any dated change.

Add a date here only when an existing response changes meaning in a way older
apps would misread. Adding a field doesn't count: apps ignore keys they don't
know. Gate the change with `version >= <its date>`.
"""

from datetime import date

# What an app gets when it sends no version: the contract before any dated change.
ORIGINAL = date.min

# The itinerary sends a `departure` per transit leg, not just the first, and
# names each transit entry's leg with `segment_id`.
PER_LEG_DEPARTURES = date(2026, 12, 7)
